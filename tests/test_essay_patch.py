"""Only an explicit, unambiguous missing essay type may be patched on a question."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from PIL import Image

SKILL = Path(__file__).resolve().parents[1] / "skills" / "paper-analysis"
sys.path[:0] = [str(SKILL), str(SKILL / "runtime")]
from paper_reset_mcp import ResetTools


UPDATE = {"question_id": 1, "question_fields": {"type": "作文题"}}
ANSWER = {
    "index": 1, "input_image_index": 1, "type": "作文题", "answer_stem": "给朋友写一封信。",
    "standard_answer": "", "answer_parts": [{"input_image_index": 1, "bbox": [5, 20, 95, 75]}],
}
ESSAY = {
    "id": 1, "input_image_index": 1, "question_code": "1", "question_stem": ANSWER["answer_stem"],
    "question_parts": [], "essay_genre": "应用文", "essay_title": "", "answers": [ANSWER],
}


class EssayPatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "input/image").mkdir(parents=True)
        Image.new("RGB", (100, 80), "white").save(self.root / "input/image/1.png")
        self.path = self.root / "work/draft.json"

    def write_draft(self, *questions):
        if not hasattr(self, "host"):
            self.host = ResetTools(SKILL, self.root, ["--no-question-boxes"])
        self.draft = {"subject": "语文", "materials": [],
                      "input_images": [{"input_image_index": 1, "questions": list(questions)}]}
        self.path.write_text(json.dumps(self.draft, ensure_ascii=False), encoding="utf-8")

    def call(self, tool, **args):
        result = self.host.call(tool, {"draft": "work/draft.json", **args})
        return json.loads(result["content"][0]["text"])

    def assert_rejected(self, *updates):
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.call("patch_draft", updates=list(updates))
        self.assertEqual(self.path.read_bytes(), original)

    def test_with_answer_key_reports_only_the_missing_question_type(self):
        (self.root / "input/answer").mkdir()
        Image.new("RGB", (100, 80), "white").save(self.root / "input/answer/1.png")
        self.write_draft(ESSAY)
        original = self.path.read_bytes()
        result = self.call("validate_draft")
        self.assertEqual(result["status"], "invalid")
        issue, = result["errors"]
        self.assertEqual(issue["path"], "input_images[0].questions[0].type")
        self.assertEqual(issue["code"], "missing_essay_type")
        self.assertEqual(issue["update"], UPDATE)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.call("patch_draft", updates=[issue["update"]])["status"], "patched")
        self.assertEqual(self.call("validate_draft")["status"], "valid_structure")

    def test_rejects_conflicting_or_incomplete_evidence(self):
        cases = [
            {"type": "作文题"}, {"type": "填空题"}, {"type": ""}, {"type": None},
            {"essay_genre": "议论文"}, {"essay_title": None}, {"answers": []},
            {"answers": [ANSWER, {**ANSWER, "index": 2}]},
        ] + [{"answers": [{**ANSWER, **fields}]} for fields in (
            {"type": "开放题"}, {"standard_answer": "正文"}, {"correct_rule": "按要点"},
            {"knowledge_points": ["写作"]}, {"answer_source": {}},
        )]
        for fields in cases:
            with self.subTest(fields=fields):
                self.write_draft({**ESSAY, **fields})
                self.assert_rejected(UPDATE)
        self.write_draft(ESSAY, {**ESSAY, "answers": []})
        self.assert_rejected(UPDATE)

    def test_rejects_ambiguous_updates_and_manufactured_evidence(self):
        self.write_draft(ESSAY)
        self.assert_rejected(UPDATE, UPDATE)
        self.assert_rejected({**UPDATE, "question_id": True})
        self.assert_rejected({**UPDATE, "answer_index": 1})
        self.assert_rejected({**UPDATE, "question_fields": {"type": "作文题", "essay_title": "新标题"}})
        self.write_draft({**ESSAY, "answers": [{**ANSWER, "standard_answer": "正文"}]})
        self.assert_rejected({"question_id": 1, "answer_index": 1, "fields": {"standard_answer": ""}}, UPDATE)

    def test_mixed_batch_validates_the_whole_draft_before_writing(self):
        answer = {**ANSWER, "type": "填空题", "answer_stem": "天上有______。",
                  "standard_answer": "白云", "answer_parts": [{"input_image_index": 1, "bbox": [5, 2, 40, 8]}]}
        other = {"id": 2, "input_image_index": 1, "question_code": "2", "question_parts": [],
                 "question_stem": answer["answer_stem"], "answers": [answer]}
        self.write_draft(ESSAY, other)
        original = self.path.read_bytes()
        self.assertEqual(self.call("patch_draft", updates=[UPDATE])["status"], "invalid")
        self.assertEqual(self.path.read_bytes(), original)
        parts = [{"input_image_index": 1, "bbox": [5, 2, 40, 16]}]
        fix = {"question_id": 2, "answer_index": 1, "fields": {"answer_parts": parts}}
        self.assertEqual(self.call("patch_draft", updates=[UPDATE, fix])["status"], "patched")
        self.draft["input_images"][0]["questions"][0] = {**ESSAY, "type": "作文题"}
        answer["answer_parts"] = parts
        self.assertEqual(json.loads(self.path.read_bytes()), self.draft)


if __name__ == "__main__":
    unittest.main()
