"""Offline geometry checks on original pixels and bundled Skill examples."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

SKILL = Path(__file__).resolve().parents[1] / "skills" / "paper-analysis"
sys.path[:0] = [str(SKILL), str(SKILL / "runtime")]
from paper_reset_mcp import ResetTools
from tools import image_geometry, paper


def page(*boxes, size=(1200, 900)):
    image = Image.new("RGB", size, "white")
    for box in boxes:
        ImageDraw.Draw(image).rectangle(box, outline="black", width=3)
    return image


def broken_column(right=700, thickness=3, slope=0):
    image = page((100, 100, right, 800))
    draw = ImageDraw.Draw(image)
    draw.line((100, 450, right, 450 + slope), fill="black", width=thickness)
    # Repeated four-pixel gaps leave no long continuous stroke on the right.
    for y in range(110, 790, 30):
        draw.rectangle((right - 2, y, right, y + 3), fill="white")
    return image


def example(name):
    with Image.open(SKILL / "references" / "examples" / (name + ".jpg")) as source:
        return source.convert("RGB")


def detect(image, region=None, kinds=("frame",)):
    region = region or [0, 0, *image.size]
    return paper.detect(image, region, image.crop(region), kinds)


def frames(image, region=None):
    return [row["bbox"] for row in detect(image, region)]


class FrameTests(unittest.TestCase):
    def assert_box(self, boxes, expected, tolerance=5):
        matches = [box for box in boxes if max(abs(a - b) for a, b in zip(box, expected)) <= tolerance]
        self.assertEqual(len(matches), 1, (expected, boxes))

    def test_same_medium_frame_in_full_and_tight_views(self):
        box = (300, 500, 1600, 990)
        image = page(box, size=(2480, 1754))
        full = frames(image)
        self.assert_box(full, box)
        self.assertEqual(frames(image, [250, 450, 1650, 1040]), full)
        self.assertEqual(frames(image, [290, 490, 1610, 1000]), full)
        self.assertEqual(frames(image, [290, 590, 1610, 1000]), [])

    def test_nested_shared_and_double_edges(self):
        outer = (60, 60, 1140, 840)
        left, right = (130, 120, 600, 740), (600, 120, 1030, 740)
        boxes = frames(page(outer, left, right))
        for box in (outer, left, right):
            self.assert_box(boxes, box)
        self.assertEqual(len(frames(page(outer, (66, 66, 1134, 834)))), 1)
        self.assertEqual(len(frames(page((0, 0, 1199, 899), outer))), 1)

    def test_broken_strokes_need_real_ink_on_all_four_sides(self):
        box = (60, 60, 1140, 840)
        image = page(box)
        draw = ImageDraw.Draw(image)
        draw.rectangle((250, 55, 265, 70), fill="white")
        draw.rectangle((1130, 350, 1150, 365), fill="white")
        self.assert_box(frames(image), box)
        draw.rectangle((50, 50, 70, 850), fill="white")
        self.assertEqual(frames(image), [])

    def test_repaired_neighbors_use_page_coordinates_without_a_combined_outline(self):
        image = broken_column()
        for view, expected in (
            (image, [(100, 100, 700, 450), (100, 450, 700, 800)]),
            (image.transpose(Image.Transpose.TRANSPOSE), [(100, 100, 450, 700), (450, 100, 800, 700)]),
        ):
            boxes = frames(view, [80, 80, 830, 830])
            self.assertEqual(len(boxes), 2)
            for box in expected:
                self.assert_box(boxes, box)
        self.assertEqual(frames(image, [80, 80, 680, 830]), [])  # Entire right edge cropped off.

    def test_repair_distinguishes_a_damaged_divider_from_an_inset_writing_line(self):
        image = broken_column()
        draw = ImageDraw.Draw(image)
        draw.rectangle((393, 448, 406, 452), fill="white")
        for view in (image, image.transpose(Image.Transpose.TRANSPOSE)):
            self.assertFalse(any(x < 110 and y < 110 and r > 690 and b > 690 for x, y, r, b in frames(view)))
        # Similar ink coverage, but neither end touches the column sides.
        draw.rectangle((103, 448, 697, 452), fill="white")
        draw.line((126, 450, 674, 450), fill="black", width=3)
        self.assert_box(frames(image), (100, 100, 700, 800))

    def test_one_pixel_divider_inside_a_wide_broken_frame(self):
        for slope in (0, 5):
            image = broken_column(right=1100, thickness=1, slope=slope)
            ImageDraw.Draw(image).rectangle((393, 445, 406, 460), fill="white")
            self.assertEqual(frames(image), [])

    def test_real_card_frames_survive_internal_figures_and_grid_lines(self):
        # Both crops have one physical outline, regardless of how the subquestions use it.
        self.assert_box(frames(example("card-separate-areas")), (24, 7, 724, 1445))
        self.assert_box(frames(example("card-shared-grids")), (18, 16, 706, 514))

    def test_repair_appends_to_mixed_candidates_without_renumbering(self):
        image = broken_column()
        ImageDraw.Draw(image).rectangle((820, 600, 1110, 750), outline="black", width=3)
        kinds = ["line", "frame", "horizontal_ink"]
        with patch.object(image_geometry, "repaired_large_frames", return_value=[]):
            original = detect(image, kinds=kinds)
        self.assertEqual({v["kind"] for v in original}, set(kinds))
        mixed = detect(image, kinds=kinds)
        self.assertEqual(mixed[:len(original)], original)
        self.assertEqual([v["kind"] for v in mixed[len(original):]], ["frame", "frame"])
        self.assertEqual([v["id"] for v in mixed], [f"C{i + 1}" for i in range(len(mixed))])

    def test_non_frame_kinds_skip_frame_detectors(self):
        image = page((50, 40, 1050, 790))
        with patch.object(image_geometry, "rectangular_frames", side_effect=AssertionError), \
                patch.object(image_geometry, "repaired_large_frames", side_effect=AssertionError), \
                patch.object(image_geometry, "closed_frames", side_effect=AssertionError):
            lines = detect(image, kinds=["line"])
            detect(image, kinds=["cell", "horizontal_ink"])
        self.assertTrue(lines)
        mixed = detect(image, kinds=paper.DETECTION_KINDS)
        self.assertEqual([v["bbox"] for v in lines], [v["bbox"] for v in mixed if v["kind"] == "line"])
        self.assertEqual(frames(image), [v["bbox"] for v in mixed if v["kind"] == "frame"])

    def test_grid_groups_and_existing_table_rows(self):
        groups = frames(example("pinyin-word-grids"))
        self.assertEqual(len(groups), 3)
        for box in [(17, 51, 182, 133), (224, 50, 535, 132), (577, 47, 886, 132)]:
            self.assert_box(groups, box)
        table = example("vocabulary-table")
        self.assertEqual(len(frames(table)), 14)  # 13 printed rows and the outline
        self.assertEqual(len(detect(table, kinds=["cell"])), 72)
        region = [0, 0, 1173, 260]
        self.assertEqual(len(frames(table, region)), 3)
        self.assertEqual(len(detect(table, region, ["cell"])), 12)

    def test_printed_prompts_and_ordinary_text(self):
        prompts = frames(example("diagram-numbered-answer-lines"), [0, 0, 1080, 195])
        self.assertEqual(len(prompts), 4)
        self.assert_box(prompts, [702, 145, 808, 185])
        self.assertEqual(len(frames(example("listening-order-brackets"))), 6)
        for name in ("math-shared-stem", "inline-blanks"):
            self.assertEqual(frames(example(name)), [])

    def test_mcp_uses_the_same_ids_and_pixels_in_both_modes(self):
        for card in (False, True):
            with self.subTest(card=card), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                inputs = root / "input"
                (inputs / "image").mkdir(parents=True)
                page((100, 130, 1100, 760)).save(inputs / "image/1.png")
                if card:
                    (inputs / "paper").mkdir()
                    page((10, 10, 300, 200)).save(inputs / "paper/1.png")
                host = ResetTools(SKILL, root, [])
                self.assertEqual(host.card_mode, card)
                args = {"kinds": ["frame"], "plan": [{"input_image_index": 1, "region": [65, 65, 1160, 820]}],
                        "images": "marked"}
                reply = host.call("detect_image", args)["content"]
                self.assertEqual(reply[1]["type"], "image")
                row = json.loads(reply[0]["text"])["measurements"][0]
                registry = host.v4.regions()
                self.assertEqual(row["candidates"], registry[row["evidence_id"]]["candidates"])
                candidate, = row["candidates"]
                self.assertEqual(candidate["id"], "C1")
                self.assertEqual(candidate["boundary_status"], "candidate_unverified")
                resolved = paper.resolve_part({"region_id": row["evidence_id"], "candidate_id": "C1"},
                                              registry, host.v4.sizes, answer_slot=True)
                self.assertEqual(candidate["bbox"], resolved["bbox"])
                self.assert_box([resolved["bbox"]], [100, 130, 1100, 760])
                repeat = json.loads(host.call("detect_image", args)["content"][0]["text"])
                self.assertTrue(repeat["image_cache_hit"])
                self.assertEqual(row, repeat["measurements"][0])


if __name__ == "__main__":
    unittest.main()
