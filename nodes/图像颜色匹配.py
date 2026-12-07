import torch
import torch.nn.functional as F

from comfy.ldm.seedvr.color_fix import _lab_to_rgb_batch, _rgb_to_lab_batch, wavelet_blur
from comfy.ldm.seedvr.constants import CIELAB_DELTA, CIELAB_KAPPA
from comfy_api.latest import io


METHODS = ["精确", "wavelet", "LAB", "adain", "mkl", "hm", "reinhard", "mvgd", "hm-mvgd-hm", "hm-mkl-hm"]


def _lab(pixels, inverse=False):
    if inverse:
        matrix = pixels.new_tensor([[3.2404542, -1.5371385, -0.4985314],
                                    [-0.9692660, 1.8760108, 0.0415560],
                                    [0.0556434, -0.2040259, 1.0572252]])
        convert = _lab_to_rgb_batch
    else:
        matrix = pixels.new_tensor([[0.4124564, 0.3575761, 0.1804375],
                                    [0.2126729, 0.7151522, 0.0721750],
                                    [0.0193339, 0.1191920, 0.9503041]])
        convert = _rgb_to_lab_batch
    return convert(pixels.T[None, :, None, :], matrix, CIELAB_DELTA, CIELAB_KAPPA)[0, :, 0].T


def _mean_std_match(source, reference, eps=0.0, correction=0):
    mean = source.mean(0)
    source_std = (source.var(0, correction=min(correction, source.shape[0] - 1)) + eps).sqrt().clamp_min(1e-6)
    reference_std = (reference.var(0, correction=min(correction, reference.shape[0] - 1)) + eps).sqrt()
    return (source - mean) * (reference_std / source_std) + reference.mean(0)


def _histogram_match(source, reference):
    result = torch.empty_like(source)
    for channel in range(3):
        _, indices, counts = torch.unique(source[:, channel], sorted=True, return_inverse=True, return_counts=True)
        values, ref_counts = torch.unique(reference[:, channel], sorted=True, return_counts=True)
        quantiles = counts.cumsum(0).to(source.dtype) / source.shape[0]
        ref_quantiles = ref_counts.cumsum(0).to(source.dtype) / reference.shape[0]
        upper = torch.searchsorted(ref_quantiles, quantiles).clamp_max(values.numel() - 1)
        lower = (upper - 1).clamp_min(0)
        weight = (quantiles - ref_quantiles[lower]) / (ref_quantiles[upper] - ref_quantiles[lower]).clamp_min(1e-8)
        mapped = torch.lerp(values[lower], values[upper], weight.clamp(0, 1))
        result[:, channel] = mapped[indices]
    return result


def _covariance_match(source, reference, method):
    if method == "mvgd" and source.shape[0] != reference.shape[0]:
        reference = F.interpolate(reference.T[None], size=source.shape[0], mode="linear", align_corners=False)[0].T
    centered = source - source.mean(0)
    ref_centered = reference - reference.mean(0)
    covariance = centered.T @ centered / max(source.shape[0] - 1, 1)
    ref_covariance = ref_centered.T @ ref_centered / max(reference.shape[0] - 1, 1)
    if method == "mvgd":
        transform = torch.linalg.pinv(ref_centered @ torch.linalg.pinv(ref_covariance)) @ centered @ torch.linalg.pinv(covariance)
    else:
        values, vectors = torch.linalg.eigh(covariance)
        roots = values.clamp_min(0).sqrt().clamp_min(1e-6)
        scaled = vectors * roots
        middle = scaled.T @ ref_covariance @ scaled
        mid_values, mid_vectors = torch.linalg.eigh(middle)
        inverse = vectors / roots
        transform = inverse @ (mid_vectors * mid_values.clamp_min(0).sqrt()) @ mid_vectors.T @ inverse.T
    return centered @ transform.T + reference.mean(0)


