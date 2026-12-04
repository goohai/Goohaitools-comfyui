"""Exercise tile caching without loading ComfyUI or a diffusion model."""

import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

import cv2
import numpy as np
import torch


SOURCE = Path(__file__).resolve().parents[1] / "nodes" / "Minimax H3 图像高清修复 分块.py"


def load_tile_code():
    names = {
        "_axis_blend", "_registration_image", "_correlation", "_local_offsets",
        "_align_image", "_decode_tile", "H3TiledSampleGH", "H3TiledFinishGH",
    }
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if getattr(node, "name", None) in names]
    namespace = {
        "np": np, "torch": torch, "cv2": cv2, "zlib": zlib,
        "math": __import__("math"), "FEATHER": 96, "COLOR_METHODS": ["无"],
        "io": SimpleNamespace(ComfyNode=object, NodeOutput=lambda *args, **kwargs: args),
        "comfy": SimpleNamespace(
            model_management=SimpleNamespace(throw_exception_if_processing_interrupted=lambda: None),
            utils=SimpleNamespace(ProgressBar=lambda total: SimpleNamespace(update=lambda n: None)),
        ),
        "_report_tile": lambda *args: None,
    }
    exec(compile(tree, str(SOURCE), "exec"), namespace)
    return namespace


class TileCacheTests(unittest.TestCase):
    def setUp(self):
        self.code = load_tile_code()

    def test_original_failure_and_c_order_bytes(self):
        tile = torch.rand(1, 3, 37, 53).permute(0, 2, 3, 1)[0].numpy()
        clipped = np.clip(tile, 0, 1)
        self.assertFalse(clipped.flags.c_contiguous)
        with self.assertRaises(BufferError):
            zlib.compress(memoryview(clipped))
        restored = np.frombuffer(zlib.decompress(zlib.compress(tile.tobytes())), np.float32)
        np.testing.assert_array_equal(restored.reshape(tile.shape), tile)

    def test_decode_returns_contiguous_pixels(self):
        for height, width, mode in [(37, 53, "small"), (80, 96, "flat"), (80, 96, "low_ecc"),
                                    (80, 96, "large_shift"), (37, 53, "resize")]:
            with self.subTest(mode=mode):
                torch.manual_seed(21)
                decoded = torch.rand(1, 3, height, width).permute(0, 2, 3, 1)
                if mode == "flat":
                    decoded.fill_(0.5)
                reference = decoded[0].numpy().copy()
                if mode == "resize":
                    reference = reference[::2, ::2]
                self.code["nodes"] = SimpleNamespace(
                    VAEDecode=lambda: SimpleNamespace(decode=lambda *args: (decoded,)),
                )
                matrix = np.eye(2, 3, dtype=np.float32)
                if mode == "large_shift":
                    matrix[0, 2] = 100
                with patch.object(cv2, "findTransformECC", return_value=(0.5 if mode == "low_ecc" else 1, matrix)):
                    tile = self.code["_decode_tile"](None, reference, None, lambda *args: None)
                expected = decoded[0].numpy()
                if mode == "resize":
                    expected = cv2.resize(expected, reference.shape[1::-1], interpolation=cv2.INTER_CUBIC)
                self.assertTrue(tile.flags.c_contiguous)
                self.assertEqual(tile.dtype, np.float32)
                np.testing.assert_array_equal(tile, np.clip(expected, 0, 1))
                self.assertIs(np.ascontiguousarray(tile), tile)

    def test_sample_cache_and_finish_preserve_pixels(self):
        rng = np.random.default_rng(21)
        image = torch.from_numpy(rng.random((2, 101, 449, 3), dtype=np.float32))
        xs, ys = [(0, 353), (97, 449)], [(0, 101)]
        # Simulate different decoder layouts, including future callers bypassing _decode_tile.
        layouts = {
            "C": lambda x: np.array(x, order="C"),
            "F": np.asfortranarray,
            "CHW": lambda x: np.ascontiguousarray(x.transpose(2, 0, 1)).transpose(1, 2, 0),
            "negative_strides": lambda x: x[::-1].copy()[::-1],
        }
        for name, layout in layouts.items():
            with self.subTest(layout=name):
                self.code["_sample_tile"] = lambda *args: None
                self.code["_decode_tile"] = lambda vae, reference, samples, report: layout(reference)
                conditions = {
                    "output_width": 449, "output_height": 101, "xs": xs, "ys": ys,
                    "plan": "test", "encoded": [None] * 4,
                }
                tiles, = self.code["H3TiledSampleGH"].execute(
                    image, None, None, conditions, 21, 1, "euler", "normal", "test",
                )
                expected_tiles = [image[b, :, left:right].numpy() for b in range(2) for left, right in xs]
                for (packed, shape), expected in zip(tiles["repaired"], expected_tiles):
                    actual = np.frombuffer(zlib.decompress(packed.numpy().tobytes()), np.float32).reshape(shape)
                    np.testing.assert_array_equal(actual, expected)
                finished, = self.code["H3TiledFinishGH"].execute(
                    image, tiles, "无", "test", False, None, None, None,
                )
                np.testing.assert_allclose(finished.numpy(), image.numpy(), rtol=1e-6, atol=1e-7)


if __name__ == "__main__":
    unittest.main()
