"""
# Kandinsky ImageSR integration

The loader, transformer, tiled pipeline and accelerated VAE path are adapted from
[ComfyUI-KandinskySR](https://github.com/PedroMarinhoDev/ComfyUI-KandinskySR),
Copyright (C) 2026 PedroMarinhoDev, GPL-3.0 (the repository LICENSE applies).
The ImageSR model and pipeline follow
[kandinskylab/kandinsky-image-sr](https://github.com/kandinskylab/kandinsky-image-sr),
Copyright (c) 2026 kandinskylab, MIT. No original plugin imports are required. All implementation lives in this file.

The local transformer uses ComfyUI's comfy_kitchen operations instead of the
original plugin's Triton kernels. Model weights are separate and are not included.
The FLUX.1 VAE weights are from black-forest-labs/FLUX.1-schnell, Apache-2.0.

## MIT License (kandinskylab portions)

MIT License

Copyright (c) 2026 kandinskylab

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
import copy
import json
import logging
import math
import os

import torch
from torch import nn
import torch.nn.functional as F
from safetensors import SafetensorError, safe_open

import comfy.model_management
import comfy.model_patcher
import comfy.model_prefetch
import comfy.ops
import comfy.utils
import comfy_kitchen as ck
import folder_paths
from comfy.ldm.kandinsky5 import model as k5
from comfy.ldm.models.autoencoder import AutoencodingEngine
from comfy.ldm.seedvr.color_fix import _rgb_to_lab_batch, _lab_to_rgb_batch
from comfy.ldm.seedvr.constants import CIELAB_DELTA, CIELAB_KAPPA
from comfy.ldm.modules.attention import AttentionTensorContainer
from comfy.ldm.modules.diffusionmodules.model import Decoder, Encoder
from comfy_api.latest import io
from comfy_execution.graph_utils import GraphBuilder


RMS_EPS = torch.finfo(torch.float32).eps
SEED_LATENT_NOISE = 0.003
_SEED_MASK = (1 << 64) - 1


def _derive_seed(seed, *coordinates):
    """Mix a user seed with batch/stage/tile coordinates into a signed 63-bit torch seed."""
    value = (int(seed) + 0x9E3779B97F4A7C15) & _SEED_MASK
    for coordinate in coordinates:
        value ^= (int(coordinate) + 0x9E3779B97F4A7C15 + ((value << 6) & _SEED_MASK) + (value >> 2)) & _SEED_MASK
        value = (value * 0xBF58476D1CE4E5B9) & _SEED_MASK
        value ^= value >> 27
    value = (value * 0x94D049BB133111EB) & _SEED_MASK
    value ^= value >> 31
    return value & 0x7FFFFFFFFFFFFFFF


def modulated_norm(norm, x, shift, scale):
    return (norm(x.float()) * (scale.float() + 1.0) + shift.float()).type_as(x)


def modulation(mod, time_embed, dtype, cache=None):
    # the reference's bf16 autocast: silu in float32, the linear in the compute dtype
    if cache is not None and mod in cache:
        return cache[mod]
    result = mod.out_layer(mod.activation(time_embed).to(dtype))
    if cache is not None:
        cache[mod] = result
    return result


def gated_sum(x, out, gate):
    return (x.float() + gate.float() * out.float()).type_as(x)


def rope(x, freqs):
    # the reference's rotation: two products summed in float32 (ck.apply_rope1 fuses them and rounds differently)
    return (freqs * x.float().unflatten(-1, (-1, 1, 2))).sum(-1).flatten(-2).type_as(x)


class SelfAttention(k5.SelfAttention):
    def __init__(self, num_channels, head_dim, operation_settings=None, inner_dim=None):
        super().__init__(num_channels, head_dim, operation_settings=operation_settings)
        inner_dim = num_channels if inner_dim is None else int(inner_dim)
        if inner_dim <= 0 or inner_dim % head_dim:
            raise ValueError(f"attention inner dimension {inner_dim} is not divisible by head dimension {head_dim}")
        if inner_dim == num_channels:
            return

        operations = operation_settings.get("operations")
        device = operation_settings.get("device")
        dtype = operation_settings.get("dtype")
        self.num_heads = inner_dim // head_dim
        self.to_query = operations.Linear(num_channels, inner_dim, bias=True, device=device, dtype=dtype)
        self.to_key = operations.Linear(num_channels, inner_dim, bias=True, device=device, dtype=dtype)
        self.to_value = operations.Linear(num_channels, inner_dim, bias=True, device=device, dtype=dtype)
        self.out_layer = operations.Linear(inner_dim, num_channels, bias=True, device=device, dtype=dtype)

    def _compute_qk(self, x, freqs, proj_fn, norm_fn):
        result = proj_fn(x).view(*x.shape[:-1], self.num_heads, -1)
        return rope(norm_fn(result.float()).type_as(result), freqs)

    def forward_fused(self, x, freqs, transformer_options={}):
        """The same attention with q/k RMSNorm and RoPE in one kernel (kernels=fast)."""
        heads = self.num_heads
        cache = transformer_options.get("image_sr_cache")
        if cache is not None and self in cache:
            wq, wk = cache[self]
        else:
            wq = comfy.model_management.cast_to(self.query_norm.weight, dtype=torch.float32, device=x.device)
            wk = comfy.model_management.cast_to(self.key_norm.weight, dtype=torch.float32, device=x.device)
            if cache is not None:
                cache[self] = (wq, wk)
        q, k = ck.rms_rope(self.to_query(x).view(*x.shape[:-1], heads, -1),
                           self.to_key(x).view(*x.shape[:-1], heads, -1), freqs, wq, wk, RMS_EPS)
        v = self.to_value(x).view(*x.shape[:-1], heads, -1)
        q, k, v = AttentionTensorContainer(q), AttentionTensorContainer(k), AttentionTensorContainer(v)
        return self.out_layer(k5.attention(q, k, v, heads, preferred_attention=self.comfy_attention, transformer_options=transformer_options))


class Block(nn.Module):
    def __init__(self, model_dim, time_dim, ff_dim, head_dim, num_timesteps, operation_settings,
                 inner_dim=None, baked_visual_modulation=False):
        super().__init__()
        operations, device, dtype = (operation_settings.get(k) for k in ("operations", "device", "dtype"))
        self.baked_visual_modulation = bool(baked_visual_modulation)
        if self.baked_visual_modulation:
            self.visual_modulation_table = nn.Parameter(
                torch.empty(num_timesteps, 6 * model_dim, device=device, dtype=dtype),
                requires_grad=False,
            )
        else:
            self.visual_modulation = k5.Modulation(time_dim, model_dim, 9, operation_settings=operation_settings)
        self.self_attention_norm = operations.LayerNorm(model_dim, elementwise_affine=False, device=device, dtype=dtype)
        self.self_attention = SelfAttention(
            model_dim, head_dim, operation_settings=operation_settings, inner_dim=inner_dim
        )
        self.feed_forward_norm = operations.LayerNorm(model_dim, elementwise_affine=False, device=device, dtype=dtype)
        self.feed_forward = k5.FeedForward(model_dim, ff_dim, operation_settings=operation_settings)
        self.xattn_bias_table = nn.Parameter(torch.empty(num_timesteps, model_dim, device=device, dtype=torch.float32), requires_grad=False)

    def forward(self, x, time_embed, freqs, t_index, fast=False, transformer_options={}):
        if self.baked_visual_modulation:
            table = self.visual_modulation_table[t_index]
            if table.ndim == 1:
                table = table.unsqueeze(0)
            if table.shape[0] != x.shape[0]:
                table = table.expand(x.shape[0], -1)
            attn, ff = table.unsqueeze(1).chunk(2, dim=-1)
        else:
            attn, _, ff = modulation(self.visual_modulation, time_embed, x.dtype,
                                     transformer_options.get("image_sr_cache")).unsqueeze(1).chunk(3, dim=-1)
        shift, scale, gate = attn.chunk(3, dim=-1)
        ff_shift, ff_scale, ff_gate = ff.chunk(3, dim=-1)
        cache = transformer_options.get("image_sr_cache")
        if cache is not None and self in cache:
            bias = cache[self]
        else:
            bias = comfy.model_management.cast_to(self.xattn_bias_table[t_index], dtype=torch.float32, device=x.device)
            if cache is not None:
                cache[self] = bias
        if fast:  # the same arithmetic in fused kernels; the float32 reductions of the norms run in another order
            out = self.self_attention.forward_fused(ck.adaln(x.float(), scale.float(), shift.float(), eps=1e-5).to(x.dtype), freqs, transformer_options=transformer_options)
            x = (gated_sum(x, out, gate).float() + bias).to(x.dtype)
            out = ck.adaln(x.float(), ff_scale.float(), ff_shift.float(), eps=1e-5).to(x.dtype)
            return gated_sum(x, self.feed_forward(out), ff_gate)
        out = self.self_attention(modulated_norm(self.self_attention_norm, x, shift, scale), freqs, transformer_options=transformer_options)
        x = gated_sum(x, out, gate)
        x = (x.float() + bias).type_as(x)
        out = self.feed_forward(modulated_norm(self.feed_forward_norm, x, ff_shift, ff_scale))
        return gated_sum(x, out, ff_gate)


class OutLayer(k5.OutLayer):
    def forward(self, x, time_embed, grid, cache=None):
        shift, scale = modulation(self.modulation, time_embed, x.dtype, cache).unsqueeze(1).chunk(2, dim=-1)
        x = self.out_layer(modulated_norm(self.norm, x, shift, scale))
        B, (H, W), (ph, pw) = x.shape[0], grid, self.patch_size[1:]
        return x.view(B, H, W, -1, ph, pw).permute(0, 3, 1, 4, 2, 5).reshape(B, -1, H * ph, W * pw)


def rope_freqs(axes_dims, grid, device):
    """The reference's 3D RoPE (Kandinsky5RoPE3D, one frame) as rotation matrices [1, h*w, 1, head_dim/2, 2, 2]."""
    h, w = grid
    args = []
    for axis, (dim, n) in enumerate(zip(axes_dims, (1, h, w))):
        # the reference builds its frequencies on the CPU: exp differs there in the last bit
        freq = torch.exp(-math.log(10000.0) * torch.arange(dim // 2, dtype=torch.float32) / (dim // 2)).to(device)
        a = torch.outer(torch.arange(n, dtype=torch.float32, device=device), freq)
        shape = [1, 1, 1, dim // 2]
        shape[axis] = n
        args.append(a.view(shape).expand(1, h, w, dim // 2))
    args = torch.cat(args, dim=-1).reshape(1, h * w, 1, -1)
    cos, sin = torch.cos(args), torch.sin(args)
    return torch.stack([cos, -sin, sin, cos], dim=-1).view(*args.shape, 2, 2)


class KandinskyImageSR(nn.Module):
    def __init__(self, in_visual_dim=16, out_visual_dim=16, time_dim=512, patch_size=(1, 2, 2), model_dim=2560, ff_dim=10240,
                 num_visual_blocks=50, axes_dims=(32, 48, 48), num_timesteps=19, attention_heads=None,
                 baked_visual_modulation=False, device=None, dtype=None, operations=None):
        super().__init__()
        operation_settings = {"operations": operations, "device": device, "dtype": dtype}
        self.patch_size = tuple(patch_size)
        self.axes_dims = tuple(axes_dims)
        self.dtype = dtype
        head_dim = sum(self.axes_dims)
        if attention_heads is None:
            if model_dim % head_dim:
                raise ValueError(f"model dimension {model_dim} is not divisible by head dimension {head_dim}")
            attention_heads = model_dim // head_dim
        attention_heads = int(attention_heads)
        inner_dim = attention_heads * head_dim
        self.visual_embeddings = k5.VisualEmbeddings(math.prod(patch_size) * in_visual_dim, model_dim, self.patch_size, operation_settings=operation_settings)
        self.visual_transformer_blocks = nn.ModuleList(
            [Block(model_dim, time_dim, ff_dim, head_dim, num_timesteps, operation_settings,
                   inner_dim=inner_dim, baked_visual_modulation=baked_visual_modulation)
             for _ in range(num_visual_blocks)])
        self.out_layer = OutLayer(model_dim, time_dim, out_visual_dim, self.patch_size, operation_settings=operation_settings)
        self.time_embed_table = nn.Parameter(torch.empty(num_timesteps, time_dim, device=device, dtype=torch.float32), requires_grad=False)

    def forward(self, x, t_index, fast=False, transformer_options={}):
        """x: scaled latents [B, 16, H, W] in the compute dtype; t_index: row of the baked timestep tables; fast: ComfyUI's
        fused kernels. Returns the flow prediction
        [B, 16, H, W] in the compute dtype."""
        B, _, H, W = x.shape
        grid = (H // self.patch_size[1], W // self.patch_size[2])
        cache = transformer_options.get("image_sr_cache")
        if cache is not None and "time_embed" in cache:
            time_embed = cache["time_embed"]
        else:
            time_embed = comfy.model_management.cast_to(self.time_embed_table[t_index], dtype=torch.float32, device=x.device).expand(B, -1)
            if cache is not None:
                cache["time_embed"] = time_embed
        if cache is not None and "freqs" in cache:
            freqs = cache["freqs"]
        else:
            freqs = rope_freqs(self.axes_dims, grid, x.device)
            if cache is not None:
                cache["freqs"] = freqs
        x = self.visual_embeddings(x.unsqueeze(2)).flatten(1, 3)

        blocks = self.visual_transformer_blocks
        prefetch_queue = comfy.model_prefetch.make_prefetch_queue(list(blocks), x.device, transformer_options)
        for i, block in enumerate(blocks):
            comfy.model_prefetch.prefetch_queue_pop(prefetch_queue, x.device, block, x.dtype)
            transformer_options["block_index"] = i
            x = block(x, time_embed, freqs, t_index, fast, transformer_options=transformer_options)
        comfy.model_prefetch.prefetch_queue_pop(prefetch_queue, x.device, None)
        return self.out_layer(x, time_embed, grid, cache)


class _OpsConfig:
    def __init__(self, quant_config):
        self.quant_config = quant_config


class ImageSR:
    """The loaded transformer in its patcher, with the release settings read from the file's metadata."""

    def __init__(self, patcher, baked_timesteps, default_timesteps=None, tile_size=1024,
                 overlap=0.25, scaling_factor=0.3611):
        self.patcher = patcher
        self.baked_timesteps = [float(value) for value in baked_timesteps]
        self.default_timesteps = {int(k): float(v) for k, v in (default_timesteps or {}).items()}
        self.tile_size = int(tile_size)
        self.overlap = float(overlap)
        self.scaling_factor = float(scaling_factor)

    def timestep_index(self, timestep):
        for i, t in enumerate(self.baked_timesteps):
            if abs(t - timestep) <= 1e-6:
                return i
        raise ValueError(f"timestep {timestep} is not baked into this model; available: {self.baked_timesteps}")


def _parse_model_metadata(metadata):
    """Return architecture and pipeline settings for both compatible model families."""
    if not metadata:
        raise ValueError("模型缺少 safetensors 元数据，不是受支持的 Kandinsky ImageSR 模型。")

    if metadata.get("model") == "kandinsky_image_sr_2.0":
        # PedroMarinhoDev/ComfyUI-KandinskySR repackaged unbaked-modulation weights.
        try:
            arch = json.loads(metadata["architecture"])
            baked_timesteps = json.loads(metadata["baked_timesteps"])
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise ValueError("模型元数据不完整，无法读取 architecture 或 baked_timesteps。") from error
        default_timesteps = json.loads(metadata.get("default_timesteps", "{}"))
        if not isinstance(default_timesteps, dict):
            raise ValueError("模型中的 default_timesteps 配置不是 JSON 对象。")
        tile_size = int(metadata.get("tile_size", 1024))
        overlap = float(metadata.get("overlap", 0.25))
        scaling_factor = float(metadata.get("vae_scaling_factor", 0.3611))
    else:
        # kandinskylab / LVNodes baked single-file weights (BF16, INT8 ConvRot, W4A8 ConvRot).
        config = metadata.get("kandinsky-imagesr.transformer_config") or metadata.get("config")
        if not config:
            raise ValueError("模型不是受支持的 Kandinsky ImageSR 权重：缺少 transformer 配置。")
        try:
            arch = json.loads(config) if isinstance(config, str) else dict(config)
        except (TypeError, ValueError) as error:
            raise ValueError("模型中的 transformer 配置不是有效 JSON。") from error
        if not isinstance(arch, dict):
            raise ValueError("模型中的 transformer 配置不是 JSON 对象。")
        class_name = arch.get("_class_name")
        if class_name and class_name != "KandinskyImageSRBakedTransformer3DModel":
            raise ValueError(f"不支持的 Kandinsky ImageSR 模型类：{class_name}")
        baked_timesteps = arch.get("baked_timesteps")
        pipeline = metadata.get("pipeline", {})
        try:
            pipeline = json.loads(pipeline) if isinstance(pipeline, str) else dict(pipeline or {})
        except (TypeError, ValueError) as error:
            raise ValueError("模型中的 pipeline 配置不是有效 JSON。") from error
        if not isinstance(pipeline, dict):
            raise ValueError("模型中的 pipeline 配置不是 JSON 对象。")
        default_timesteps = pipeline.get("one_step_t_by_factor", {})
        tile_size = int(pipeline.get("tile_size", 1024))
        overlap = float(pipeline.get("overlap", 0.25))
        scaling_factor = float(metadata.get("vae_scaling_factor", 0.3611))

    if not isinstance(arch, dict) or not baked_timesteps:
        raise ValueError("模型缺少有效的 transformer 架构或 baked_timesteps。")
    if arch.get("visual_cond", False):
        raise ValueError("不支持 visual_cond checkpoints。")
    if arch.get("attention_type", "regular") != "regular":
        raise ValueError("仅支持 Kandinsky ImageSR 的 regular attention。")

    return {
        "arch": arch,
        "baked_timesteps": [float(value) for value in baked_timesteps],
        "default_timesteps": default_timesteps,
        "tile_size": tile_size,
        "overlap": overlap,
        "scaling_factor": scaling_factor,
    }


def load_model(path, dtype=torch.bfloat16, state_dict=None, metadata=None):
    """path: a converted file (tools/convert_image_sr.py). state_dict/metadata: load other weights into the same
    model (the parity tests use the original float32 modulation this way)."""
    load_device = comfy.model_management.get_torch_device()
    offload_device = comfy.model_management.unet_offload_device()
    if state_dict is None:
        state_dict, metadata = comfy.utils.load_torch_file(path, return_metadata=True)
    spec = _parse_model_metadata(metadata)
    arch = dict(spec["arch"])
    arch.pop("_class_name", None)
    arch.pop("visual_cond", None)
    arch.pop("attention_type", None)
    arch.pop("baked_timesteps", None)
    arch.pop("baked_latent_size", None)
    attention_heads = arch.pop("attention_heads", None)
    baked_visual_modulation = bool(arch.pop("baked_visual_modulation", False))

    # the norms run in float32 over bf16 weights, so the ops cast per call
    operations = comfy.ops.manual_cast
    quant_config = comfy.utils.detect_layer_quantization(state_dict, "")
    if quant_config is not None:
        operations = comfy.ops.pick_operations(dtype, dtype, load_device=load_device, model_config=_OpsConfig(quant_config))
    model = KandinskyImageSR(**arch, num_timesteps=len(spec["baked_timesteps"]),
                             attention_heads=attention_heads,
                             baked_visual_modulation=baked_visual_modulation,
                             device=offload_device, dtype=dtype, operations=operations)
    comfy.model_management.archive_model_dtypes(model)
    # attribute access on purpose: main.py rebinds CoreModelPatcher to the dynamic patcher after imports
    patcher = comfy.model_patcher.CoreModelPatcher(model, load_device=load_device, offload_device=offload_device)
    model.load_state_dict(state_dict, strict=True, assign=patcher.is_dynamic())
    log.info("Kandinsky ImageSR: loaded %s (%.1f GB)", os.path.basename(path),
             sum(t.numel() * t.element_size() for t in state_dict.values()) / 2**30)
    return ImageSR(patcher, spec["baked_timesteps"], spec["default_timesteps"],
                   spec["tile_size"], spec["overlap"], spec["scaling_factor"])


def _fused_view(module):
    view = copy.copy(module)
    view._modules = {name: None if child is None else _fused_view(child) for name, child in module._modules.items()}
    if "fused_norm" in view.__dict__:
        view.fused_norm = True
    if hasattr(view, "comfy_cast_weights"):
        view.comfy_cast_weights = True  # weights go to the float16 input's dtype per call
    return view


def vae_encode_fast(vae, pixels):
    """pixels [B, 3, H, W] in [0, 1] on the VAE's device -> raw latents float32, as VAE.encode computes them."""
    return vae.first_stage_model.encode((pixels * 2.0 - 1.0).to(vae.vae_dtype)).float()


def vae_decode_fast(vae, latent, decoder=None):
    """raw latents [B, 16, h, w] on the VAE's device -> pixels [B, 3, H, W] float32 in [0, 1]."""
    if decoder is None:
        decoder = _fused_view(vae.first_stage_model.decoder)
    accumulation = torch.backends.cuda.matmul.allow_fp16_accumulation
    torch.backends.cuda.matmul.allow_fp16_accumulation = True  # the kitchen fp16_conv3d path of the fused convolutions
    try:
        decoded = decoder(latent.to(torch.float16)).float()
        _check_finite(decoded, "VAE decode")
        return ((decoded + 1.0) / 2.0).clamp_(0.0, 1.0)
    finally:
        torch.backends.cuda.matmul.allow_fp16_accumulation = accumulation


log = logging.getLogger("GoohaiKandinskySR")


CREATIVITY_TIMESTEPS = {
    2: (0.07, 0.086, 0.118, 0.134, 0.15, 0.18, 0.21, 0.27, 0.30),
    4: (0.17, 0.1885, 0.207, 0.2255, 0.244, 0.278, 0.312, 0.346, 0.38),
}


def proportional_size(width, height, long_edge):
    scale = long_edge / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def plan_upscale(width, height, input_long_edge, factor, creativity):
    input_long_edge = max(0, min(2048, int(input_long_edge)))
    if input_long_edge == 0 and factor in (8, 16) and max(width, height) >= 3072:
        input_width, input_height = proportional_size(width, height, 3072)
        return proportional_size(width, height, 12288), [(input_width, input_height, 4, creativity)]
    input_long_edge = input_long_edge or max(width, height)
    input_width, input_height = proportional_size(width, height, input_long_edge)
    target = min(input_long_edge * factor, 12288)
    if factor <= 4:
        if input_long_edge * factor > target:
            input_width, input_height = proportional_size(width, height, math.ceil(target / factor))
        return (input_width * factor, input_height * factor), [(input_width, input_height, factor, creativity)]

    # Prefer 2x when it needs at most 25% interpolation enlargement of the first result.
    second_factor = 2 if target <= input_long_edge * 4 * 2.5 else 4
    second_width, second_height = proportional_size(width, height, math.ceil(target / second_factor))
    output_size = proportional_size(width, height, target)
    return output_size, [(input_width, input_height, 4, creativity), (second_width, second_height, second_factor, 1)]


def resize(image, width, height):
    if image.shape[1:3] == (height, width):
        return image
    return F.interpolate(image.movedim(-1, 1), size=(height, width), mode="bicubic",
                         align_corners=False, antialias=True).movedim(1, -1).clamp_(0, 1)


def alpha_background(image, alpha):
    width, height = proportional_size(image.shape[1], image.shape[0], min(512, max(image.shape[:2])))
    pixels = resize(image[None], width, height)[0]
    opacity = resize(alpha[None, ..., None], width, height)[0, ..., 0]
    visible = pixels[opacity > 0.5]
    colors = image.new_tensor([[0, 1, 0], [1, 0, 1], [0, 1, 1]])
    if visible.numel() == 0:
        return colors[0]
    scores = [torch.quantile((visible - color).square().sum(-1), 0.01) for color in colors]
    return colors[max(range(len(scores)), key=lambda i: float(scores[i]))]


def restore_alpha(image, alpha, foreground=None, background=None):
    height, width = image.shape[:2]
    if alpha is None:
        return F.pad(image, (0, 1), value=1.0)
    opacity = alpha[None, None]
    soft = (opacity > 0.01) & (opacity < 0.99)
    edge_low = -F.max_pool2d(-opacity, 5, stride=1, padding=2)
    edge_high = F.max_pool2d(opacity, 5, stride=1, padding=2)
    hard_edge = bool(((edge_low < 0.01) & (edge_high > 0.99) & soft).sum() >= soft.sum() * 0.95)
    hard_band = ((edge_high - edge_low) > 0.5).float() if hard_edge else None
    del opacity, soft, edge_low, edge_high
    guide_width, guide_height = proportional_size(alpha.shape[1], alpha.shape[0], min(1024, max(alpha.shape)))
    reference = resize(foreground[None], guide_width, guide_height)[0].movedim(-1, 0)[None]
    prior = resize(alpha[None, ..., None], guide_width, guide_height).movedim(-1, 1)
    weight = prior.pow(6)
    mass = F.avg_pool2d(weight, 15, stride=1, padding=7, count_include_pad=False)
    color = F.avg_pool2d(reference * weight, 15, stride=1, padding=7, count_include_pad=False) / mass.clamp_min(1e-6)
    color = torch.where(mass > 1e-6, color, reference)
    low = -F.max_pool2d(-prior, 31, stride=1, padding=15)
    high = F.max_pool2d(prior, 31, stride=1, padding=15)
    variation = F.max_pool2d(prior, 3, stride=1, padding=1) + F.max_pool2d(-prior, 3, stride=1, padding=1)
    interior = -F.max_pool2d(-prior, 7, stride=1, padding=3)
    guide = torch.cat([color, low, high, variation, interior, reference], dim=1)

    # Use the background actually reconstructed by the model, including its slight color shift.
    sample_width, sample_height = proportional_size(width, height, min(512, max(width, height)))
    sample = resize(image[None], sample_width, sample_height)[0]
    empty = resize(alpha[None, ..., None], sample_width, sample_height)[0, ..., 0] < 0.001
    if bool(empty.any()):
        background = sample[empty].median(dim=0).values
    result = torch.empty((height, width, 4), dtype=image.dtype, device=image.device)
    rgb_to_xyz = image.new_tensor([[0.4124564, 0.3575761, 0.1804375],
                                   [0.2126729, 0.7151522, 0.0721750],
                                   [0.0193339, 0.1191920, 0.9503041]])
    xyz_to_rgb = image.new_tensor([[3.2404542, -1.5371385, -0.4985314],
                                   [-0.9692660, 1.8760108, 0.0415560],
                                   [0.0556434, -0.2040259, 1.0572252]])
    xs = (torch.arange(width, dtype=torch.float32) + 0.5) * (2.0 / width) - 1.0
    for top in range(0, height, 128):
        comfy.model_management.throw_exception_if_processing_interrupted()
        bottom = min(height, top + 128)
        start, end = max(0, top - 1), min(height, bottom + 1)
        ys = (torch.arange(start, end, dtype=torch.float32) + 0.5) * (2.0 / height) - 1.0
        grid = torch.stack([xs[None].expand(end - start, -1), ys[:, None].expand(-1, width)], dim=-1)
        values = F.grid_sample(guide, grid[None], mode="bilinear", padding_mode="border", align_corners=False)[0].movedim(0, -1)
        fg, minimum, maximum, variation = values[..., :3], values[..., 3:4], values[..., 4:5], values[..., 5:6]
        interior = values[..., 6:7]
        original = F.grid_sample(alpha[None, None], grid[None], mode="bilinear", padding_mode="border", align_corners=False)[0].movedim(0, -1)
        pixels = image[start:end]
        direction = fg - background
        contrast = direction.square().sum(-1, keepdim=True).clamp_min(1e-6)
        keyed = ((pixels - background) * direction).sum(-1, keepdim=True).div(contrast).clamp_(0, 1)
        residual = (pixels - background - keyed * direction).square().sum(-1, keepdim=True)
        confidence = (1.0 - (residual / contrast).sqrt() * 2.0).clamp_(0, 1)
        confidence *= contrast / (contrast + 0.04)
        boundary = ((maximum - minimum) > 0.2) & (minimum < 0.1) & (maximum > 0.7) & (variation > 0.01)
        boundary &= (original > 0.001) & (original < 0.999)
        blend = confidence * boundary
        refined = original + blend * (keyed - original)
        # Keep the model's sharp transition; averaging with the old soft matte recreates a blurry outline.
        refined = torch.where(boundary, ((refined - 0.025) / 0.95).clamp(0, 1), original)
        if hard_edge:
            band = F.grid_sample(hard_band, grid[None], mode="bilinear", padding_mode="border", align_corners=False)[0].movedim(0, -1)
            boundary = (band > 0.01) & (confidence > 0.5)
            # Hard graphics use the reconstructed edge, including pixels just outside the original silhouette.
            refined = torch.where(boundary, ((keyed - 0.06) / 0.88).clamp(0, 1), original)
        background_noise = (original < 0.1) & (keyed < 0.015) & (minimum < 0.01) & (variation > 0.01)
        refined = torch.where(background_noise, 0.0, refined)
        mixing = original + blend * (keyed - original)
        if hard_edge:
            mixing = torch.where(boundary, keyed, original)
        # Regularize low-alpha unmixing: division by tiny opacity amplifies model color errors into bright fringes.
        regularization = 0.04 * (1.0 - mixing).square()
        clean = ((mixing * (pixels - (1.0 - mixing) * background) + regularization * fg)
                 / (mixing.square() + regularization).clamp_min(1e-6)).clamp_(0, 1)
        local_color = torch.where(original >= 0.999, values[..., 7:10], fg)
        reference_chroma = local_color - local_color.mean(dim=-1, keepdim=True)
        luminance = clean.mean(dim=-1, keepdim=True)
        chroma_error = clean - luminance - reference_chroma
        tolerance = 0.015 + 0.015 * mixing.square()
        stable_color = luminance + reference_chroma + chroma_error.clamp(-tolerance, tolerance)
        color_edge = interior < 0.999
        # Keep opaque RGB intact during unmixing; only correct new chroma along the immediate contour.
        clean = torch.where(original >= 0.999, pixels, clean)
        clean = torch.where(color_edge, stable_color.clamp(0, 1), clean)
        # Restore local Lab chroma only on the final translucent pixels; leave luminance and alpha intact.
        translucent = (refined[..., 0] > 1e-4) & (refined[..., 0] < 0.999)
        if bool(translucent.any()):
            source = F.grid_sample(foreground.movedim(-1, 0)[None], grid[None], mode="bilinear",
                                   padding_mode="border", align_corners=False)[0].movedim(0, -1)
            source = torch.where(original < 0.05, fg, source)
            if hard_edge:
                source = torch.where(boundary, fg, source)
            target_lab = _rgb_to_lab_batch(clean[translucent].T[None, :, None], rgb_to_xyz, CIELAB_DELTA, CIELAB_KAPPA)
            source_lab = _rgb_to_lab_batch(source[translucent].T[None, :, None], rgb_to_xyz, CIELAB_DELTA, CIELAB_KAPPA)
            target_lab[:, 1:] = source_lab[:, 1:]
            corrected = _lab_to_rgb_batch(target_lab, xyz_to_rgb, CIELAB_DELTA, CIELAB_KAPPA)
            clean[translucent] = corrected[0, :, 0].T
        clean = torch.where(refined > 1e-4, clean, 0.0)
        rows = slice(top - start, bottom - start)
        result[top:bottom, :, :3] = clean[rows]
        result[top:bottom, :, 3:] = refined[rows]
    return result


def validate_vae(vae):
    vae.throw_exception_if_invalid()
    stage = vae.first_stage_model
    valid = (
        vae.latent_channels == 16 and vae.latent_dim == 2 and vae.downscale_ratio == 8
        and vae.output_channels == 3 and type(stage) is AutoencodingEngine
        and isinstance(stage.encoder, Encoder) and isinstance(stage.decoder, Decoder)
        and stage.encoder.conv_in.weight.shape[1] == 3
        and stage.decoder.conv_in.weight.shape[1] == 16
        and stage.encoder.num_resolutions == 4 and stage.decoder.num_resolutions == 4
    )
    if not valid:
        raise ValueError("Kandinsky 图像超分需要 FLUX.1 的 ae VAE，请选择 ae.safetensors 或外接兼容的 FLUX.1 VAE。")


def tile_positions(length, tile, stride):
    if length <= tile:
        return [0]
    positions = list(range(0, length - tile, stride))
    if positions[-1] + tile < length:
        positions.append(length - tile)
    return positions


def tile_grid(height, width, factor, tile_size, overlap):
    tile = tile_size // factor
    stride = max(1, int(tile * (1 - overlap)))
    return tile, tile_positions(max(height, tile), tile, stride), tile_positions(max(width, tile), tile, stride)


def hann(length, start, end):
    weights = 0.5 - 0.5 * torch.cos(2 * math.pi * torch.arange(length) / length)
    if start:
        weights[:length // 2] = 1
    if end:
        weights[length // 2:] = 1
    return weights


def _check_finite(value, stage):
    if not bool(torch.isfinite(value).all()):
        raise FloatingPointError(f"Kandinsky ImageSR: {stage} produced NaN/Inf")


def _upscale_tile(model, vae, patch, scaling, timestep, t_index, fast, decoder, transformer_options, transformer_memory,
                  seed=None, row=0, column=0):
    device = model.patcher.load_device
    if fast:
        latent = vae_encode_fast(vae, patch.to(vae.device)).to(device) * scaling
    else:
        latent = vae.encode(patch.movedim(1, -1)).to(device).float() * scaling
        # Native VAE calls may offload the transformer between tiles.
        comfy.model_management.load_models_gpu([model.patcher], memory_required=transformer_memory)
    if seed is not None:
        tile_seed = _derive_seed(seed, row, column)
        generator = torch.Generator(device="cpu").manual_seed(tile_seed)
        noise = torch.randn(latent.shape, generator=generator, dtype=torch.float32).to(device=device, dtype=latent.dtype)
        latent = latent + noise * SEED_LATENT_NOISE
    _check_finite(latent, "VAE encode")
    with comfy.model_management.cuda_device_context(device):
        prediction = model.patcher.model(latent.to(model.patcher.model.dtype), t_index, fast,
                                         transformer_options=transformer_options).float()
    corrected = latent - timestep * prediction
    _check_finite(corrected, "transformer")
    if fast:
        decoded = vae_decode_fast(vae, (corrected / scaling).to(vae.device), decoder).cpu()
    else:
        decoded = vae.decode(corrected / scaling).movedim(-1, 1).cpu()
    _check_finite(decoded, "VAE decode")
    if not bool((decoded >= 1.0 / 255.0).any()) and bool((patch >= 1.0 / 255.0).any()):
        raise FloatingPointError("Kandinsky ImageSR: VAE decode produced an entirely black tile from non-black input")
    return decoded


def upscale_image(model, vae, image, factor, creativity, progress, execution, seed=None):
    patcher = model.patcher
    device = patcher.load_device
    fast = execution["fast"]
    timestep = CREATIVITY_TIMESTEPS[factor][creativity]
    t_index = model.timestep_index(timestep)
    tile_size, scaling = model.tile_size, model.scaling_factor
    height, width = image.shape[:2]
    pixels = image.movedim(-1, 0).unsqueeze(0).float().clamp(0, 1).contiguous()
    tile, tops, lefts = tile_grid(height, width, factor, tile_size, model.overlap)
    pad_h, pad_w = max(0, tile - height), max(0, tile - width)
    if pad_h or pad_w:
        pixels = F.pad(pixels, (0, pad_w, 0, pad_h), mode="replicate")

    # Keep the full image on CPU; only a single tile and the models occupy VRAM.
    out_h, out_w = pixels.shape[-2] * factor, pixels.shape[-1] * factor
    accumulator = torch.zeros(1, 3, out_h, out_w)
    weights = torch.zeros(1, 1, out_h, out_w)
    transformer_options = {"prefetch_dynamic_vbars": patcher.is_dynamic(), "image_sr_cache": {}}
    vae_decode = vae.memory_used_decode((1, 16, tile_size // 8, tile_size // 8), vae.vae_dtype)
    transformer_memory = (tile_size // 16) ** 2 * 62 * 1024 + 256 * 2**20
    comfy.model_management.load_models_gpu([patcher, vae.patcher], memory_required=max(transformer_memory, vae_decode))
    decoder = _fused_view(vae.first_stage_model.decoder) if fast else None

    for row, top in enumerate(tops):
        for column, left in enumerate(lefts):
            comfy.model_management.throw_exception_if_processing_interrupted()
            patch = F.interpolate(pixels[:, :, top:top + tile, left:left + tile], size=(tile_size, tile_size),
                                  mode="bicubic", align_corners=False).clamp_(0, 1)
            decoded = None
            try:
                decoded = _upscale_tile(model, vae, patch, scaling, timestep, t_index, fast, decoder,
                                        transformer_options, transformer_memory, seed, row, column)
            except (RuntimeError, FloatingPointError) as error:
                if not fast or isinstance(error, torch.OutOfMemoryError):
                    raise
                log.warning("Kandinsky ImageSR: fast failed (%s); retrying with exact for the rest of this run", error)
                execution["fast"] = fast = False
                decoder = None
                transformer_options["image_sr_cache"].clear()
            if decoded is None:
                # Retry outside the exception handler so failed fast tensors can be released.
                decoded = _upscale_tile(model, vae, patch, scaling, timestep, t_index, False, None,
                                        transformer_options, transformer_memory, seed, row, column)
            weight = (hann(tile_size, row == 0, row == len(tops) - 1)[:, None]
                      * hann(tile_size, column == 0, column == len(lefts) - 1)[None, :])[None, None]
            y, x = top * factor, left * factor
            accumulator[:, :, y:y + tile_size, x:x + tile_size].add_(decoded * weight)
            weights[:, :, y:y + tile_size, x:x + tile_size].add_(weight)
            progress.update(1)

    # Normalize in strips to avoid another full-sized RGB allocation.
    for y in range(0, out_h, tile_size):
        accumulator[:, :, y:y + tile_size].div_(weights[:, :, y:y + tile_size].clamp_min_(1e-6))
    return accumulator[0, :, :height * factor, :width * factor].movedim(0, -1)


def upscale(model, vae, images, input_long_edge, factor, creativity, seed=0):
    validate_vae(vae)
    if images.ndim != 4 or images.shape[-1] not in (3, 4) or min(images.shape[:3]) < 1:
        raise ValueError("Kandinsky 图像超分需要非空 RGB 或 RGBA 图像（IMAGE）。")
    if not 0 <= creativity <= 8:
        raise ValueError("创造力必须在 0～8 之间。")
    if factor not in (2, 4, 8, 16):
        raise ValueError("放大倍数必须是2x、4x、8x或16x。")
    _check_finite(images, "input")
    device = model.patcher.load_device
    fast = device.type == "cuda" and comfy.model_management.supports_dtype(device, torch.float16)
    # Blackwell (RTX 50, sm_120/121): avoid the reported fp16 fast-path black output on torch 2.9.1+cu130.
    if fast and torch.cuda.get_device_capability(device)[0] == 12:
        fast = False
        log.info("Kandinsky ImageSR: using exact on this Blackwell GPU to avoid fast-path black output")
    execution = {"fast": fast}
    width, height = images.shape[2], images.shape[1]
    output_size, stages = plan_upscale(width, height, input_long_edge, factor, creativity)
    total = 0
    for stage_width, stage_height, stage_factor, _ in stages:
        _, tops, lefts = tile_grid(stage_height, stage_width, stage_factor, model.tile_size, model.overlap)
        total += len(tops) * len(lefts)
    progress = comfy.utils.ProgressBar(images.shape[0] * total)
    log.info("Kandinsky GH: %dx%d → %dx%d; %s", width, height, *output_size,
             " → ".join(f"输入{w}x{h}, {scale}x, 创造力{strength}" for w, h, scale, strength in stages))
    if int(seed):
        log.info("Kandinsky ImageSR: latent seed %d", int(seed))
    outputs = []
    transparent = [bool((image[..., 3] < 0.99).any()) for image in images] if images.shape[-1] == 4 else [False] * images.shape[0]
    rgba_output = any(transparent)
    for batch_index, (image, has_alpha) in enumerate(zip(images, transparent)):
        alpha = image[..., 3].to(device="cpu", dtype=torch.float32).clamp(0, 1) if has_alpha else None
        working = image[..., :3].unsqueeze(0).to(device="cpu", dtype=torch.float32)
        foreground = working[0] if has_alpha else None
        background = alpha_background(foreground, alpha) if has_alpha else None
        if has_alpha:
            working = working * alpha[None, ..., None] + background * (1.0 - alpha[None, ..., None])
        for stage_index, (stage_width, stage_height, stage_factor, strength) in enumerate(stages):
            comfy.model_management.throw_exception_if_processing_interrupted()
            working = resize(working, stage_width, stage_height)
            stage_seed = _derive_seed(seed, stage_index, batch_index) if int(seed) else None
            working = upscale_image(model, vae, working[0], stage_factor, strength, progress, execution, stage_seed).unsqueeze(0)
        output = resize(working, *output_size)[0]
        output = restore_alpha(output, alpha, foreground, background) if rgba_output else output
        _check_finite(output, "output")
        outputs.append(output)
    return torch.stack(outputs)


KandinskyModel = io.Custom("KANDINSKY_IMAGE_SR")


def _model_files():
    files = []
    for name in folder_paths.get_filename_list("diffusion_models"):
        if not name.lower().endswith(".safetensors"):
            continue
        path = folder_paths.get_full_path("diffusion_models", name)
        if path is None:
            continue
        try:
            with safe_open(path, framework="pt", device="cpu") as f:
                metadata = f.metadata()
            _parse_model_metadata(metadata)
        except (OSError, SafetensorError, ValueError):
            continue
        files.append(name)
    return sorted(set(files))


def _default_file(files, basename):
    return next((name for name in files if os.path.basename(name) == basename), files[0] if files else None)


class 加载kandinsky模型(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        files = _model_files()
        return io.Schema(
            node_id="加载kandinsky模型", category="💧孤海工具箱/图像",
            description="加载 Kandinsky ImageSR 模型，支持 BF16、INT8 ConvRot 与 W4A8 (INT4) 权重。",
            inputs=[io.Combo.Input("模型", options=files,
                                   default=_default_file(files, "kandinsky_image_sr_2.0_bf16.safetensors"))],
            outputs=[KandinskyModel.Output("模型")],
        )

    @classmethod
    def execute(cls, 模型):
        return io.NodeOutput(load_model(folder_paths.get_full_path_or_raise("diffusion_models", 模型)))


class Kandinsky图像超分(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        models = _model_files()
        vaes = folder_paths.get_filename_list("vae")
        return io.Schema(
            node_id="Kandinsky图像超分", display_name="Kandinsky 图像超分", category="💧孤海工具箱/图像",
            inputs=[
                io.Image.Input("image"),
                io.MultiType.Input(io.Combo.Input("模型", options=models,
                                   default=_default_file(models, "kandinsky_image_sr_2.0_bf16.safetensors")),
                                   [KandinskyModel]),
                io.MultiType.Input(io.Combo.Input("VAE", options=vaes, default=_default_file(vaes, "ae.safetensors")),
                                   [io.Vae]),
                io.Combo.Input("放大倍数", options=["2x", "4x", "8x", "16x"], default="4x", socketless=True),
                io.Int.Input("创造力", default=4, min=0, max=8, socketless=True),
                io.Int.Input("输入长边", default=1024, min=0, max=2048, step=128,
                             display_mode=io.NumberDisplay.slider),
                io.Int.Input("种子", default=0, min=0, max=0xffffffffffffffff,
                             control_after_generate=io.ControlAfterGenerate.randomize,
                             socketless=True, optional=True,
                             tooltip="0 保持原始确定性结果；非 0 种子会为每个瓦片加入极小的潜空间扰动，产生可复现的细节变化。"),
            ],
            outputs=[io.Image.Output("图像")],
            hidden=[io.Hidden.unique_id, io.Hidden.dynprompt], enable_expand=True,
        )

    @classmethod
    def validate_inputs(cls, 模型, VAE, 输入长边):
        # Clamp the size at execution and resolve only the model sources actually used.
        return True

    @classmethod
    def execute(cls, image, 模型, VAE, 放大倍数, 创造力, 输入长边, 种子=0):
        if not isinstance(模型, str) and not isinstance(VAE, str):
            return io.NodeOutput(upscale(
                模型, VAE, image, 输入长边, {"2x": 2, "4x": 4, "8x": 8, "16x": 16}[放大倍数], 创造力, 种子
            ))
        graph = GraphBuilder()
        owner = cls.hidden.unique_id
        inputs = cls.hidden.dynprompt.get_node(owner)["inputs"]
        if isinstance(模型, str):
            model_node = graph.node("加载kandinsky模型", id="model", 模型=模型)
            model_node.set_override_display_id(owner)
            model = model_node.out(0)
        else:
            model = inputs["模型"]
        if isinstance(VAE, str):
            vae_node = graph.node("VAELoader", id="vae", vae_name=VAE)
            vae_node.set_override_display_id(owner)
            vae = vae_node.out(0)
        else:
            vae = inputs["VAE"]
        # Reuse this node after resolving the loaders; no separately registered executor is needed.
        run = graph.node("Kandinsky图像超分", id="upscale", image=inputs["image"], 模型=model, VAE=vae,
                         放大倍数=放大倍数, 输入长边=max(0, min(2048, int(输入长边))), 创造力=创造力,
                         种子=max(0, min(0xffffffffffffffff, int(种子))))
        run.set_override_display_id(owner)
        return io.NodeOutput(run.out(0), expand=graph.finalize())


NODE_CLASS_MAPPINGS = {
    "加载kandinsky模型": 加载kandinsky模型,
    "Kandinsky图像超分": Kandinsky图像超分,
}


NODE_DISPLAY_NAME_MAPPINGS = {"Kandinsky图像超分": "Kandinsky 图像超分"}