def _reinhard(source, reference):
    lms = source.new_tensor([[0.3811, 0.5783, 0.0402], [0.1967, 0.7244, 0.0782], [0.0241, 0.1288, 0.8444]])
    inverse_lms = source.new_tensor([[4.4679, -3.5873, 0.1193], [-1.2186, 2.3809, -0.1624], [0.0497, -0.2439, 1.2045]])
    opponent = source.new_tensor([[1, 1, 1], [1, 1, -2], [1, -1, 0]])
    opponent = opponent / source.new_tensor([3, 6, 2]).sqrt()[:, None]
    source = torch.where(source == 0, 1 / 255, source)
    reference = torch.where(reference == 0, 1 / 255, reference)
    source_lab = (source @ lms.T).clamp_min(1e-8).log10() @ opponent.T
    reference_lab = (reference @ lms.T).clamp_min(1e-8).log10() @ opponent.T
    matched = _mean_std_match(source_lab, reference_lab)
    return (10 ** (matched @ opponent)) @ inverse_lms.T


def _match_pixels(source, reference, method):
    if method == "LAB":
        return _lab(_mean_std_match(_lab(source), _lab(reference), correction=1), inverse=True)
    if method == "adain":
        return _mean_std_match(source, reference, eps=1e-5, correction=1)
    if method == "reinhard":
        return _reinhard(source, reference)
    if method == "hm":
        return _histogram_match(source, reference)
    if method in ("mkl", "mvgd"):
        return _covariance_match(source, reference, method)
    if method in ("hm-mvgd-hm", "hm-mkl-hm"):
        matched = _histogram_match(source, reference)
        matched = _covariance_match(matched, reference, method.split("-")[1])
        return _histogram_match(matched, reference)
    raise ValueError(f"不支持的颜色匹配方法：{method}")


def _mask(mask, index, image):
    if mask is None:
        return torch.ones(image.shape[:2], device=image.device, dtype=torch.float32)
    if mask.ndim == 2:
        mask = mask.unsqueeze(0)
    mask = mask[min(index, mask.shape[0] - 1)].to(device=image.device, dtype=torch.float32)
    if mask.shape != image.shape[:2]:
        mask = F.interpolate(mask[None, None], size=image.shape[:2], mode="bilinear", align_corners=False)[0, 0]
    return mask.clamp(0, 1)


def _crop(image, mask):
    rows = torch.where((mask > 0).any(dim=1))[0]
    columns = torch.where((mask > 0).any(dim=0))[0]
    top, bottom = rows[0].item(), rows[-1].item() + 1
    left, right = columns[0].item(), columns[-1].item() + 1
    return image[top:bottom, left:right], mask[top:bottom, left:right], (top, bottom, left, right)


def _feather_mask(mask):
    coordinates = torch.arange(-5, 6, device=mask.device, dtype=mask.dtype)
    kernel = torch.exp(-coordinates.square() / 8)
    kernel = kernel / kernel.sum()
    blurred = F.conv2d(F.pad(mask[None, None], (5, 5, 0, 0), mode="replicate"), kernel[None, None, None, :])
    blurred = F.conv2d(F.pad(blurred, (0, 0, 5, 5), mode="replicate"), kernel[None, None, :, None])[0, 0]
    return torch.minimum(mask, blurred)


def _composite(source, matched, selected, blend_mask):
    correction = torch.zeros_like(source)
    correction[selected] = matched.clamp(0, 1) - source[selected]
    known = selected[None, None].to(source.dtype)
    correction = correction.permute(2, 0, 1)[None]
    # Extend the sampled correction into the original soft edge without sampling its colors.
    while ((blend_mask > 0) & (known[0, 0] == 0)).any():
        expanded, indices = F.max_pool2d(known, 3, stride=1, padding=1, return_indices=True)
        nearest = correction.flatten(2).gather(2, indices.flatten(2).expand(-1, 3, -1)).reshape_as(correction)
        correction = torch.where(known.bool(), correction, nearest)
        known = expanded
    matched = (source + correction[0].permute(1, 2, 0)).clamp(0, 1)
    return torch.lerp(source, matched, blend_mask[..., None])


def _wavelet_low(image, mask):
    for level in range(5):
        weights = wavelet_blur(mask, 2 ** level)
        image = wavelet_blur(image * mask, 2 ** level) / weights.clamp_min(1e-8)
    return image


