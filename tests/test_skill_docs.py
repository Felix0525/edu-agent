"""Check local Skill references and examples against the actual delivery validators."""
import json
from pathlib import Path
import re
import sys
import unittest
from urllib.parse import unquote, urlsplit

SKILL = Path(__file__).resolve().parents[1] / "skills" / "paper-analysis"
sys.path[:0] = [str(SKILL), str(SKILL / "runtime")]
from reset_result import normalize, review_errors
from tools import paper


class SkillDocsTests(unittest.TestCase):
    def test_local_link_targets(self):
        for path in SKILL.rglob("*"):
            if path.suffix not in {".md", ".txt"} or not path.is_file():
                continue
            for link in re.findall(r"\]\(([^)\n]+)\)", path.read_text(encoding="utf-8")):
                target = urlsplit(link)
                if target.scheme or target.netloc or not target.path:
                    continue
                with self.subTest(document=path.relative_to(SKILL), link=link):
                    self.assertTrue((path.parent / unquote(target.path)).is_file())

    def assert_reviewable(self, draft, *, card_mode=False, **evidence):
        sizes = {page["input_image_index"]: (1240, 1754) for page in draft["input_images"]}
        _, errors, hints, answers, shared, _ = normalize(
            draft, sizes, paper.DEFAULT_DELIVERY, {}, {}, card_mode=card_mode)
        self.assertEqual(errors, [])
        self.assertEqual(hints, [])
        coverage = [{"input_image_index": i, "coverage_evidence": "已核对示例页"} for i in sizes]
        review = {"input_images": coverage, **evidence}
        self.assertEqual(review_errors(review, sizes, {}, answers, shared), [])

    def test_compact_draft_needs_no_missing_answer_record(self):
        text = (SKILL / "references/output.md").read_text(encoding="utf-8")
        blocks = re.findall(r"^```json\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
        draft, = [json.loads(block) for block in blocks if '"input_images"' in block]
        answer = draft["input_images"][0]["questions"][0]["answers"][0]
        self.assertTrue(answer["standard_answer"].strip())
        self.assertTrue(answer["correct_rule"].strip())
        self.assert_reviewable(draft)

    def test_printed_initials_complete_each_word_exactly_once(self):
        text = (SKILL / "references/examples/printed-initials.md").read_text(encoding="utf-8")
        rows = [re.findall(r"`([^`]+)`", line) for line in text.splitlines() if line.startswith("|") and "【" in line]
        self.assertEqual(len(rows), 3)
        for (stem, target, answer), expected in zip(rows, [
            "the beginning of winter", "in need with their study", "the beginning of winter",
        ]):
            self.assertEqual(stem.replace("______", "【第1作答位】"), target)
            self.assertEqual(target.replace("【第1作答位】", answer), expected)
        self.assertEqual([answer for _, _, answer in rows], ["eginning", "eed", "beginning"])

    def test_card_with_only_printed_section_and_number(self):
        answer = {
            "index": 1, "input_image_index": 1, "type": "填空题",
            "answer_stem": "作答说明：在第31题横线上填写语法填空答案。",
            "answer_position_type": "underline", "answer_location_desc": "语法填空栏第31题右侧横线",
            "option_codes": [], "standard_answer": "",
            "answer_parts": [{"input_image_index": 1, "bbox": [100, 260, 320, 282]}],
        }
        question = {
            "id": 1, "input_image_index": 1, "question_code": "31",
            "question_stem": "语法填空 第31题", "question_parts": [], "answers": [answer],
        }
        draft = {"subject": "英语", "materials": [],
                 "input_images": [{"input_image_index": 1, "questions": [question]}]}
        self.assert_reviewable(
            draft, card_mode=True,
            input_limitations=[{"scope": "第31题", "missing": "对应题文", "input_image_indices": [1],
                                "evidence": "卡上仅有栏目、题号与横线，试卷缺少对应题文。"}],
            missing_answer_evidence=[{"question_id": 1, "answer_index": 1, "evidence": "缺少题文，无法求解。"}],
        )


if __name__ == "__main__":
    unittest.main()
