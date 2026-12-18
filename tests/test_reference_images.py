"""Host-only previews must preserve reference coordinates and the original MCP path."""
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

SKILL = Path(__file__).resolve().parents[1] / "skills" / "paper-analysis"
sys.path[:0] = [str(SKILL), str(SKILL / "runtime")]
from paper_reset_mcp import ResetTools, reference_display_size


class ReferenceImagesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for group in ("image", "answer"):
            (root / "input" / group).mkdir(parents=True)
        Image.new("RGB", (100, 80), "white").save(root / "input/image/1.png")
        self.page = root / "input/answer/1.png"
        Image.new("RGB", (100, 80), "white").save(self.page)
        self.host = ResetTools(SKILL, root, ["--reference-preview-limits", "128", "100000"])

    def read(self, **args):
        return self.host.call("read_reference_image", {"role": "answer", "page": 1, **args})

    def test_target_matches_pi_rounding_and_preserves_extreme_aspect_fallback(self):
        self.assertEqual(reference_display_size([2480, 3320], 2000), [1494, 2000])
        self.assertEqual(reference_display_size([4000, 2001], 2000), [2000, 1001])
        self.assertEqual(reference_display_size([1, 5000], 2000), [1, 5000])

    def test_lossless_small_and_sparse_previews_keep_nominal_coordinates(self):
        small = self.read()
        self.assertNotIn("preview", small["_meta"])
        self.assertEqual(base64.b64decode(small["content"][1]["data"]), self.page.read_bytes())
        large = self.read(zoom=2)
        self.assertEqual(large["_meta"]["preview"], {
            "originalWidth": 200, "originalHeight": 160, "width": 128, "height": 102,
        })
        self.assertEqual(large["content"][1]["mimeType"], "image/png")
        self.host.reference_limits = None
        original = self.read(zoom=2)
        self.assertNotIn("preview", original["_meta"])
        self.assertEqual(large["content"][0], original["content"][0])
        for reply, size in [(original, (200, 160)), (large, (128, 102))]:
            with Image.open(BytesIO(base64.b64decode(reply["content"][1]["data"]))) as image:
                self.assertEqual(image.size, size)

    def test_detailed_page_is_resized_once_after_orientation_and_cropping(self):
        page = Image.frombytes("RGB", (100, 80), random.Random(1).randbytes(100 * 80 * 3))
        exif = Image.Exif()
        exif[274] = 6
        page.save(self.page, exif=exif)
        region = [5, 5, 75, 95]
        reply = self.read(region=region, zoom=2)
        meta = json.loads(reply["content"][0]["text"])
        self.assertEqual(meta["region"], region)
        self.assertEqual(meta["image_size"], [140, 180])
        self.assertEqual(reply["content"][1]["mimeType"], "image/jpeg")
        # Pi limits width before height, so 140×180 → 128×165 → 99×128.
        expected = page.transpose(Image.Transpose.ROTATE_270).crop(region).resize((99, 128), Image.Resampling.LANCZOS)
        out = BytesIO()
        expected.save(out, "JPEG", quality=85, subsampling=0, optimize=True)
        self.assertEqual(base64.b64decode(reply["content"][1]["data"]), out.getvalue())

    def test_strict_base64_budget_and_tool_limit(self):
        length = len(self.read(zoom=2)["content"][1]["data"])
        self.host.reference_limits = [128, length]
        fallback = self.read(zoom=2)
        self.assertNotIn("preview", fallback["_meta"])
        self.host.reference_limits = None
        self.assertEqual(fallback["content"], self.read(zoom=2)["content"])
        self.host.reference_limits = [128, length + 1]
        self.assertIn("preview", self.read(zoom=2)["_meta"])
        with patch.dict(os.environ, PAPER_MCP_IMAGE_BYTES="1"):
            with self.assertRaisesRegex(ValueError, "参考图附件过大"):
                self.read(zoom=2)