def _wavelet_match(source, reference, mask, ref_mask):
    source, mask, bounds = _crop(source, mask)
    reference, ref_mask, _ = _crop(reference, ref_mask)
    source = source.permute(2, 0, 1)[None]
    reference = reference.permute(2, 0, 1)[None]
    mask = mask[None, None]
    ref_mask = ref_mask[None, None]
    # Resize premultiplied colors so pixels outside the reference mask cannot bleed in.
    reference = F.interpolate(reference * ref_mask, size=source.shape[-2:], mode="bilinear", align_corners=False)
    ref_mask = F.interpolate(ref_mask, size=source.shape[-2:], mode="bilinear", align_corners=False)
    reference = reference / ref_mask.clamp_min(1e-8)
    matched = source - _wavelet_low(source, mask) + _wavelet_low(reference, ref_mask)
    return matched[0].permute(1, 2, 0), bounds


def _local_color_fit(source, reference, mask, ref_mask):
    original = source.permute(2, 0, 1)[None]
    reference = reference.permute(2, 0, 1)[None]
    mask, ref_mask = mask[None, None], ref_mask[None, None]
    height, width = source.shape[:2]
    scale = min(1.0, 256 / max(height, width))
    size = (max(1, round(height * scale)), max(1, round(width * scale)))

    def resize(image, weight):
        image = F.interpolate(image * weight, size=size, mode="bilinear", align_corners=False, antialias=True)
        weight = F.interpolate(weight, size=size, mode="bilinear", align_corners=False, antialias=True)
        return image / weight.clamp_min(1e-8), weight

    source, source_weight = resize(original, mask)
    reference, ref_weight = resize(reference, ref_mask)
    source = wavelet_blur(source * source_weight, 1) / wavelet_blur(source_weight, 1).clamp_min(1e-8)
    reference = wavelet_blur(reference * ref_weight, 1) / wavelet_blur(ref_weight, 1).clamp_min(1e-8)
    weight = source_weight * ref_weight
    radius = max(1, round(max(size) / 16))

    def blur(value):
        return F.avg_pool2d(F.pad(value, (radius,) * 4, mode="replicate"), 2 * radius + 1, stride=1)

    total = blur(weight).clamp_min(1e-8)

    def mean(value):
        return blur(value * weight) / total

    source_mean, ref_mean = mean(source), mean(reference)
    products = (source[:, :, None] * source[:, None]).flatten(1, 2)
    cross_products = (source[:, :, None] * reference[:, None]).flatten(1, 2)
    covariance = mean(products).unflatten(1, (3, 3)) - source_mean[:, :, None] * source_mean[:, None]
    cross_covariance = mean(cross_products).unflatten(1, (3, 3)) - source_mean[:, :, None] * ref_mean[:, None]
    identity = torch.eye(3, device=source.device, dtype=source.dtype)
    transform = torch.linalg.solve(covariance.permute(0, 3, 4, 1, 2) + 5e-4 * identity,
                                   cross_covariance.permute(0, 3, 4, 1, 2) + 5e-4 * identity)
    transform = transform.permute(0, 3, 4, 1, 2)
    offset = ref_mean - (transform * source_mean[:, :, None]).sum(1)
    transform = mean(transform.flatten(1, 2))
    offset = mean(offset)
    transform = F.interpolate(transform, size=(height, width), mode="bilinear", align_corners=False).unflatten(1, (3, 3))
    offset = F.interpolate(offset, size=(height, width), mode="bilinear", align_corners=False)
    return ((transform * original[:, :, None]).sum(1) + offset)[0].permute(1, 2, 0)


