import os
import hashlib
import json
import math
import folder_paths
import numpy as np
import torch
from PIL import Image, ImageOps, ImageSequence
import node_helpers


class LoadImageGoohai:
    _images_directory = "input"

    @classmethod
    def INPUT_TYPES(cls):
        input_dir = folder_paths.get_input_directory()
        files = [
            f for f in os.listdir(input_dir)
            if os.path.isfile(os.path.join(input_dir, f))
        ]
        files = folder_paths.filter_files_content_types(files, ["image"])
        image_files = sorted(f for f in files if f != "无")
        files = ["无"] + image_files
        default_image = image_files[0] if image_files else "无"
        return {
            "required": {
                "image": (files, {
                    "image_upload": True,
                    "default": default_image,
                }),
            },
            "optional": {
                "保留透明通道": ("BOOLEAN", {
                    "default": False,
                    "label_on": "开",
                    "label_off": "关",
                }),
                "crop": ("STRING", {"default": "", "hidden": True, "socketless": True}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("图像", "遮罩", "文件名")
    FUNCTION = "load_image"
    CATEGORY = "💧孤海工具箱/图像"

    @staticmethod
    def _fix_orientation(img):
        try:
            return ImageOps.exif_transpose(img)
        except Exception:
            return img

    @staticmethod
    def _composite_on_white(rgba_img):
        background = Image.new("RGB", rgba_img.size, (255, 255, 255))
        background.paste(rgba_img, mask=rgba_img.split()[3])
        return background

    @classmethod
    def _find_by_pixel_match(cls, image_str):
        clean = str(image_str).split("[")[0].strip()
        base_name = os.path.basename(clean)
        if "painted-output-" in base_name:
            painted_name = base_name.split("__ghm-", 1)[0].replace(
                "painted-output-", "painted-"
            ) + ".png"
        else:
            painted_name = base_name.replace("painted-masked", "painted")
        clipspace_dir = os.path.join(folder_paths.get_input_directory(), "clipspace")
        painted_path = os.path.join(clipspace_dir, painted_name)

        if not os.path.exists(painted_path):
            return None

        try:
            with Image.open(painted_path) as painted_img:
                painted_size = painted_img.size
                painted_np = np.array(painted_img.convert("RGB"))
        except Exception:
            return None

        input_dir = folder_paths.get_input_directory()
        try:
            entries = sorted(
                [
                    f for f in os.listdir(input_dir)
                    if os.path.isfile(os.path.join(input_dir, f))
                    and not f.startswith(".")
                ],
                key=lambda x: os.path.getmtime(os.path.join(input_dir, x)),
                reverse=True,
            )
        except Exception:
            return None

        for filename in entries:
            path = os.path.join(input_dir, filename)
            try:
                with Image.open(path) as img:
                    if img.size != painted_size:
                        continue
                    img_np = np.array(img.convert("RGB"))
                    if np.array_equal(img_np, painted_np):
                        return os.path.splitext(filename)[0]
            except Exception:
                continue

        return None

    @classmethod
    def _find_by_mtime(cls, image_str):
        base = os.path.basename(str(image_str).split("[")[0].strip())
        name = os.path.splitext(base)[0]
        parts = name.split("-")
        try:
            ts_ms = int(parts[-1])
        except (ValueError, IndexError):
            return None

        clipspace_ts = ts_ms / 1000.0
        input_dir = folder_paths.get_input_directory()
        best_file = None
        best_mtime = -1

        for filename in os.listdir(input_dir):
            path = os.path.join(input_dir, filename)
            if not os.path.isfile(path) or filename.startswith("."):
                continue
            mtime = os.path.getmtime(path)
            if mtime <= clipspace_ts and mtime > best_mtime:
                best_mtime = mtime
                best_file = filename

        return os.path.splitext(best_file)[0] if best_file else None

    @classmethod
    def _find_original_filename(cls, image_str):
        name = cls._find_by_pixel_match(image_str)
        if name:
            return name
        return cls._find_by_mtime(image_str)

    @staticmethod
    def _is_empty_selection(image):
        if image is None:
            return True
        value = str(image).strip()
        return not value or value == "无"

    def load_image(self, image, 保留透明通道=False, crop=""):
        if self._is_empty_selection(image):
            return (None, None, "")
        try:
            image_path = folder_paths.get_annotated_filepath(image)
        except Exception:
            return (None, None, "")
        if not os.path.isfile(image_path):
            return (None, None, "")
        is_clipspace = "[input]" in str(image)
        base_name = os.path.basename(str(image).split("[")[0].strip())
        is_output = "painted-output-" in base_name

        clipspace_mask_img = None
        clipspace_source_img = None
        try:
            if is_clipspace:
                clipspace_dir = os.path.dirname(image_path)
                stored_name = os.path.basename(image_path)
                if is_output:
                    stem = stored_name.rsplit(".", 1)[0].split("__ghm-", 1)[0]
                    original_name = stem.replace("painted-output-", "painted-") + ".png"
                    mask_name = stem.replace("painted-output-", "painted-masked-") + ".png"
                    original_path = os.path.join(clipspace_dir, original_name)
                    mask_path = os.path.join(clipspace_dir, mask_name)
                    img = node_helpers.pillow(Image.open, image_path)
                    if os.path.exists(original_path):
                        clipspace_source_img = node_helpers.pillow(
                            Image.open, original_path
                        )
                        clipspace_source_img = self._fix_orientation(
                            clipspace_source_img
                        )
                    if os.path.exists(mask_path):
                        clipspace_mask_img = node_helpers.pillow(Image.open, mask_path)
                        clipspace_mask_img = self._fix_orientation(clipspace_mask_img)
                else:
                    original_name = stored_name.replace("painted-masked", "painted")
                    original_path = os.path.join(clipspace_dir, original_name)
                    if os.path.exists(original_path):
                        img = node_helpers.pillow(Image.open, original_path)
                        clipspace_mask_img = node_helpers.pillow(Image.open, image_path)
                        clipspace_mask_img = self._fix_orientation(clipspace_mask_img)
                    else:
                        img = node_helpers.pillow(Image.open, image_path)
            else:
                img = node_helpers.pillow(Image.open, image_path)
        except Exception:
            return (None, None, "")

        img = self._fix_orientation(img)

        if is_clipspace:
            filename = self._find_original_filename(image)
            if not filename:
                filename = os.path.splitext(
                    os.path.basename(str(image).split("[")[0].strip())
                )[0]
        else:
            filename = os.path.splitext(os.path.basename(image))[0]

        clipspace_mask = None
        mask_source_img = clipspace_mask_img
        if is_output and "A" in img.getbands():
            # The editor stores the final effective mask, including optional
            # hole filling, directly in the output PNG alpha channel. Read it
            # exactly like ComfyUI's official Load Image node.
            mask_source_img = img
        if mask_source_img is not None and "A" in mask_source_img.getbands():
            alpha_np = np.array(mask_source_img.getchannel("A"), dtype=np.uint8)
            mask_np = alpha_np.astype(np.float32) / 255.0
            clipspace_mask = torch.from_numpy(1.0 - mask_np)

        output_images = []
        output_masks = []
        w, h = None, None
        excluded_formats = ["MPO"]

        for frame_index, frame_img in enumerate(ImageSequence.Iterator(img)):
            frame_img = self._fix_orientation(
                node_helpers.pillow(ImageOps.exif_transpose, frame_img)
            )
            if frame_img.mode == "I":
                frame_img = frame_img.point(lambda p: p * (1 / 255))

            has_alpha = "A" in frame_img.getbands()
            source_alpha = None
            if is_output and clipspace_source_img is not None:
                try:
                    source_frame_img = clipspace_source_img.copy()
                    try:
                        source_frame_img.seek(frame_index)
                    except Exception:
                        source_frame_img.seek(0)
                    source_frame_img = self._fix_orientation(source_frame_img)
                    if source_frame_img.size != frame_img.size:
                        resampling = getattr(Image, "Resampling", Image).LANCZOS
                        source_frame_img = source_frame_img.resize(
                            frame_img.size, resampling
                        )
                    if "A" in source_frame_img.getbands():
                        source_alpha = source_frame_img.getchannel("A")
                    else:
                        source_alpha = Image.new("L", source_frame_img.size, 255)
                except Exception:
                    source_alpha = None

            preserve_clipspace_rgb = is_clipspace and has_alpha and (
                "painted-masked" in base_name
                or "painted-output-" in base_name
                or "clipspace-mask-" in base_name
            )
            # Output PNGs use alpha for the effective mask. Restore the image
            # alpha from the paired original so the mask metadata does not make
            # the node's image output transparent.
            if is_output and source_alpha is not None:
                rgba_frame = frame_img.convert("RGBA")
                rgba_frame.putalpha(source_alpha)
                if 保留透明通道:
                    frame = rgba_frame
                else:
                    frame = self._composite_on_white(rgba_frame)
            elif preserve_clipspace_rgb:
                frame = frame_img.convert("RGB")
            elif 保留透明通道 and has_alpha:
                frame = frame_img.convert("RGBA")
            elif has_alpha:
                frame = self._composite_on_white(frame_img.convert("RGBA"))
            else:
                frame = frame_img.convert("RGB")

            if not output_images:
                w, h = frame.size
            if frame.size[0] != w or frame.size[1] != h:
                continue

            image_np = np.array(frame).astype(np.float32) / 255.0
            image_tensor = torch.from_numpy(image_np)[None,]

            if clipspace_mask is not None:
                mask = clipspace_mask
            elif has_alpha:
                mask_np = (
                    np.array(frame_img.getchannel("A")).astype(np.float32)
                    / 255.0
                )
                mask = torch.from_numpy(1.0 - mask_np)
            else:
                mask = torch.zeros(h, w, dtype=torch.float32, device="cpu")

            output_images.append(image_tensor)
            output_masks.append(mask.unsqueeze(0))

        if not output_images:
            return (None, None, filename)
        if len(output_images) > 1 and img.format not in excluded_formats:
            output_image = torch.cat(output_images, dim=0)
            output_mask = torch.cat(output_masks, dim=0)
        else:
            output_image = output_images[0]
            output_mask = output_masks[0]

        bounds = self._crop_bounds(crop, image, w, h)
        if bounds:
            left, top, right, bottom = bounds
            output_image = output_image[:, top:bottom, left:right, :].clone()
            output_mask = output_mask[:, top:bottom, left:right].clone()
        return (output_image, output_mask, filename)

    @staticmethod
    def _crop_bounds(crop, image, width, height):
        if not crop:
            return None
        try:
            settings = json.loads(crop)
        except (TypeError, ValueError):
            return None
        if not isinstance(settings, dict) or settings.get("image") != image:
            return None
        rect = settings.get("rect")
        if not isinstance(rect, list) or len(rect) != 4 or not all(
            isinstance(value, (int, float)) and math.isfinite(value) for value in rect
        ):
            return None
        x, y, width_ratio, height_ratio = rect
        if width_ratio <= 0 or height_ratio <= 0:
            return None
        left = min(width - 1, max(0, math.floor(x * width + .5)))
        top = min(height - 1, max(0, math.floor(y * height + .5)))
        right = min(width, max(left + 1, math.floor((x + width_ratio) * width + .5)))
        bottom = min(height, max(top + 1, math.floor((y + height_ratio) * height + .5)))
        return left, top, right, bottom

    @classmethod
    def IS_CHANGED(cls, image, 保留透明通道=False, crop=""):
        if cls._is_empty_selection(image):
            return "empty"
        try:
            image_path = folder_paths.get_annotated_filepath(image)
        except Exception:
            return "missing"
        if not os.path.isfile(image_path):
            return "missing"
        m = hashlib.sha256()
        m.update(str(crop).encode("utf-8"))
        try:
            with open(image_path, "rb") as f:
                m.update(f.read())
        except OSError:
            return "missing"
        return m.hexdigest()

    @classmethod
    def VALIDATE_INPUTS(cls, image, 保留透明通道=False, crop=""):
        return True


NODE_CLASS_MAPPINGS = {
    "LoadImageGoohai": LoadImageGoohai,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "LoadImageGoohai": "加载图像 孤海",
}