def _align_reference(source, reference, mask, ref_mask):
    height, width = source.shape[:2]
    size_scale = min(1.0, 768 / max(height, width))
    size = (max(1, round(height * size_scale)), max(1, round(width * size_scale)))

    def prepare(image, weight):
        weight = weight[None, None]
        image = image.mean(-1)[None, None] * weight
        image = F.interpolate(image, size=size, mode="bilinear", align_corners=False, antialias=True)
        weight = F.interpolate(weight, size=size, mode="bilinear", align_corners=False, antialias=True)
        return image / weight.clamp_min(1e-8), weight

    target, target_weight = prepare(source, mask)
    palette, palette_weight = prepare(reference, ref_mask)
    if torch.equal(target, palette) and torch.equal(target_weight, palette_weight):
        return reference, ref_mask
    flow = None
    for divisor in (8, 4, 2):
        level = (max(1, size[0] // divisor), max(1, size[1] // divisor))
        if min(level) < 12:
            continue

        def normalize(image, weight):
            image = F.interpolate(image * weight, size=level, mode="bilinear", align_corners=False, antialias=True)
            weight = F.interpolate(weight, size=level, mode="bilinear", align_corners=False, antialias=True)
            image = image / weight.clamp_min(1e-8)
            total = F.avg_pool2d(weight, 9, 1, 4).clamp_min(1e-8)
            mean = F.avg_pool2d(image * weight, 9, 1, 4) / total
            variance = F.avg_pool2d(image.square() * weight, 9, 1, 4) / total - mean.square()
            return (image - mean) / (variance.clamp_min(0) + 0.0025).sqrt(), weight

        target_level, target_mask = normalize(target, target_weight)
        reference_level, reference_mask = normalize(palette, palette_weight)
        if flow is None:
            flow = torch.zeros(1, 2, *level, device=source.device, dtype=source.dtype)
        else:
            previous = flow.shape[-2:]
            flow = F.interpolate(flow, size=level, mode="bilinear", align_corners=False)
            flow[:, 0] *= level[1] / previous[1]
            flow[:, 1] *= level[0] / previous[0]
        y, x = torch.meshgrid(torch.arange(level[0], device=source.device, dtype=source.dtype),
                              torch.arange(level[1], device=source.device, dtype=source.dtype), indexing="ij")
        base = torch.stack((x, y), dim=-1)[None]
        scale = source.new_tensor([2 / level[1], 2 / level[0]])

        def warp(image):
            grid = (base + flow.permute(0, 2, 3, 1) + 0.5) * scale - 1
            return F.grid_sample(image, grid, mode="bilinear", padding_mode="border", align_corners=False)

        for _ in range(16):
            warped = warp(reference_level)
            valid = target_mask * warp(reference_mask)
            gx = F.pad((warped[..., 2:] - warped[..., :-2]) * 0.5, (1, 1, 0, 0))
            gy = F.pad((warped[..., 2:, :] - warped[..., :-2, :]) * 0.5, (0, 0, 1, 1))
            error = target_level - warped

            def average(value):
                return F.avg_pool2d(value * valid, 9, 1, 4)

            xx, yy, xy = average(gx.square()) + 0.01, average(gy.square()) + 0.01, average(gx * gy)
            ex, ey = average(error * gx), average(error * gy)
            determinant = (xx * yy - xy.square()).clamp_min(1e-8)
            update = torch.cat(((yy * ex - xy * ey) / determinant, (xx * ey - xy * ex) / determinant), dim=1)
            update = F.avg_pool2d(F.pad(update.clamp(-1, 1), (2,) * 4, mode="replicate"), 5, 1)
            flow = (flow + update).clamp(-max(level) / 32, max(level) / 32)
    if flow is None:
        return reference, ref_mask
    # Fit one affine transform to the shared outline, excluding local edits as outliers.
    valid = (target_mask * reference_mask)[0, 0] > 0.5
    if not valid.any():
        return reference, ref_mask
    flow_height, flow_width = flow.shape[-2:]
    coordinates = torch.stack(((x + 0.5) * 2 / flow_width - 1,
                               (y + 0.5) * 2 / flow_height - 1, torch.ones_like(x)), dim=-1)
    design = coordinates[valid]
    motion = flow[0].permute(1, 2, 0)[valid]
    weights = torch.ones_like(motion[:, 0])
    for _ in range(5):
        weighted = design * weights[:, None]
        transform = torch.linalg.solve(design.T @ weighted + torch.eye(3, device=source.device) * 1e-4,
                                       weighted.T @ motion)
        residual = (design @ transform - motion).square().sum(-1).sqrt()
        weights = (0.5 / residual.clamp_min(0.5)).square()
    flow = (coordinates @ transform).permute(2, 0, 1)[None]
    if flow.square().sum(1)[0, valid].mean().sqrt() < 0.75:
        return reference, ref_mask
    grid = (base + flow.permute(0, 2, 3, 1) + 0.5) * scale - 1
    aligned = F.grid_sample(reference_level, grid, mode="bilinear", padding_mode="border", align_corners=False)
    aligned_weight = F.grid_sample(reference_mask, grid, mode="bilinear", padding_mode="zeros", align_corners=False)
    comparison = target_mask * reference_mask * aligned_weight
    before = ((target_level - reference_level).square() * comparison).sum()
    after = ((target_level - aligned).square() * comparison).sum()
    if after >= before * 0.85:
        return reference, ref_mask
    flow = F.interpolate(flow, size=(height, width), mode="bilinear", align_corners=False)
    flow[:, 0] *= width / flow_width
    flow[:, 1] *= height / flow_height
    y, x = torch.meshgrid(torch.arange(height, device=source.device, dtype=source.dtype),
                          torch.arange(width, device=source.device, dtype=source.dtype), indexing="ij")
    grid = torch.stack((x, y), dim=-1)[None] + flow.permute(0, 2, 3, 1)
    grid = (grid + 0.5) * source.new_tensor([2 / width, 2 / height]) - 1
    weight = ref_mask[None, None]
    colors = reference.permute(2, 0, 1)[None] * weight
    colors = F.grid_sample(colors, grid, mode="bilinear", padding_mode="zeros", align_corners=False)
    weight = F.grid_sample(weight, grid, mode="bilinear", padding_mode="zeros", align_corners=False)
    return (colors / weight.clamp_min(1e-8))[0].permute(1, 2, 0), weight[0, 0]


def _local_match(source, reference, mask, ref_mask):
    source, mask, bounds = _crop(source, mask)
    reference, ref_mask, _ = _crop(reference, ref_mask)
    reference, ref_mask = _align_reference(source, reference, mask, ref_mask)
    return _local_color_fit(source, reference, mask, ref_mask), bounds


class 图像颜色匹配(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="💧图像颜色匹配",
            display_name="💧图像颜色匹配",
            category="💧孤海工具箱/颜色",
            inputs=[
                io.Image.Input("目标图像"),
                io.Image.Input("参考图像", lazy=True),
                io.Mask.Input("遮罩", optional=True, lazy=True,
                              tooltip="遮罩以0.5为阈值二值化后取样；最终合成使用原遮罩并向内追加5像素羽化，遮罩外保持原色。"),
                io.Boolean.Input("启用", default=True),
                io.Combo.Input("方法", options=METHODS, default="精确",
                               tooltip="精确：同图颜色优先还原，按大轮廓校正轻微平移、缩放和拉伸，不对局部细节变形。统一使用平滑局部颜色变换，保留目标图结构、纹理和去噪效果。"),
            ],
            outputs=[io.Image.Output("图像")],
            is_output_node=False,
        )

    @classmethod
    def check_lazy_status(cls, 启用=True, 参考图像=None, **kwargs):
        if not 启用:
            return []
        required = ["参考图像"] if 参考图像 is None else []
        if "遮罩" in kwargs and kwargs["遮罩"] is None:
            required.append("遮罩")
        return required

    @classmethod
    def execute(cls, 参考图像, 目标图像, 方法, 遮罩=None, 启用=True):
        if not 启用:
            return io.NodeOutput(目标图像)
        output = 目标图像.clone()
        for index in range(目标图像.shape[0]):
            source = 目标图像[index, ..., :3].to(dtype=torch.float32)
            reference = 参考图像[min(index, 参考图像.shape[0] - 1), ..., :3].to(device=source.device, dtype=torch.float32)
            original_mask = _mask(遮罩, index, source)
            mask = (original_mask > 0.5).to(source.dtype)
            ref_mask = (_mask(遮罩, index, reference) > 0.5).to(source.dtype)
            selected = mask > 0
            ref_selected = ref_mask > 0
            if not selected.any() or not ref_selected.any():
                continue
            blend_mask = _feather_mask(original_mask) if 遮罩 is not None else mask
            if 方法 in ("wavelet", "精确"):
                match = _wavelet_match if 方法 == "wavelet" else _local_match
                matched, (top, bottom, left, right) = match(source, reference, mask, ref_mask)
                matched = matched[selected[top:bottom, left:right]]
            else:
                # Extract actual pixels, excluding the unmasked background from all statistics.
                pixels = source[selected]
                matched = _match_pixels(pixels, reference[ref_selected], 方法).clamp(0, 1)
            blended = _composite(source, matched, selected, blend_mask)
            affected = blend_mask > 0
            output[index, ..., :3][affected] = blended[affected].to(output.dtype)
        return io.NodeOutput(output)


NODE_CLASS_MAPPINGS = {"💧图像颜色匹配": 图像颜色匹配}
NODE_DISPLAY_NAME_MAPPINGS = {"💧图像颜色匹配": "💧图像颜色匹配"}
