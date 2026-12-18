"""提供独立的卷面观察、候选、局部修订、核查和导出命令。"""

import argparse
from collections import Counter
from hashlib import sha256
import json
import re
import unicodedata
from math import isfinite
from os import environ
from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import evidence_registry, image_geometry, input_images, mineru_evidence, yolo_evidence
from tools.image_geometry import grid_axes, parenthesis_pairs, printed_parenthesis_pairs, printed_rows
from tools.report_render import jpeg_url, render_embedded, write_pair
from tools.delivery_policy import DEFAULT_DELIVERY, DeliveryPolicy, add_delivery_options

DETECTION_KINDS = ("line", "brackets", "frame", "cell")
MEASUREMENT_KINDS = (
    "ink_row", "horizontal_ink", "vertical_ink", "curved_ink", "row_line", "printed_brackets", "short_line", "ruled_line", "tilted_line",
)
MEASUREMENT_SOURCES = {"horizontal_ink": "horizontal_ink", "line": "horizontal_ink",
                       "row_line": "horizontal_ink", "ruled_line": "horizontal_ink"}
SCORE_POINT_TYPES = frozenset({"解答题", "作图题", "证明题", "图形题", "实验探究题", "问答题"})
SOLUTION_NOTE_FIELDS = ("fallibility_error_analysis", "solve_thought")
ESSAY_FIELDS = ("essay_genre", "essay_title")
ESSAY_GENRES = ("记叙文", "想象文", "应用文", "不限文")
SUBJECTS = ("数学", "语文", "英语", "物理", "化学", "地理", "生物", "历史", "政治", "科学", "未知")
KNOWLEDGE_POINT_SUBJECTS = frozenset({"数学", "物理", "生物", "化学"})
OCR_WINDOW_SIZE = 30
MIN_ANSWER_HEIGHT_PX = 12
ANSWER_TYPES = frozenset({"", "选择题", "填空题", "判断题", "听力题", "翻译题", "连线题", "简答题", "问答题", "开放题", "作文题", "计算题", "证明题", "解答题", "作图题", "图形题", "实验探究题", "其他题型"})
INK_ONLY_KINDS = frozenset({"horizontal_ink", "vertical_ink", "curved_ink", "row_line", "ruled_line", "short_line", "ink_row", "tilted_line"})


def canonical_code(code):
    """兼容题号中全角数字、括号以及常见的印刷前后缀。"""
    code = "".join(unicodedata.normalize("NFKC", str(code)).split()).strip(".、:：")
    return code[1:-1] if code.startswith("(") and code.endswith(")") and code[1:-1].isdigit() else code


def choice_code(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def valid_choice_answer(text, codes):
    """接受原印刷代码、分隔代码或可拆成不重复代码的紧凑多选。"""
    value = choice_code(text)
    if not value or value in codes:
        return True
    parts = re.split(r"[\s,，、;；/]+", value)
    if len(parts) > 1:
        return all(p in codes for p in parts) and len(set(parts)) == len(parts)
    # Avoid exponential search for arbitrary option strings; accept compact letters/digits only.
    return all(len(code) == 1 for code in codes) and all(c in codes for c in value) and len(set(value)) == len(value)



def read(path):
    """读宿主提交的 UTF-8 JSON。"""
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read_result(path):
    """读取页级 CLI 使用的结果对象。"""
    result = read(path)
    if not isinstance(result, dict) or result.get("subject") not in SUBJECTS:
        raise ValueError("subject 应为以下值之一：" + "、".join(SUBJECTS))
    if not isinstance(result.get("input_images"), list):
        raise ValueError("input_images 应为原图数组")
    materials = result.get("materials", [])
    if not isinstance(materials, list):
        raise ValueError("materials 应为数组")
    return {"subject": result["subject"], "input_images": result["input_images"], "materials": materials,
            "question_groups": result.get("question_groups", []),
            **({"option_banks": result["option_banks"]} if "option_banks" in result else {})}


def save_new(path, data):
    """保存新版本。文件已存在时保留已有工作。"""
    output = path.open("x", encoding="utf-8")
    try:
        with output:
            json.dump(data, output, ensure_ascii=False, indent=2)
    except (OSError, TypeError, ValueError):
        path.unlink(missing_ok=True)
        raise


def nonempty(text):
    """核对用户可回查的卷面证据或正文。"""
    return isinstance(text, str) and bool(text.strip())


def frame(box, size):
    """验证 EXIF 校正后原图的整数像素边界。"""
    return (isinstance(box, list) and len(box) == 4 and all(type(value) is int for value in box)
            and 0 <= box[0] < box[2] <= size[0] and 0 <= box[1] < box[3] <= size[1])


def check_parts(parts, sizes, input_image_index=None):
    """验证分块自身所在图和框，保留跨页作答的原图坐标。"""
    if not isinstance(parts, list) or not parts:
        raise ValueError("需要至少一个分块")
    for part in parts:
        index = part["input_image_index"]
        if (type(index) is not int or index not in sizes or (input_image_index is not None and index != input_image_index)
                or not frame(part["bbox"], sizes[index])):
            raise ValueError(f"分块页或坐标无效：{part}")


def answer_height_error(part):
    """按原图像素检查作答框高度，保留模型给出的坐标。"""
    image = part["input_image_index"]
    height = part["bbox"][3] - part["bbox"][1]
    if height < MIN_ANSWER_HEIGHT_PX:
        return (f"在原图 {image} 的作答框高度为 {height} px，最低为 {MIN_ANSWER_HEIGHT_PX} px。"
                "请对照原图重新定位完整作答区，横线填空须包含横线上方约一个正文字高的书写空间。")
    return None


def check_score(entry, label):
    """校验可选的非负有限分数。"""
    score = entry.get("score")
    if score is None or (type(score) is int and score >= 0):
        return
    if type(score) is float and isfinite(score) and score >= 0:
        return
    raise ValueError(f"{label}的 score 必须是非负有限数字或 null")


def check_answer_details(answer, label, subject, *, strict=True, allow_missing_choice_options=False,
                         matched_reference=False):
    """校验作答及学科适用性。已核对来源的答案卷转录可保留超出印刷范围的代码。"""
    if strict and answer["type"] not in ANSWER_TYPES:
        raise ValueError(f"{label}的题型不在 references/question-types.md 中：{answer['type']}")
    for field in SOLUTION_NOTE_FIELDS:
        if not isinstance(answer.get(field, ""), str):
            raise ValueError(f"{label}的 {field} 应为字符串")

    knowledge = answer.get("knowledge_points", [])
    if not isinstance(knowledge, list) or len(knowledge) > 3 or not all(map(nonempty, knowledge)):
        raise ValueError(f"{label}的 knowledge_points 应为最多 3 个非空字符串的数组")
    if knowledge and subject not in KNOWLEDGE_POINT_SUBJECTS:
        raise ValueError(f"{label}的 knowledge_points 在学科「{subject}」应为空数组")

    options = answer.get("choice_options", [])
    if not isinstance(options, list) or (options and answer["type"] != "选择题"):
        raise ValueError(f"{label}的 choice_options 应为数组，只有选择题可以填写选项")
    codes = set()
    for option in options:
        if (not isinstance(option, dict) or set(option) != {"code", "content"}
                or not nonempty(option["code"]) or not isinstance(option["content"], str)):
            raise ValueError(f"{label}的选项应包含非空 code 和字符串 content")
        code = choice_code(option["code"])
        if code in codes:
            raise ValueError(f"{label}的选项编号 {code} 重复")
        codes.add(code)

    if strict and answer["type"] == "选择题":
        if not codes and not allow_missing_choice_options:
            raise ValueError(f"{label}缺少选择题 choice_options；补查印刷选项或引用 option_bank_id。若选项不在提供的原图，先按证据不足处理，不得编造选项。")
        if not codes and not matched_reference and nonempty(answer.get("standard_answer")):
            raise ValueError(f"{label}缺少印刷选项且无答案卷命中，不能推测答案代码。请补全选项或留空并登记依据。")
        if codes and not matched_reference and not valid_choice_answer(answer.get("standard_answer", ""), codes):
            raise ValueError(f"{label}的 standard_answer 不是已登记的选项代码：{answer.get('standard_answer')}")
    points = answer.get("score_points", [])
    if not isinstance(points, list) or (points and answer["type"] not in SCORE_POINT_TYPES):
        raise ValueError(f"{label}的 score_points 应为数组，当前题型不能填写得分点")
    if strict and points and subject not in KNOWLEDGE_POINT_SUBJECTS:
        raise ValueError(f"{label}的 score_points 在学科「{subject}」应为空数组")
    for index, point in enumerate(points):
        path = f"{label}.score_points[{index}]"
        if (not isinstance(point, dict) or point.keys() - {"name", "correct_rule", "score"}
                or not nonempty(point.get("name")) or not nonempty(point.get("correct_rule"))):
            raise ValueError(f"{path} 应包含非空 name 和 correct_rule，另可填写 score")
        check_score(point, path)


def score_points_with_defaults(points):
    """旧草稿省略步骤分时交付 null，保留明确的零分，不改写原始记录。"""
    return [{"score": None, **point} for point in points]


def boxes_overlap(first, second):
    """判断两个框是否有实际交叠面积，边界相接可以分开使用。"""
    return (max(first[0], second[0]) < min(first[2], second[2])
            and max(first[1], second[1]) < min(first[3], second[3]))


def sibling_overlap_issues(questions, slot_records=None):
    """找出同题不同作答位的交叠，按题目所属图汇报实际冲突位置。"""
    issues = {}
    for question in questions:
        shared={tuple(sorted((item["first"],item["second"])))
                for record in (slot_records or {}).get(question["id"],[])
                for item in record.get("shared_pairs",[])}
        by_page = {}
        for answer in question["answers"]:
            index = answer["index"]
            for part in answer["answer_parts"]:
                page, box = part["input_image_index"], part["bbox"]
                previous = by_page.setdefault(page, [])
                for other_index, other_box in previous:
                    if (other_index != index and tuple(sorted((other_index,index))) not in shared
                            and boxes_overlap(other_box, box)):
                        message = (f"题 {question['id']} 的第 {other_index} 和第 {index} 个作答位"
                                   f"在图 {page} 重叠")
                        issues.setdefault(question["input_image_index"], []).append(message)
                previous.append((index, box))
    return issues


def essay_errors(question):
    """作文题的主问题和作答项题型一致，体裁和题目只填在主问题上。"""
    is_essay = question.get("type") == "作文题"
    answers = question.get("answers")
    if isinstance(answers, list):
        for index, answer in enumerate(answers):
            if isinstance(answer, dict) and (answer.get("type") == "作文题") != is_essay:
                yield f"answers[{index}].type", "作文题的主问题和作答项的 type 都须为「作文题」"
    if not is_essay:
        for field in ESSAY_FIELDS:
            if field in question:
                yield field, "仅作文题可填写此字段"
        return
    if question.get("essay_genre") not in ESSAY_GENRES:
        yield "essay_genre", "作文体裁必填，只能选用" + "、".join(ESSAY_GENRES)
    title = question.get("essay_title")
    if not isinstance(title, str) or title.isspace():
        yield "essay_title", "作文题目须为字符串，未指定题目时填空字符串"


def question_group_errors(groups, question_ids):
    if not isinstance(groups, list):
        yield "question_groups", "须为数组"
        return
    seen = set()
    for index, group in enumerate(groups):
        path = f"question_groups[{index}]"
        if not isinstance(group, dict) or set(group) != {"name", "question_ids"}:
            yield path, "须为仅包含 name 和 question_ids 的对象"
            continue
        if not nonempty(group["name"]):
            yield f"{path}.name", "须为非空字符串"
        members = group["question_ids"]
        if not isinstance(members, list) or not members:
            yield f"{path}.question_ids", "须为非空数组"
            continue
        previous = 0
        for position, question_id in enumerate(members):
            field = f"{path}.question_ids[{position}]"
            if type(question_id) is not int or question_id not in question_ids:
                yield field, "须为全卷已有的主问题整数 ID"
                continue
            if question_id in seen:
                yield field, f"题目 ID {question_id} 在分组中重复出现"
            elif question_id < previous:
                yield field, "组内题目 ID 须按卷面阅读顺序递增"
            seen.add(question_id)
            previous = question_id


def validate(data, sizes, subject, materials=(), *, policy=DEFAULT_DELIVERY, business_checks=True,
             allow_shared_answers=False, allow_empty_answers=False, allow_cross_image_stems=False):
    """核对材料坐标、子问引用和题目结构，预览可用 None 读取任一档的已组装结果。"""
    if not isinstance(data, list) or len(data) != len(sizes):
        raise ValueError("页数组应覆盖全部输入图，包括没有题目的页")
    material_ids = set()
    for item in materials:
        if not isinstance(item, dict) or not nonempty(item.get("id")) or not isinstance(item.get("content"), str):
            raise ValueError("材料应包含非空 id 和字符串 content")
        material_id = item["id"]
        if material_id in material_ids:
            raise ValueError(f"材料 id 重复：{material_id}")
        material_ids.add(material_id)
        parts = item["parts"]
        if policy is not None and not policy.material_boxes:
            if parts != []:
                raise ValueError(f"已关闭材料框，材料 {material_id} 的 parts 应为空数组")
        elif parts != [] or policy is not None:
            check_parts(parts, sizes)
    questions = []
    used = {}
    for expected, page in enumerate(data, 1):
        if type(page["input_image_index"]) is not int or page["input_image_index"] != expected or not isinstance(page["questions"], list):
            raise ValueError("input_image_index 应与图序一致，questions 应为数组")
        for q in page["questions"]:
            if (type(q["id"]) is not int or q["id"] != len(questions) + 1
                    or type(q["input_image_index"]) is not int or q["input_image_index"] != expected
                    or not isinstance(q["question_code"], str) or not nonempty(q["question_stem"])
                    or not isinstance(q["answers"], list)):
                raise ValueError(f"题目结构无效：{q.get('id')}")
            check_score(q, f"题 {q['id']}")
            if business_checks:
                for field, reason in essay_errors(q):
                    raise ValueError(f"题 {q['id']} 的 {field} {reason}")
            if policy is not None and not policy.question_boxes and q["question_parts"] != []:
                raise ValueError(f"已关闭题干框，题 {q['id']} 的 question_parts 应为空数组")
            if q["question_parts"] != []:
                check_parts(q["question_parts"], sizes, None if allow_cross_image_stems else expected)
            if q.get("figure_parts", []) != []:
                check_parts(q["figure_parts"], sizes)
            if q.get("type") == "作文题" and any(
                    a.get(field) for a in q["answers"]
                    for field in ("standard_answer", "correct_rule", *SOLUTION_NOTE_FIELDS, "knowledge_points")):
                raise ValueError("作文不填写答案、评阅规则、解题提示和知识点")
            for index, answer in enumerate(q["answers"], 1):
                if (type(answer["index"]) is not int or answer["index"] != index
                        or any(not isinstance(answer[field], str)
                               for field in ("answer_code", "type", "standard_answer", "correct_rule"))):
                    raise ValueError(f"作答位结构无效：题 {q['id']} 的第 {index} 位")
                label = f"题 {q['id']} 第 {index} 个作答位"
                check_score(answer, label)
                check_answer_details(answer, label, subject, strict=business_checks)
                references = answer.get("material_ids", [])
                if not isinstance(references, list) or not all(map(nonempty, references)):
                    raise ValueError(f"{label}的 material_ids 应为材料 id 数组")
                if len(references) != len(set(references)):
                    raise ValueError(f"{label}的 material_ids 有重复引用")
                missing_materials = [material_id for material_id in references if material_id not in material_ids]
                if missing_materials:
                    raise ValueError(f"{label}引用了不存在的材料：{', '.join(missing_materials)}")
                parts = answer["answer_parts"]
                if parts != [] or not allow_empty_answers:
                    check_parts(parts, sizes)
                expected_page = parts[0]["input_image_index"] if parts else q["input_image_index"]
                if type(answer["input_image_index"]) is not int or answer["input_image_index"] != expected_page:
                    raise ValueError("作答位页码须等于首分块页码，无分块时使用所属题目页码")
                for part_index, part in enumerate(parts):
                    if business_checks and (reason := answer_height_error(part)):
                        raise ValueError(f"{label} answer_parts[{part_index}] {reason}")
                    key = (part["input_image_index"], tuple(part["bbox"]))
                    if key in used and (not allow_shared_answers or used[key] == label):
                        raise ValueError(f"重复使用作答实框：{used[key]} 与 {label} · {part}")
                    used[key] = label
            questions.append(q)
    return questions


def image_fingerprints(images):
    """按原图顺序生成像素指纹，供同一运行里的校验和导出复用。"""
    return [(name, image.size, sha256(image.tobytes()).hexdigest()) for name, image in images.items()]


def digest(data, images, subject="未知", materials=(), *, fingerprints=None):
    """将草稿与原图像素绑定；同一运行可传入已计算的原图指纹。"""
    if fingerprints is None:
        fingerprints = image_fingerprints(images)
    defaults = {"score": None, "choice_options": [], "score_points": [], "knowledge_points": [], "material_ids": [],
                **dict.fromkeys(SOLUTION_NOTE_FIELDS, "")}
    normalized = []
    for page in data:
        questions = []
        for question in page["questions"]:
            entry = {key: value for key, value in question.items() if key != "score" or value is not None}
            if entry.get("figure_parts") == []:
                entry.pop("figure_parts")
            answers = []
            for answer in question["answers"]:
                detail = dict(answer)
                for key, default in defaults.items():
                    if detail.get(key, default) == default:
                        detail.pop(key, None)
                answers.append(detail)
            entry["answers"] = answers
            questions.append(entry)
        normalized.append({**page, "questions": questions})
    if materials:
        bound = {"subject": subject, "input_images": normalized, "materials": materials}
    else:
        bound = normalized if subject == "未知" else {"subject": subject, "input_images": normalized}
    payload = json.dumps([fingerprints, bound], ensure_ascii=False, sort_keys=True).encode("utf-8")
    return sha256(payload).hexdigest()


def fill_output_defaults(questions):
    """补齐交付字段的默认值，保留模型给出的内容。"""
    for question in questions:
        question.setdefault("figure_parts", [])
        question.setdefault("score", None)
        for answer in question["answers"]:
            answer.setdefault("score", None)
            answer.setdefault("choice_options", [])
            answer["score_points"] = score_points_with_defaults(answer.get("score_points", []))
            answer.setdefault("knowledge_points", [])
            answer.setdefault("material_ids", [])
            for field in SOLUTION_NOTE_FIELDS:
                answer.setdefault(field, "")


def coverage_groups(groups, input_image_indices):
    """校验题区清单的图序、题号、作答位数和原图依据，按登记顺序返回。"""
    from tools import slot_units

    if not isinstance(groups, list) or not groups:
        raise ValueError("题区清单应为非空数组")
    registered_pages, empty_pages = set(), set()
    for group in groups:
        input_image_index = group["input_image_index"]
        codes = group["question_codes"]
        slots = group["slots"]
        if (type(input_image_index) is not int or input_image_index not in input_image_indices
                or not isinstance(codes, list) or not all(isinstance(c,str) for c in codes)
                or type(slots) is not int or slots < 0 or not nonempty(group["evidence"])):
            raise ValueError("题区清单需要有效的原图页码、印刷题号、作答位数与原图依据")
        if input_image_index in empty_pages or (not codes and (slots != 0 or input_image_index in registered_pages)):
            raise ValueError(f"图 {input_image_index} 的空题号数组仅用于给无题页登记一次覆盖依据")
        slot_units.validate_record(group, slots, f"图 {input_image_index} 题区覆盖", grouped=len(codes) != 1)
        registered_pages.add(input_image_index)
        if not codes:
            empty_pages.add(input_image_index)
        yield input_image_index, codes, slots


def coverage_issues(data, groups, *, whole_paper=False, matched_records=None):
    """逐页按同题号出现顺序匹配，允许不同分区重新编号；保留独立原图观察。"""
    by_page = {}
    for page in data:
        codes = {}
        for question in page["questions"]:
            codes.setdefault(canonical_code(question["question_code"]), []).append(question)
        by_page[page["input_image_index"]] = codes
    issues = {index: [] for index in by_page}
    used = Counter()
    registered_order = {}
    pages_with_groups = set()
    for group_index, (input_image_index, codes, slots) in enumerate(coverage_groups(groups, by_page)):
        group = groups[group_index]
        if not codes and by_page[input_image_index]:
            raise ValueError(f"图 {input_image_index} 的空题号数组仅用于给无题页登记一次覆盖依据")
        pages_with_groups.add(input_image_index)
        registered_order.setdefault(input_image_index, []).extend(canonical_code(code) for code in codes)
        for code in codes:
            normalized = canonical_code(code)
            key = (input_image_index, normalized)
            occurrence = used[key]
            used[key] += 1
            matches = by_page[input_image_index].get(normalized, [])
            if occurrence >= len(matches):
                issues[input_image_index].append(f"题区覆盖 · 题号 {code} 第 {occurrence + 1} 次出现未录入或重复登记")
            else:
                question = matches[occurrence]
                if matched_records is not None:
                    matched_records.setdefault(question["id"], []).append(group)
                if len(question["answers"]) != slots:
                    actual = len(question["answers"])
                    issues[input_image_index].append(f"题区覆盖 · 题号 {code} 第 {occurrence + 1} 次出现应有 {slots} 个独立作答位，已录入 {actual} 个；不要把独立作答合成分块")
    if whole_paper:
        for input_image_index, codes in by_page.items():
            if input_image_index not in pages_with_groups:
                issues[input_image_index].append("整卷覆盖 · 原图未登记")
            else:
                absent = [f"{code}（缺 {len(rows) - used[input_image_index, code]} 次）" for code, rows in codes.items()
                          if used[input_image_index, code] < len(rows)]
                if absent:
                    issues[input_image_index].append(f"整卷覆盖 · 草稿题号 {', '.join(absent)} 未登记")
                else:
                    actual = [canonical_code(q["question_code"]) for page in data if page["input_image_index"] == input_image_index for q in page["questions"]]
                    if actual != registered_order[input_image_index]:
                        issues[input_image_index].append("整卷覆盖 · 题目顺序与独立清单不同")
    return issues


def observed_questions(data, observations, sizes, *, whole_paper=False, question_boxes=True):
    """按阅读顺序匹配原图观察，正式交付时同时报告无观察记录的原图。"""
    from tools import slot_units

    if not isinstance(observations, list) or not observations:
        raise ValueError("原图观察清单应为非空数组")
    pages = {page["input_image_index"]: page["questions"] for page in data}
    issues = {index: [] for index in pages}
    seen = set()
    pairs = []
    for page in observations:
        index = page["input_image_index"]
        items = page["questions"]
        if type(index) is not int or index not in sizes or index not in pages or index in seen:
            raise ValueError(f"原图观察清单的图序无效或重复：{index}")
        seen.add(index)
        if not isinstance(items, list):
            raise ValueError(f"图 {index} 的原图观察 questions 应为数组")
        for item in items:
            code = item["question_code"]
            endpoint = item["stem_end"] if question_boxes else None
            if not isinstance(code,str) or not nonempty(item["evidence"]):
                raise ValueError(f"图 {index} 的原图观察需要题号和可回查依据")
            if endpoint is not None:
                check_parts([endpoint], sizes)
            if question_boxes and "question_parts" in item:
                check_parts(item["question_parts"], sizes, index)
            slots = item["slots"]
            slot_units.validate_record(item, len(slots) if isinstance(slots, list) else None, f"图 {index} 题 {code} 原图观察")
            if slots is not None:
                if not isinstance(slots, list):
                    raise ValueError(f"图 {index} 题 {code} 的 slots 应为数组或 null")
                for parts in slots:
                    check_parts(parts, sizes)
        expected = [canonical_code(item["question_code"]) for item in items]
        actual = [canonical_code(question["question_code"]) for question in pages[index]]
        if expected != actual:
            for code in (Counter(expected) - Counter(actual)).elements():
                issues[index].append(f"原图观察 · 漏录题号 {code}")
            for code in (Counter(actual) - Counter(expected)).elements():
                issues[index].append(f"原图观察 · 多录题号 {code}")
            if not issues[index]:
                issues[index].append("原图观察 · 草稿题号顺序与卷面不同")
            continue
        pairs.extend((index, question, item) for question, item in zip(pages[index], items))
    if whole_paper:
        for index in sorted(pages.keys() - seen):
            issues[index].append("整卷覆盖 · 原图未登记")
    return pairs, issues


def resolve_observations(observations, regions, lines_by_page, sizes, *, question_boxes=True):
    """只转换观察记录中模型选定的证据引用，保留实框和无证据状态。"""
    if not isinstance(observations, list):
        return observations

    def resolve(part, *, answer_slot=False):
        """将一个观察分块统一为原图框。"""
        if not isinstance(part, dict):
            return part
        if "line_id" in part:
            index, line_id = part["input_image_index"], part["line_id"]
            if (set(part) != {"input_image_index", "line_id"} or type(index) is not int
                    or line_id not in lines_by_page.get(index, {})):
                raise ValueError(f"观察清单引用了无效或缺失的 OCR 行：第 {index} 图 {line_id}")
            return {"input_image_index": index, "bbox": lines_by_page[index][line_id]["bbox"]}
        if "region_id" in part:
            return resolve_part(part, regions, sizes, answer_slot=answer_slot)
        return part

    def resolve_item(item):
        """保持题干与各作答子问分组，分别解析它们的分块。"""
        resolved = dict(item)
        if question_boxes:
            resolved["stem_end"] = resolve(item["stem_end"])
        else:
            resolved.pop("stem_end", None)
            resolved.pop("question_parts", None)
        if question_boxes and "question_parts" in item:
            resolved["question_parts"] = [resolve(part) for part in item["question_parts"]]
        if isinstance(item["slots"], list):
            resolved["slots"] = [[resolve(part, answer_slot=True) for part in slot] for slot in item["slots"]]
        return resolved

    return [{**page, "questions": [resolve_item(item) for item in page["questions"]]}
            if isinstance(page.get("questions"), list) else page for page in observations]


def check_observed_parts(pairs, issues, *, question_boxes=True):
    """核对草稿题干末行及各逻辑作答位，报告待确认或与卷面不一致的题。"""
    for index, question, item in pairs:
        label = f"题 {item['question_code']}（Q{question['id']}）"
        if question_boxes:
            endpoint = item["stem_end"]
            if endpoint is None:
                issues[index].append(f"{label} · 题干末行尚未确认")
            else:
                left, top, right, bottom = endpoint["bbox"]
                if not any(part["input_image_index"] == endpoint["input_image_index"]
                           and part["bbox"][0] <= left and part["bbox"][1] <= top
                           and part["bbox"][2] >= right and part["bbox"][3] >= bottom
                           for part in question["question_parts"]):
                    issues[index].append(f"{label} · 题干框未覆盖末行锚点 {endpoint['bbox']}")
        slots = item["slots"]
        actual = question["answers"]
        if slots is None:
            issues[index].append(f"{label} · 作答位尚未确认")
        elif len(slots) != len(actual):
            issues[index].append(f"{label} · 原图有 {len(slots)} 个作答位，草稿有 {len(actual)} 个")
        else:
            for position, (parts, answer) in enumerate(zip(slots, actual), 1):
                if parts != answer["answer_parts"]:
                    issues[index].append(f"{label} · 第 {position} 个作答位与原图登记的分块不一致")


def off_page_parts(data):
    """按实际落框页列出跨页分块，标记题目、作答位和分块编号。"""
    parts = []
    for page in data:
        for question in page["questions"]:
            for answer in question["answers"]:
                for index, part in enumerate(answer["answer_parts"], 1):
                    if part["input_image_index"] != page["input_image_index"]:
                        parts.append({**part, "id": f"Q{question['id']}.{answer['index']}.{index}",
                                      "question_input_image_index": page["input_image_index"],
                                      "question_code": question["question_code"]})
    return parts


def verify_off_page(reviewed_page, expected):
    """跨页框必须在实际落框图下有逐框记录，并与该版本坐标一致。"""
    actual = reviewed_page.get("off_page_parts", [])
    number = reviewed_page["input_image_index"]
    if not isinstance(actual, list) or len(actual) != len(expected):
        raise ValueError(f"图 {number} 的跨页作答框需要逐框复核：{', '.join(expected)}")
    seen = set()
    for item in actual:
        ident = item.get("id")
        if (not isinstance(ident, str) or ident in seen or ident not in expected
                or item.get("bbox") != expected[ident]["bbox"] or item.get("status") != "ok"
                or not nonempty(item.get("anchor"))):
            raise ValueError(f"图 {number} 的跨页作答框 {ident} 尚未确认页码、实框和原图锚点")
        seen.add(ident)


def verify_low_regions(reviewed, questions):
    """用题区核对各题的印刷题号和作答位数，拒绝漏项或重复。"""
    page = reviewed["input_image_index"]
    regions = reviewed.get("regions")
    if not isinstance(regions, list) or bool(regions) != bool(questions):
        raise ValueError(f"图 {page} 缺少低档题区复核")
    expected = {q["id"]: (canonical_code(q["question_code"]), len(q["answers"])) for q in questions}
    seen = set()
    for region in regions:
        label = region.get("region")
        items = region.get("items")
        if (not nonempty(label) or region.get("status") != "ok" or not nonempty(region.get("evidence"))
                or not isinstance(items, list) or not items):
            raise ValueError(f"图 {page} 题区 {label} 的作答归属或内容未确认")
        for ident, code, slots in items:
            if (type(ident) is not int or ident in seen or not isinstance(code,str) or type(slots) is not int
                    or expected.get(ident) != (canonical_code(code), slots)):
                raise ValueError(f"图 {page} 题 {ident} 的题号或作答位数不符，或题区重复")
            seen.add(ident)
    missing = expected.keys() - seen
    if missing:
        raise ValueError(f"图 {page} 的低档题区复核缺题：{sorted(missing)}")


def verify_low_materials(audit, materials):
    """确认每份材料的正文、引用及本轮启用的材料区定位。"""
    entries = audit.get("materials")
    if not isinstance(entries, list):
        raise ValueError("低档复核需要 materials 记录")
    ids = {m["id"] for m in materials}
    for item in entries:
        ident = item.get("id")
        if ident not in ids or item.get("status") != "ok" or not nonempty(item.get("evidence")):
            raise ValueError(f"材料 {ident} 未通过复核，或材料重复登记")
        ids.remove(ident)
    if ids:
        raise ValueError(f"材料缺少复核：{', '.join(sorted(ids))}")


def check_no_area_review(checks, slot_map):
    """核对确认无专属作答区的作答位均有独立原图复核。"""
    expected = {uid for uid, slot in slot_map.items() if slot.get("location_status") == "no_printed_area"}
    if not isinstance(checks, list) or any(not isinstance(row, dict) or set(row) != {"slot_id", "evidence"}
                                          or not nonempty(row["slot_id"]) or not nonempty(row["evidence"])
                                          for row in checks):
        raise ValueError("no_area_checks 需逐项提交 slot_id 和原图复核 evidence")
    if len(checks) != len(expected) or {row["slot_id"] for row in checks} != expected:
        raise ValueError("请独立核对没有专属作答区的作答子问，并用 no_area_checks 登记："+", ".join(sorted(expected)))


def verify_review(audit, data, fingerprint, materials=(), *, policy=DEFAULT_DELIVERY):
    """校验当前版本的全卷、跨页和所选档位的复核。"""
    if not isinstance(audit, dict) or audit.get("digest") != fingerprint:
        raise ValueError("复核指纹与当前原图或结果不同，请复核当前版本")
    if audit.get("delivery_policy", DEFAULT_DELIVERY.record()) != policy.record():
        raise ValueError("复核所用的交付档位或定位开关与本轮不同")
    pages = audit.get("input_images")
    if not isinstance(pages, list) or len(pages) != len(data):
        raise ValueError("复核要覆盖所有原图")
    cross_page = off_page_parts(data)
    for page, reviewed in zip(data, pages):
        number = page["input_image_index"]
        if (type(reviewed.get("input_image_index")) is not int or reviewed["input_image_index"] != number
                or reviewed.get("missing") != [] or not nonempty(reviewed.get("coverage_evidence"))):
            raise ValueError(f"图 {number} 的题目覆盖未确认")
        verify_off_page(reviewed, {part["id"]: part for part in cross_page if part["input_image_index"] == number})
        if policy.question_boxes and any(not q["question_parts"] for q in page["questions"]):
            raise ValueError(f"图 {number} 有题目缺少题干框")
        if policy.delivery_mode == "low":
            verify_low_regions(reviewed, page["questions"])
            continue
        items = reviewed.get("items")
        if not isinstance(items, list):
            raise ValueError(f"图 {number} 的逐题复核缺项")
        ids = [item.get("id") for item in items]
        if any(type(id_) is not int for id_ in ids) or sorted(ids) != [q["id"] for q in page["questions"]]:
            raise ValueError(f"图 {number} 的逐题复核缺项或重复")
        by_id = {item["id"]: item for item in items}
        for q in page["questions"]:
            item = by_id[q["id"]]
            observed = item.get("observed_slots")
            if (not isinstance(item.get("printed_code"),str)
                    or canonical_code(item["printed_code"]) != canonical_code(q["question_code"])
                    or item.get("stem") != "ok" or item.get("answers") != "ok"
                    or type(observed) is not int or observed != len(q["answers"])
                    or not nonempty(item.get("evidence"))):
                raise ValueError(f"图 {number} 的题目 {q['id']} 仍未通过定位复核")


    if policy.delivery_mode == "low":
        verify_low_materials(audit, materials)


def image_report(result, images):
    """从结果和原图生成 HTML 所需的视图，不引入复核中间记录。"""
    names = list(images)
    by_page = {page["input_image_index"]: page for page in result["input_images"]}
    frames = {page: [] for page in by_page}
    layers = {page: {"questions": [], "incoming": [], "incoming_stems": [], "incoming_figures": [], "material_boxes": []}
              for page in by_page}
    materials = result["materials"]
    for material in materials:
        for part in material["parts"]:
            page, box = part["input_image_index"], part["bbox"]
            frames[page].append((box, "#a16207", material["id"]))
            layers[page]["material_boxes"].append(image_geometry.norm(box, images[names[page - 1]].size))
    for page, row in by_page.items():
        for q in row["questions"]:
            stems = [part["bbox"] for part in q["question_parts"] if part["input_image_index"]==page]
            frame_box = stems[0] if stems else None
            local, groups, links = [], [], []
            local_figures = []
            answer_details = []
            option_row = (len(q["answers"]) == 1 and any(part["input_image_index"] == page and part["bbox"] == frame_box
                                                       for part in q["answers"][0]["answer_parts"]))
            for part in q["question_parts"]:
                src,box=part["input_image_index"],part["bbox"]
                frames[src].append((box, "#2563eb", f"Q{q['id']}"))
                if src!=page:
                    layers[src]["incoming_stems"].append(image_geometry.norm(box,images[names[src-1]].size))
            for part in q.get("figure_parts", []):
                src, box = part["input_image_index"], part["bbox"]
                frames[src].append((box, "#8052ba", f"Q{q['id']} fig"))
                norm = image_geometry.norm(box, images[names[src - 1]].size)
                if src == page:
                    local_figures.append(norm)
                else:
                    layers[src]["incoming_figures"].append(norm)
            for answer in q["answers"]:
                local_group = []
                linked_parts = []
                for part_index, part in enumerate(answer["answer_parts"], 1):
                    src, box = part["input_image_index"], part["bbox"]
                    norm = image_geometry.norm(box, images[names[src - 1]].size)
                    color = "#dc2626" if option_row else "#047857"
                    frames[src].append((box, color, f"Q{q['id']}.{answer['index']}.{part_index}"))
                    if src == page:
                        local_group.append(norm)
                    else:
                        layers[src]["incoming"].append({"boxes": [norm]})
                        linked_parts.append({"boxes": [norm], "same_slot": True, "input_image_index": src})
                if local_group:
                    groups.append(local_group)
                    local.extend(local_group)
                links.extend(linked_parts)
                answer_details.append({**answer, "boxes": local_group, "linked_parts": linked_parts})
            size = images[names[page - 1]].size
            layers[page]["questions"].append({
                "no": q["question_code"], "section": "", "text": q["question_stem"],
                "box": image_geometry.norm(frame_box, size) if frame_box else None,
                "stem_parts": [image_geometry.norm(box, size) for box in stems], "kind": "option_row" if option_row else "",
                "figure_parts": local_figures,
                "answers": local, "answer_groups": groups, "linked_answers": links, "slot_count": len(q["answers"]),
                "content_type": q.get("type"), "answer_types": [a["type"] for a in q["answers"]],
                **{field: q[field] for field in ESSAY_FIELDS if field in q},
                "score": q.get("score"), "answer_details": answer_details,
            })
    rows = [{"name": name, "layers": {"final": layers[page]}, "input_image_index": page} for page, name in enumerate(images, 1)]
    report = {"subject": result["subject"], "input_images": rows, "materials": materials}
    return report, frames


def report_images(images, frames):
    """逐图准备原图和标注图数据，同一时刻只持有一张标注图副本。"""
    for page, image in enumerate(images.values(), 1):
        with image.copy() as marked:
            annotate(marked, frames[page])
            yield jpeg_url(image), jpeg_url(marked)


def render_result(result, images, title, *, policy=None):
    """用结果和原图直接渲染可离线打开的报告。"""
    report, frames = image_report(result, images)
    if policy is not None:
        report["delivery_policy"] = policy.record()
    return render_embedded(report, report_images(images, frames), title)


def annotate(image, boxes, offset=(0, 0)):
    """用同一套现场编号绘制像素框，可叠加到任意等坐标裁片。"""
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=max(16, image.width // 76))
    for (x, y, r, b), color, label in boxes:
        x, y, r, b = x - offset[0], y - offset[1], r - offset[0], b - offset[1]
        if r <= 0 or b <= 0 or x >= image.width or y >= image.height:
            continue
        draw.rectangle((x, y, r, b), outline=color, width=3)
        draw.text((max(0, x), max(0, y - font.size)), label, fill=color, font=font,
                  stroke_width=2, stroke_fill="white")


def coordinate_grid(image, region, step):
    """在原尺寸观察图上标注原图像素刻度，保持底图尺寸和回映射关系。"""
    left, top, right, bottom = region
    xs = range(((left + step - 1) // step) * step, right, step)
    ys = range(((top + step - 1) // step) * step, bottom, step)
    draw = ImageDraw.Draw(image, "RGBA")
    font = ImageFont.load_default(size=14)
    for x in xs:
        dx = x - left
        color = (152, 48, 33, 90)
        draw.line((dx, 0, dx, image.height - 1), fill=color)
        label = str(x)
        label_x = max(0, min(dx + 2, image.width - round(draw.textlength(label, font=font)) - 2))
        draw.text((label_x, 2), label, font=font, fill=(133, 38, 26, 255),
                  stroke_width=1, stroke_fill="white")
    for y in ys:
        dy = y - top
        color = (21, 86, 134, 90)
        draw.line((0, dy, image.width - 1, dy), fill=color)
        if 18 <= dy < image.height - 14 or len(ys) == 1:
            draw.text((2, max(0, min(dy, image.height - 15))), str(y), font=font, fill=(20, 68, 105, 255),
                      stroke_width=1, stroke_fill="white")


def detect(image, region, crop, kinds, *, font_height=None):
    """返回与当前裁片一一对应的 CV 几何候选。"""
    candidates = []
    extra_frames = []
    if "line" in kinds or "frame" in kinds:
        candidates.extend(mark for mark in image_geometry.proposals(image, crop, [], region, fine=True,
                                                                    include_frames="frame" in kinds,
                                                                    extra_frames=extra_frames)
                          if mark["kind"] in kinds)
    if "brackets" in kinds or "printed_brackets" in kinds:
        gray = np.asarray(crop.convert("L"))
        if "brackets" in kinds:
            candidates.extend({"box": box, "kind": "brackets"} for box in parenthesis_pairs(gray, 0, crop.height))
        if "printed_brackets" in kinds:
            pairs = list(printed_parenthesis_pairs(gray, image.size, font_height=font_height))
            # A zero-result crop can have a very different scale than the full page.
            # Only try one bounded local-scale fallback; do not accept it as a semantic answer slot.
            if not pairs and font_height is None:
                heights = [b[3] - b[1] for b in printed_rows(gray) if 8 <= b[3] - b[1] <= 100]
                if len(heights) >= 2:
                    local_height = round(float(np.median(heights)))
                    if local_height != max(12, round(min(image.size) * .021)):
                        pairs = [{**row, "scale_source": "auto_local_row_height", "font_height": local_height}
                                 for row in printed_parenthesis_pairs(gray, image.size, font_height=local_height)]
            candidates.extend(pairs)
    if "cell" in kinds:
        candidates.extend(grid_cells(crop))
    if "tilted_line" in kinds:
        candidates.extend(image_geometry.tilted_candidates(crop, font_height=font_height))
    if "curved_ink" in kinds:
        candidates.extend({"box": box, "kind": "curved_ink"}
                          for box in image_geometry.line_candidates(crop, image_geometry.horizontal_lines))
    if "short_line" in kinds:
        candidates.extend({"box": box, "kind": "short_line"}
                          for box in image_geometry.line_candidates(crop, image_geometry.horizontal_lines, short=True, font_height=font_height))
    if any(kind in kinds for kind in ("ink_row", "horizontal_ink", "vertical_ink", "row_line", "ruled_line")):
        gray = np.asarray(crop.convert("L"))
        if "ink_row" in kinds:
            candidates.extend({"box": box, "kind": "ink_row"} for box in printed_rows(gray))
        if any(kind in kinds for kind in ("horizontal_ink", "row_line", "ruled_line")):
            segments = image_geometry.horizontal_lines(gray, crop.width, fine=True)
            if "horizontal_ink" in kinds:
                candidates.extend({"box": box, "kind": "horizontal_ink"} for box in segments)
            if "row_line" in kinds:
                candidates.extend(group_line_rows(segments, crop.width))
            if "ruled_line" in kinds:
                long_fragments = [part for part in segments if part[2] - part[0] >= crop.width * .04]
                candidates.extend({**span, "kind": "ruled_line"} for span in
                                  group_line_rows(long_fragments, crop.width, join_gap=round(crop.width * .06))
                                  if span["box"][2] - span["box"][0] >= crop.width * .35)
        if "vertical_ink" in kinds:
            candidates.extend({"box": [top, left, bottom, right], "kind": "vertical_ink"}
                              for left, top, right, bottom in image_geometry.horizontal_lines(gray.T, crop.height, fine=True))
    # 混合测量也保留原有候选的顺序与编号，补检框最后编号。
    candidates.extend({"box": box, "kind": "frame"} for box in extra_frames)
    out = []
    for row in candidates:
        x, y, r, b = row["box"]
        if frame([x, y, r, b], crop.size):
            metadata = {k: value for k, value in row.items() if k != "box"}
            box = [x + region[0], y + region[1], r + region[0], b + region[1]]
            kind = row["kind"]
            for mark in ("left_mark", "right_mark"):
                if mark in metadata:
                    a, c, d, e = metadata[mark]
                    metadata[mark] = [a + region[0], c + region[1], d + region[0], e + region[1]]
            if kind == "tilted_line":
                for mark in ("start", "end"):
                    metadata[mark] = [metadata[mark][0]+region[0],metadata[mark][1]+region[1]]
                metadata["writing_polygon"] = [[a+region[0],b+region[1]] for a,b in metadata["writing_polygon"]]
                a,b,c,d = metadata["suggested_answer_bbox"]
                metadata["suggested_answer_bbox"] = [a+region[0],b+region[1],c+region[0],d+region[1]]
                # intercept is local and only used to deduplicate Hough candidates.
                metadata.pop("intercept",None)
            metadata["boundary_status"] = ("touches_crop" if x == 0 or y == 0 or r == crop.width or b == crop.height
                                           else "pair_conflict" if row.get("pair_conflict") else "candidate_unverified")
            out.append({"id": f"C{len(out) + 1}", **metadata, "bbox": box,
                        "bbox_role": "ink" if kind in INK_ONLY_KINDS else "region_candidate",
                        **({"suggested_answer_bbox": box} if kind in ("line", "brackets", "printed_brackets", "cell", "frame") else {})})
    return out


def group_line_rows(segments, region_width, *, join_gap=None):
    """按行高聚合墨迹并衔接近邻，可为长书写线指定较大的断墨间隔。"""
    row_tolerance = max(4, min(12, round(region_width * .016)))
    if join_gap is None:
        join_gap = max(3, min(12, round(region_width * .016)))
    rows = []
    for box in sorted(segments, key=lambda value: value[1] + value[3]):
        center = (box[1] + box[3]) / 2
        if not rows or center - rows[-1][0] > row_tolerance:
            rows.append((center, []))
        rows[-1][1].append(box)
    for row, (_, fragments) in enumerate(rows, 1):
        spans = []
        for x, y, right, bottom in sorted(fragments):
            if spans and x - spans[-1][0][2] <= join_gap:
                prior, count = spans[-1]
                spans[-1] = ([prior[0], min(prior[1], y), max(prior[2], right), max(prior[3], bottom)], count + 1)
            else:
                spans.append(([x, y, right, bottom], 1))
        for index, (box, count) in enumerate(spans, 1):
            yield {"box": box, "kind": "row_line", "row": row, "span": index, "fragment_count": count}


def rank_short_lines(candidates, anchors, crop, region):
    """按锚点附近的几何距离和上方留白排序，候选仍由模型确认。"""
    grayscale = np.asarray(crop.convert("L"))
    left, top, right, bottom = region
    ranked = []
    for anchor in anchors:
        x1, y1, x2, y2 = anchor["bbox"]
        if min(x2, right) <= max(x1, left) or min(y2, bottom) <= max(y1, top):
            continue
        height = y2 - y1
        matches = []
        for candidate in candidates:
            if candidate["kind"] != "short_line":
                continue
            x, y, r, b = candidate["bbox"]
            y_offset = (y + b) / 2 - y2
            x_gap = max(x - x2, x1 - r, 0)
            if x_gap > 2 * height or not -0.65 * height <= y_offset <= 0.6 * height:
                continue
            # 同行字形也可能形成短横段，上方留白能帮助把横线候选排到前面。
            zone = grayscale[max(0, y - top - max(4, height // 2)):max(0, y - top - 2), x - left:r - left]
            density = float((zone < 160).mean()) if zone.size else 0.5
            score = abs(y_offset) / height + x_gap / height + 2 * density
            matches.append((score, x, candidate["id"]))
        ordered = [candidate_id for _, _, candidate_id in sorted(matches)]
        ranked.append({**anchor, "candidate_count": len(ordered), "preferred_ids": ordered[:3]})
    return ranked


def priority_candidates(result):
    """返回锚点优先候选与非短线候选，完整候选仍存入证据清单。"""
    selected = {key for anchor in result.get("anchors", []) for key in anchor["preferred_ids"]}
    if not selected:
        return result["candidates"]
    return [row for row in result["candidates"] if row["kind"] != "short_line" or row["id"] in selected]


def grid_cells(crop):
    """仅把四边有实际印刷线的区域列为单元格候选。"""
    xs, ys = grid_axes(crop)
    ink = np.asarray(crop.convert("L")) < 155
    for row, (top, bottom) in enumerate(zip(ys, ys[1:]), 1):
        for column, (left, right) in enumerate(zip(xs, xs[1:]), 1):
            if right - left < 12 or bottom - top < 12:
                continue
            vertical = [ink[top:bottom, max(0, x - 2):x + 3].any(axis=1).mean() for x in (left, right)]
            horizontal = [ink[max(0, y - 2):y + 3, left:right].any(axis=0).mean() for y in (top, bottom)]
            if min(vertical + horizontal) >= .62:
                yield {"kind": "cell", "row": row, "column": column,
                       "box": [left + 2, top + 2, right - 1, bottom - 1]}


def compare_context(draft, images, *, v5=False):
    """一次核对草稿并记录各原图上的题干、图形和作答框，供多个裁片复用。"""
    result = read_result(draft)
    data = result["input_images"]
    materials = result["materials"]
    sizes = {index: im.size for index, im in enumerate(images.values(), 1)}
    questions = validate(data, sizes, result["subject"], materials, policy=None, business_checks=False,
                         allow_shared_answers=v5, allow_empty_answers=v5, allow_cross_image_stems=v5)
    return digest(data, images, result["subject"], materials), compare_boxes(questions, materials, sizes)


def compare_boxes(questions, materials, sizes):
    """将已校验的原图位置转换成叠图图层，不读取草稿或发起取证。"""
    boxes = {index: [] for index in sizes}
    for material in materials:
        for part in material["parts"]:
            boxes[part["input_image_index"]].append((part["bbox"], "#a16207", material["id"]))
    for q in questions:
        for part in q["question_parts"]:
            boxes[part["input_image_index"]].append((part["bbox"], "#2563eb", f"Q{q['id']}"))
        for part in q.get("figure_parts", []):
            boxes[part["input_image_index"]].append((part["bbox"], "#8052ba", f"Q{q['id']} fig"))
        for answer in q["answers"]:
            for index, part in enumerate(answer["answer_parts"], 1):
                boxes[part["input_image_index"]].append((part["bbox"], "#047857", f"Q{q['id']}.{answer['index']}.{index}"))
    return boxes


def prepare_view(images, mode, page, region, kinds, comparison=None, anchors=(), *, font_height=None):
    """生成原分辨率裁片和叠图，按需高亮锚点对应的短线候选。"""
    if type(page) is not int or not 1 <= page <= len(images):
        raise ValueError("图序超出原图列表")
    name, image = list(images.items())[page - 1]
    if region is None:
        region = [0, 0, *image.size]
    if not frame(region, image.size):
        raise ValueError("裁图区必须是有效的原图像素框")
    crop = image.crop(region)
    result = {"input_image_index": page, "name": name, "region": region}
    if mode == "view":
        return result, crop, None
    if mode == "detect":
        if font_height is not None and (type(font_height) is not int or not 4 <= font_height <= 500):
            raise ValueError("font_height 为局部印刷字高（原图像素），须为4至500的整数")
        candidates = detect(image, region, crop, kinds, font_height=font_height)
        if font_height is not None:
            result["font_height"] = font_height
        result["candidates"] = [{**row, "input_image_index": page} for row in candidates]
        sources = {kind: MEASUREMENT_SOURCES[kind] for kind in kinds if kind in MEASUREMENT_SOURCES}
        if sources:
            result["candidate_sources"] = sources
        if anchors:
            result["anchors"] = rank_short_lines(candidates, anchors, crop, region)
        boxes = [(row["bbox"], "#b45309", row["id"]) for row in priority_candidates(result)]
        for kind in ("curved_ink", "short_line", "ruled_line"):
            if kind in kinds:
                count = sum(row["kind"] == kind for row in candidates)
                result[kind] = {"status": "candidates_found" if count else "no_candidates", "count": count}
    else:
        fingerprint, by_page = comparison
        result["digest"] = fingerprint
        boxes = by_page[page]
    marked = crop.copy()
    annotate(marked, boxes, region[:2])
    return result, crop, marked


def save_views(result, crop, marked, original_path, marked_path):
    """按需写入原图和叠图，冲突或写入失败时仅撤销本次新建的文件。"""
    entries = []
    if original_path is not None:
        entries.append(("original_view", original_path, crop))
    if marked is not None:
        entries.append(("marked_view", marked_path, marked))
    created = []
    try:
        for key, path, output in entries:
            with path.open("xb") as file:
                created.append(path)
                output.save(file, "PNG")
            result[key] = str(path.resolve())
    except (OSError, ValueError):
        for path in created:
            path.unlink()
        raise


def photos(args):
    """生成原图清单、单图裁片或一批模型选中的证据视图。"""
    images = input_images.load_input_images(args.source, args.workspace)
    if args.command in ("input-images", "prepare"):
        pages = [{"input_image_index": index, "name": name, "size": image.size}
                 for index, (name, image) in enumerate(images.items(), 1)]
        if args.command == "input-images":
            return pages
        selected = args.input_image_indices or list(range(1, len(images) + 1))
        if len(set(selected)) != len(selected) or any(not 1 <= index <= len(images) for index in selected):
            raise ValueError("prepare 页索引须有效且不重复")
        result = {"input_images": [pages[index - 1] for index in selected],
                  "inputs": str((args.workspace / "inputs.json").resolve())}
        address = environ.get("PAPER_ANALYSIS_YOLO_URL")
        yolo_input = args.source / "yolo"
        def ocr():
            if (args.source / "mineru").is_dir() or args.endpoint or environ.get("PAPER_ANALYSIS_MINERU_URL"):
                return read_mineru(args, images)
            return {"status": "not_configured", "fallback": "visual"}
        def detector():
            try:
                return yolo_evidence.collect(address,args.workspace,images,
                    int(environ.get("PAPER_ANALYSIS_YOLO_WORKERS","4")),int(environ.get("PAPER_ANALYSIS_YOLO_TIMEOUT","12")),
                    input_image_indices=selected, source=yolo_input,
                    card_mode=any(p.suffix.lower() in {".jpg", ".jpeg", ".png"} for p in (args.source / "paper").glob("*")))
            except Exception as exc:
                return {"status":"unavailable","fallback":"visual","error":str(exc)[:500]}
        if address or yolo_input.is_dir():
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as pool:
                future=pool.submit(detector)
                result["ocr"]=ocr()
                result["yolo"]=future.result()
        else:
            result["ocr"]=ocr()
        return result

    if args.command == "mineru":
        return read_mineru(args, images)
    if args.command == "evidence":
        rows = all_regions(args.workspace)
        if args.ids:
            if any(i not in rows for i in args.ids):
                raise ValueError("未知全局证据 ID")
            selected=[]
            for ident in args.ids:
                row=rows[ident]
                if row.get("mode") == "yolo" and (args.render or args.view_region):
                    # On-demand view at original pixel scale; candidate IDs and coordinates stay global.
                    image=list(images.values())[row["input_image_index"]-1]
                    area=args.view_region or row["region"]
                    if not frame(area,image.size) or area[0]<row["region"][0] or area[1]<row["region"][1] or area[2]>row["region"][2] or area[3]>row["region"][3]:
                        raise ValueError("YOLO view region outside evidence; use full-page E ID")
                    candidates=[c for c in row["candidates"] if c["bbox"][0]>=area[0] and c["bbox"][1]>=area[1] and c["bbox"][2]<=area[2] and c["bbox"][3]<=area[3]]
                    view={**row,"region":area,"candidates":candidates,"parent_evidence_id":ident}
                    # Stable artifact paths; separate E ID for the derived crop.
                    key=sha256(evidence_registry.canonical([ident,area])).hexdigest()[:24]
                    folder=args.workspace/"yolo"/"views"; folder.mkdir(parents=True,exist_ok=True)
                    original=folder/(key+"-original.png"); marked=folder/(key+"-marked.png")
                    view.pop("original_view",None); view.pop("marked_view",None)
                    if args.render:
                        crop=image.crop(area); overlay=crop.copy()
                        annotate(overlay,[(c["bbox"],"#b45309" if c["category"]==0 else "#047857",c["id"]) for c in candidates],area[:2])
                        for path,im in ((original,crop),(marked,overlay)):
                            if not path.is_file():
                                from tempfile import NamedTemporaryFile
                                with NamedTemporaryFile(dir=folder,delete=False) as f:
                                    tmp=Path(f.name); im.save(f,"PNG")
                                try: tmp.replace(path)
                                finally: tmp.unlink(missing_ok=True)
                        view.update(original_view=str(original.resolve()),marked_view=str(marked.resolve()))
                    child=evidence_registry.register(args.workspace,view)
                    selected.append({"evidence_id":child,**view})
                elif args.view_region:
                    raise ValueError("view_region is only supported for YOLO page evidence")
                else: selected.append({"evidence_id":ident,**row})
            return {"regions": selected}
        return {"regions": [{"evidence_id": i, "input_image_index": row["input_image_index"], "region": row["region"],
                             "candidate_count": len(row.get("candidates", [])), "mode": row.get("mode")}
                            for i, row in rows.items()]}
    if args.command in ("batch", "measure", "inspect"):
        if args.command == "measure":
            if args.grid_step and args.grid_step < 20:
                raise ValueError("网格间距至少为 20 像素，0 表示不叠加网格")
            plan = [{"mode": "detect", "input_image_index": page, "region": region, "kinds": args.kinds, "font_height": args.font_height}
                    for page, *region in args.area]
            anchors = {}
            if args.anchors:
                if "short_line" not in args.kinds:
                    raise ValueError("--anchors 需要与 short_line 一起使用")
                sizes = {index: image.size for index, image in enumerate(images.values(), 1)}
                anchors = measurement_anchors(read(args.anchors), load_ocr_lines(args.ocr_evidence, args.workspace, sizes),
                                              sizes, {row["input_image_index"] for row in plan})
            return batch_views(args, images, plan, grid_step=args.grid_step, inline=args.inline, anchors=anchors)
        if args.plan and args.regions:
            raise ValueError("--regions 与 --from-manifest 一起使用")
        if args.marked_only and not args.from_manifest:
            raise ValueError("--marked-only 与 --from-manifest 一起使用，以复用已有原图证据")
        plan = read(args.plan) if args.plan else comparison_plan(args)
        return batch_views(args, images, plan, inline=args.command == "inspect" or getattr(args, "inline", False))
    comparison = compare_context(args.draft, images, v5=any((args.workspace/name).exists() for name in ("v5-required","allow-empty-and-shared"))) if args.command == "compare" else None
    result, crop, marked = prepare_view(images, args.command, args.input_image_index, args.region,
                                       getattr(args, "kinds", None), comparison, font_height=getattr(args, "font_height", None))
    save_views(result, crop, marked, args.output, getattr(args, "marked", None))
    result["evidence_id"] = evidence_registry.register(args.workspace, result)
    return result


def read_mineru(args, images):
    """分页取回 OCR 行或指定区域的相交行，复用完整原图缓存。"""
    address = args.endpoint or environ.get("PAPER_ANALYSIS_MINERU_URL")
    source = args.source / "mineru"
    if not address and not source.is_dir():
        raise ValueError("使用 MinerU 时请提供 --endpoint 或配置 PAPER_ANALYSIS_MINERU_URL")
    indexed = dict(enumerate(images.values(), 1))
    areas = args.area or []
    window = args.line_range or ((1, OCR_WINDOW_SIZE) if args.inline else None)
    if window:
        start, stop = window
        if not 1 <= start <= stop or stop - start + 1 > OCR_WINDOW_SIZE:
            raise ValueError(f"OCR 行范围须从 1 起算且每次最多 {OCR_WINDOW_SIZE} 行")
        if areas:
            raise ValueError("OCR 行范围与 --area 独立使用")
    selected = list(dict.fromkeys([page for page, *_ in areas] or args.input_image_indices or indexed))
    if any(index not in indexed for index in selected):
        raise ValueError("MinerU 请求图序超出原图列表")
    for index, *box in areas:
        if not frame(box, indexed[index].size):
            raise ValueError("MinerU 查询区域必须是有效的原图像素框")
    rows, errors, requests = {}, {}, 0
    if source.is_dir():
        manifest = read(args.workspace / "inputs.json")
        for index in selected:
            original = manifest[index - 1]
            local = source / Path(original["name"]).with_suffix(".json").name
            try:
                evidence = input_images.read_evidence(local)
                if (evidence["image_sha256"] != original["sha256"]
                        or evidence["image_size"] != list(indexed[index].size)):
                    raise ValueError("原图 SHA-256 或尺寸不符")
                evidence["input_image_index"] = index
                ocr_page_lines(evidence, index, indexed[index].size)
                if type(evidence["skipped_lines"]) is not int or evidence["skipped_lines"] < 0:
                    raise ValueError("skipped_lines 须为非负整数")
                tables = evidence.get("table_blocks", [])
                if not isinstance(tables, list) or any(not isinstance(table, dict) for table in tables):
                    raise ValueError("table_blocks 须为对象数组")
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError) as exc:
                errors[index] = f"本地 MinerU 证据无效（{local.name}）：{exc}"
                continue
            digest = sha256(evidence_registry.canonical(evidence)).hexdigest()
            path = args.workspace / "mineru" / "input" / digest / f"page-{index}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            mineru_evidence.save_evidence(path, evidence)
            rows[index] = path, evidence, True
    missing = {index: indexed[index] for index in selected if index not in rows}
    if missing and address:
        try:
            online, failures, requests = mineru_evidence.collect(
                mineru_evidence.endpoint_url(address), args.workspace, missing, args.timeout,
                workers=getattr(args, "workers", 1)
            )
        except ValueError as exc:
            if not rows:
                raise
            errors.update({index: str(exc) for index in missing})
        else:
            rows.update(online)
            errors.update(failures)
    output = []
    for index in selected:
        if index not in rows:
            output.append({"input_image_index": index, "status": "unavailable", "fallback": "cv",
                           "error": errors.get(index, "没有本地 MinerU 证据且未配置接口")})
            continue
        path, evidence, cached = rows[index]
        lines = evidence["lines"]
        item = {"input_image_index": index, "status": "available" if lines else "no_lines", "cache_hit": cached,
                "line_count": len(lines), "skipped_lines": evidence["skipped_lines"], "evidence": str(path.resolve()),
                "table_block_count": len(evidence.get("table_blocks", [])),
                "supplemental_line_count": len(evidence.get("supplemental_lines", [])),
                "raw_middle_json": (str(path.with_name(f"page-{index}.middle.json").resolve())
                                    if path.with_name(f"page-{index}.middle.json").is_file() else None),
                "schema_version": evidence.get("schema_version", 1)}
        if not lines:
            item["fallback"] = "cv"
        if getattr(args, "detail", "lines") == "structured":
            item["structured"] = {key: evidence.get(key, [])
                                  for key in ("blocks", "line_details", "supplemental_lines", "table_blocks")}

        if getattr(args, "all_lines", False):
            item["lines"] = lines
            item["returned_line_count"] = len(lines)
        if window:
            visible = lines[start - 1:stop]
            item["lines"] = visible
            item["window"] = {"from": start if visible else None, "to": min(stop, len(lines)) if visible else None,
                              "remaining_after": max(0, len(lines) - stop),
                              "next_start": stop + 1 if stop < len(lines) else None}
        if areas:
            item["areas"] = [{"bbox": box,
                              "lines": [line for line in lines if boxes_overlap(box, line["bbox"])],
                              "table_blocks": [table for table in evidence.get("table_blocks", [])
                                               if table.get("bbox") and boxes_overlap(box, table["bbox"])]}
                             for page, *box in areas if page == index]
        output.append(item)
    return {"requests": requests, "input_images": output}


def ocr_page_lines(evidence, index, size):
    """校验 OCR 行 ID、文字和原图坐标。"""
    primary = evidence["lines"]
    supplemental = evidence.get("supplemental_lines", [])
    if not isinstance(primary, list) or not isinstance(supplemental, list):
        raise ValueError(f"第 {index} 图的 OCR 行须为数组")
    lines = {}
    for line in primary + supplemental:
        line_id = line["id"]
        if (not nonempty(line_id) or line_id in lines or not nonempty(line["text"])
                or not frame(line["bbox"], size)):
            raise ValueError(f"第 {index} 图包含无效或重复的 OCR 行：{line_id}")
        lines[line_id] = line
    return lines


def load_ocr_lines(paths, workspace, sizes, *, table_blocks=None):
    """检查当前卷 OCR 行的图序和坐标，可同时返回区域查询用的表格文字。"""
    root = (workspace / "mineru").resolve()
    by_page = {}
    for path in paths:
        path = path.resolve()
        if not path.is_relative_to(root):
            raise ValueError("OCR 证据须来自本卷工作目录的 mineru 缓存")
        evidence = read(path)
        index = evidence["input_image_index"]
        if (type(index) is not int or index not in sizes or index in by_page
                or evidence["image_size"] != list(sizes[index])):
            raise ValueError(f"MinerU 证据图序重复、无效或尺寸不符：第 {index} 图")
        by_page[index] = ocr_page_lines(evidence, index, sizes[index])
        if table_blocks is not None:
            table_blocks[index] = [table for table in evidence.get("table_blocks", [])
                                   if frame(table.get("bbox"), sizes[index])]
    return by_page


def measurement_anchors(items, lines_by_page, sizes, selected_pages):
    """加载模型选定的短线锚点，把 OCR 行或实框统一为原图坐标。"""
    if not isinstance(items, list) or not items:
        raise ValueError("测量锚点须为非空数组")
    anchors = {}
    for item in items:
        index = item["input_image_index"]
        if type(index) is not int or index not in selected_pages or index not in sizes:
            raise ValueError(f"测量锚点未落在本批原图：第 {index} 图")
        if "line_id" in item:
            if "bbox" in item or item["line_id"] not in lines_by_page.get(index, {}):
                raise ValueError(f"测量锚点应在 OCR 行和像素框中择一，且 OCR 行须存在：第 {index} 图")
            bbox = lines_by_page[index][item["line_id"]]["bbox"]
        else:
            bbox = item["bbox"]
            if not frame(bbox, sizes[index]):
                raise ValueError(f"第 {index} 图的测量锚点越界")
        anchors.setdefault(index, []).append({**item, "bbox": bbox})
    return anchors


def fill_from_ocr(record, lines_by_page, text_field, parts_field, label, *, build_boxes=True):
    """用模型选中的 OCR 行填缺失的文字和分块，保留显式修正。"""
    if "ocr_parts" not in record:
        return
    groups = record.pop("ocr_parts")
    if not isinstance(groups, list) or not groups:
        raise ValueError(f"{label}的 ocr_parts 须为非空数组")
    texts, parts = [], []
    used = set()
    for group in groups:
        index, ids = group["input_image_index"], group["line_ids"]
        if type(index) is not int or index not in lines_by_page:
            raise ValueError(f"{label}缺少第 {index} 图的 OCR 缓存，请用 --ocr-evidence 提供")
        if not isinstance(ids, list) or not ids or not all(map(nonempty, ids)):
            raise ValueError(f"{label}的 line_ids 须为非空字符串数组")
        lines = lines_by_page[index]
        for line_id in ids:
            if line_id not in lines or (index, line_id) in used:
                raise ValueError(f"{label}引用了不存在或重复的 OCR 行：第 {index} 图 {line_id}")
            used.add((index, line_id))
        texts.extend(lines[line_id]["text"] for line_id in ids)
        if build_boxes:
            boxes = [lines[line_id]["bbox"] for line_id in ids]
            parts.append({"input_image_index": index, "bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                                                       max(b[2] for b in boxes), max(b[3] for b in boxes)]})
    record.setdefault(text_field, "\n".join(texts))
    if build_boxes:
        record.setdefault(parts_field, parts)


def batch_views(args, images, plan, grid_step=0, inline=False, anchors=None, *, comparison=None, ocr_data=None):
    """生成题区图和清单，调用方可复用当前加载的叠图坐标与 OCR。"""
    if not isinstance(plan, list) or not plan:
        raise ValueError("批量计划应为非空数组")
    if args.sheet_max_side and not 256 <= args.sheet_max_side <= 4096:
        raise ValueError("拼图边长上限应为 256–4096 像素，0 表示只生成单图")
    ocr_lines, table_blocks = ocr_data if ocr_data is not None else ({}, {})
    if ocr_data is None and getattr(args, "ocr_evidence", None):
        sizes = {i: image.size for i, image in enumerate(images.values(), 1)}
        ocr_lines = load_ocr_lines(args.ocr_evidence, args.workspace, sizes, table_blocks=table_blocks)
    anchors = anchors or {}
    marked_only = getattr(args, "marked_only", False)
    args.output_dir.mkdir(exist_ok=False)
    regions = []
    created = []
    try:
        for index, region in enumerate(plan, 1):
            mode = region["mode"]
            if mode not in ("view", "detect", "compare"):
                raise ValueError(f"未知视图操作：{mode}")
            kinds = region.get("kinds", DETECTION_KINDS)
            if mode == "detect" and (not isinstance(kinds, (tuple, list)) or not kinds
                                     or any(kind not in DETECTION_KINDS + MEASUREMENT_KINDS for kind in kinds)):
                raise ValueError("批量计划使用了未知的检测或测量类型")
            if mode == "compare" and comparison is None:
                if args.draft is None:
                    raise ValueError("批量 compare 需要 --draft")
                comparison = compare_context(args.draft, images, v5=any((args.workspace/name).exists() for name in ("v5-required","allow-empty-and-shared")))
            result, crop, marked = prepare_view(images, mode, region["input_image_index"], region.get("region"),
                                               kinds, comparison, anchors.get(region["input_image_index"], ()), font_height=region.get("font_height"))
            step = region.get("grid_step", grid_step)
            if type(step) is not int or (step != 0 and step < 20):
                raise ValueError("grid_step 须为0或不小于20的整数")
            if step:
                if marked is None:
                    marked = crop.copy()
                coordinate_grid(marked, result["region"], step)
                result["grid_step"] = step
            label = f"R{index}"
            raw_path = None if marked_only else args.output_dir / f"{label}-raw.png"
            marked_path = args.output_dir / f"{label}-marked.png"
            save_views(result, crop, marked, raw_path, marked_path)
            if raw_path is not None:
                created.append(raw_path)
            if marked is not None:
                created.append(marked_path)
            result.update(id=label, mode=mode)
            if "source_region_id" in region:
                result["source_region_id"] = region["source_region_id"]
            regions.append(result)
        views = [(f"{row['id']} {kind}", row[key]) for row in regions
                 for kind, key in (("RAW", "original_view"), ("MARKED", "marked_view")) if key in row]
        inputs = contact_sheets(views, args.output_dir, args.sheet_max_side, created) if args.sheet_max_side else [
            {"path": path, "label": label} for label, path in views]
        for row in regions:
            row["evidence_id"] = evidence_registry.register(args.workspace, row)
        manifest = args.output_dir / "views.json"
        created.append(manifest)
        save_new(manifest, {"regions": regions, "images": inputs,
                            "source_images": read(args.workspace / "inputs.json")})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        for path in created:
            path.unlink(missing_ok=True)
        args.output_dir.rmdir()
        raise
    output = {"manifest": str(manifest.resolve()), "regions": len(regions),
              "images": [entry["path"] for entry in inputs],
              "evidence_ids": {row["id"]: row["evidence_id"] for row in regions}}
    for kind in ("curved_ink", "short_line", "ruled_line"):
        results = [{"id": row["id"], "input_image_index": row["input_image_index"], "region": row["region"], **row[kind]}
                   for row in regions if kind in row]
        if results:
            output[kind] = results
    if inline:
        output["measurements"] = [{"id": row["id"], "evidence_id": row["evidence_id"], "input_image_index": row["input_image_index"], "region": row["region"],
                                   "original_view": row.get("original_view"), "marked_view": row.get("marked_view"),
                                   "candidates": priority_candidates(row) if "candidates" in row else [],
                                   **{key: row[key] for key in ("candidate_sources", "anchors") if key in row}}
                                  for row in regions]
    if ocr_data is not None or getattr(args, "ocr_evidence", None):
        output["ocr_regions"] = [{"evidence_id": row["evidence_id"],
                                  "lines": [line for line in ocr_lines.get(row["input_image_index"], {}).values()
                                            if not line["id"].startswith("X") and boxes_overlap(row["region"], line["bbox"])],
                                  "supplemental_lines": [line for line in ocr_lines.get(row["input_image_index"], {}).values()
                                            if line["id"].startswith("X") and boxes_overlap(row["region"], line["bbox"])],
                                  "table_blocks": [table for table in table_blocks.get(row["input_image_index"], [])
                                                   if boxes_overlap(row["region"], table["bbox"])]} for row in regions]
    return output


def manifest_regions(path, workspace):
    """读取当前卷面的取证范围，供坐标装配和多轮复核复用。"""
    manifest = read(path)
    if manifest.get("source_images") != read(workspace / "inputs.json"):
        raise ValueError("批量取证清单不属于当前卷面")
    return {region["id"]: region for region in manifest["regions"]}


def all_regions(workspace, batch_manifest=None):
    """加载全局证据，以及明确指定的批次清单中的局部证据。"""
    regions = evidence_registry.load(workspace)
    if batch_manifest is not None:
        regions.update(manifest_regions(batch_manifest, workspace))
    return regions


def comparison_plan(args):
    """从上一批证据选取同范围复核，保留模型指定的区域顺序。"""
    if args.draft is None:
        raise ValueError("复用范围生成叠图需要 --draft")
    regions = manifest_regions(args.from_manifest, args.workspace)
    ids = args.regions or list(regions)
    if any(name not in regions for name in ids):
        raise ValueError("复核范围包含未知区域编号")
    return [{"mode": "compare", "input_image_index": regions[name]["input_image_index"], "region": regions[name]["region"],
             "source_region_id": name}
            for name in ids]


def resolve_part(choice, regions, sizes, *, answer_slot=False):
    """把候选编号、表格行列或裁片坐标转换成带原图页码的分块。"""
    region_id = choice["region_id"]
    if region_id not in regions:
        raise ValueError(f"未知取证区域：{region_id}")
    region = regions[region_id]
    page = region["input_image_index"]
    bounds = region["region"]
    if type(page) is not int or page not in sizes or not frame(bounds, sizes[page]):
        raise ValueError(f"取证区域 {region_id} 的页码或坐标无效")
    if set(choice) in ({"region_id", "candidate_id"}, {"region_id", "candidate_id", "bbox_role"}):
        candidate_id = choice["candidate_id"]
        found = [row for row in region.get("candidates", []) if row["id"] == candidate_id]
        if len(found) != 1 or found[0]["input_image_index"] != page:
            raise ValueError(f"区域 {region_id} 内没有唯一候选：{candidate_id}")
        candidate = found[0]
        role = choice.get("bbox_role")
        if role not in (None, "geometry", "suggested_answer"):
            raise ValueError("bbox_role 应为 geometry 或 suggested_answer")
        if answer_slot and candidate.get("kind") in INK_ONLY_KINDS and role is None:
            raise ValueError(f"{region_id}/{candidate_id} 是墨迹证据，不等于书写区域；请选 bbox_role=suggested_answer（如有）、明确 geometry 或用 local_bbox")
        if role == "suggested_answer":
            box = candidate.get("suggested_answer_bbox")
            if box is None:
                raise ValueError(f"{region_id}/{candidate_id} 无建议书写框，请使用 local_bbox")
        else:
            box = candidate["bbox"]
    elif set(choice) == {"region_id", "row", "column"}:
        row, column = choice["row"], choice["column"]
        if any(type(value) is not int or value < 1 for value in (row, column)):
            raise ValueError(f"区域 {region_id} 的行号与列号须为正整数")
        found = [cell for cell in region.get("candidates", [])
                 if cell.get("kind") == "cell" and cell.get("row") == row and cell.get("column") == column]
        if len(found) != 1 or found[0]["input_image_index"] != page:
            raise ValueError(f"区域 {region_id} 内没有唯一单元格：第 {row} 行第 {column} 列")
        box = found[0]["bbox"]
    elif set(choice) == {"region_id", "local_bbox"}:
        left, top, right, bottom = bounds
        local = choice["local_bbox"]
        if not frame(local, (right - left, bottom - top)):
            raise ValueError(f"区域 {region_id} 的局部坐标越界")
        box = [local[0] + left, local[1] + top, local[2] + left, local[3] + top]
    else:
        raise ValueError("每项应提供 region_id，并指定 candidate_id、local_bbox 或 row 和 column")
    if (not frame(box, sizes[page]) or box[0] < bounds[0] or box[1] < bounds[1]
            or box[2] > bounds[2] or box[3] > bounds[3]):
        raise ValueError(f"区域 {region_id} 的候选原图坐标越界")
    return {"input_image_index": page, "bbox": box}


def resolve_parts(args, sizes):
    """按模型指定顺序返回一组可直接录入结果的分块。"""
    regions = all_regions(args.workspace, args.manifest)
    selections = read(args.selections)
    if not isinstance(selections, list) or not selections:
        raise ValueError("框引用应为非空数组")
    return {"parts": [resolve_part(choice, regions, sizes, answer_slot=getattr(args, "answer_slots", False)) for choice in selections]}


def contact_sheets(views, directory, limit, created):
    """按原像素拼排小裁片，过大的视图单独给图并保留每块映射。"""
    inputs, panels = [], []
    x = y = row_height = 0
    header = 28
    font = ImageFont.load_default(size=18)

    def flush():
        """写当前拼图，然后释放画布。"""
        if not panels:
            return
        width = max(max(panel["box"][2], panel["box"][0] + 130) for panel in panels)
        height = max(panel["box"][3] for panel in panels)
        with Image.new("RGB", (width, height), "white") as canvas:
            draw = ImageDraw.Draw(canvas)
            for panel in panels:
                left, top, _, _ = panel["box"]
                with Image.open(panel["path"]) as tile:
                    canvas.paste(tile, (left, top))
                draw.text((left + 4, top - header + 4), panel["label"], fill="black", font=font)
            path = directory / f"sheet-{len(inputs) + 1}.png"
            with path.open("xb") as file:
                created.append(path)
                canvas.save(file, "PNG")
        inputs.append({"path": str(path.resolve()), "panels": list(panels)})
        panels.clear()

    for label, path in views:
        with Image.open(path) as tile:
            width, height = tile.size
        panel_width = max(width, 130)
        if width > limit or height + header > limit:
            flush()
            inputs.append({"path": path, "label": label})
            x = y = row_height = 0
            continue
        if x + panel_width > limit:
            x, y, row_height = 0, y + row_height + 8, 0
        if y + height + header > limit:
            flush()
            x = y = row_height = 0
        panels.append({"label": label, "path": path, "box": [x, y + header, x + width, y + header + height]})
        x += panel_width + 8
        row_height = max(row_height, height + header)
    flush()
    return inputs


def revision(args, images, sizes, *, policy=DEFAULT_DELIVERY):
    """按指定页合并宿主修订，留存前后版本和卷面证据。"""
    result = read_result(args.draft)
    data = result["input_images"]
    materials = result["materials"]
    validate(data, sizes, result["subject"], materials, policy=policy)
    changes = read(args.changes)
    page_ids = [row["input_image_index"] for row in changes]
    if not page_ids or any(type(p) is not int or p not in sizes for p in page_ids) or len(page_ids) != len(set(page_ids)):
        raise ValueError("修订页序必须存在且不能重复")
    if not nonempty(args.evidence):
        raise ValueError("请记录发现的问题、查看的卷面证据及改动")
    before = digest(data, images, result["subject"], materials)
    for row in changes:
        data[row["input_image_index"] - 1] = row
    new_id = 1
    for row in data:
        for question in row["questions"]:
            question["id"] = new_id
            new_id += 1
    validate(data, sizes, result["subject"], materials, policy=policy)
    record = {"previous_digest": before, "digest": digest(data, images, result["subject"], materials), "input_image_indices": page_ids,
              "evidence": args.evidence}
    save_new(args.output, result)
    try:
        save_new(args.output.with_suffix(".revision.json"), record)
    except OSError:
        args.output.unlink()
        raise
    return record


def expand_option_banks(result):
    """仅中间稿支持共享选项；正式结果仍逐子问保存 choice_options。"""
    banks = result.pop("option_banks", [])
    if not isinstance(banks, list):
        raise ValueError("option_banks 应为数组")
    by_id = {}
    for bank in banks:
        ident = bank.get("id")
        if not nonempty(ident) or ident in by_id or not isinstance(bank.get("choice_options"), list) or not bank["choice_options"]:
            raise ValueError("共享选项库需要唯一 id 和非空 choice_options")
        by_id[ident] = bank["choice_options"]
    for page in result["input_images"]:
        for question in page["questions"]:
            for answer in question["answers"]:
                if "option_bank_id" not in answer:
                    continue
                ident = answer.pop("option_bank_id")
                if ident not in by_id or answer.get("type") != "选择题":
                    raise ValueError(f"共享选项库 {ident} 不存在或不适用于该子问题型")
                if answer.get("choice_options") not in (None, [], by_id[ident]):
                    raise ValueError(f"共享选项库 {ident} 与显式选项冲突")
                answer["choice_options"] = by_id[ident]


def assemble_draft(data, sizes, regions, subject, materials=(), *, policy=DEFAULT_DELIVERY,
                   allow_shared_answers=False, allow_empty_answers=False):
    """装配题目字段与原图坐标，允许材料分块跨图及按 V5 契约共享作答区域。"""
    for material in materials:
        material["parts"] = [resolve_part(part, regions, sizes) if "region_id" in part else part
                             for part in material["parts"]] if policy.material_boxes else []
    next_id = 1
    for page in data:
        for q in page["questions"]:
            q.setdefault("id", next_id)
            q.setdefault("input_image_index", page["input_image_index"])
            next_id += 1
            q["question_parts"] = [resolve_part(p, regions, sizes) if "region_id" in p else p
                                   for p in q["question_parts"]] if policy.question_boxes else []
            if "figure_parts" in q:
                q["figure_parts"] = [resolve_part(p, regions, sizes) if "region_id" in p else p
                                     for p in q["figure_parts"]]
            for index, answer in enumerate(q["answers"], 1):
                answer.setdefault("index", index)
                parts = [resolve_part(p, regions, sizes, answer_slot=True) if "region_id" in p else p for p in answer["answer_parts"]]
                answer["answer_parts"] = parts
                if parts or not allow_empty_answers:
                    check_parts(parts, sizes)
                answer.setdefault("input_image_index", parts[0]["input_image_index"] if parts else q["input_image_index"])
                for field in ("answer_code", "type", "standard_answer", "correct_rule"):
                    answer.setdefault(field, "")
    questions = validate(data, sizes, subject, materials, policy=policy,
                         allow_shared_answers=allow_shared_answers, allow_empty_answers=allow_empty_answers)
    fill_output_defaults(questions)
    return questions


def expand_table_row(question, input_image_index, regions, *, question_boxes):
    """把模型选定的同一表格行和对应列展开为标准分块引用。"""
    if "table_row" not in question:
        if any("table_columns" in answer for answer in question["answers"]):
            raise ValueError("使用 table_columns 时，所属题目须指定 table_row")
        return
    table = question.pop("table_row")
    if (not isinstance(table, dict) or not {"region_id", "row"} <= table.keys()
            or table.keys() - {"region_id", "row", "question_column"}):
        raise ValueError("table_row 须提供 region_id、row，可选 question_column")
    region_id, row = table["region_id"], table["row"]
    if (not isinstance(region_id, str) or region_id not in regions
            or regions[region_id]["input_image_index"] != input_image_index or type(row) is not int or row < 1):
        raise ValueError("table_row 须引用题目所在图的区域，并提供正整数行号")
    reference = {"region_id": region_id, "row": row}
    if question_boxes and "question_column" in table:
        if "question_parts" in question:
            raise ValueError("question_column 与 question_parts 只能指定一项")
        question["question_parts"] = [{**reference, "column": table["question_column"]}]
    for answer in question["answers"]:
        if "table_columns" in answer:
            columns = answer.pop("table_columns")
            if "answer_parts" in answer or not isinstance(columns, list) or not columns:
                raise ValueError("table_columns 须为非空列号数组，且不能同时提供 answer_parts")
            answer["answer_parts"] = [{**reference, "column": column} for column in columns]


def blank_review(data, fingerprint, pairs=(), observation_digest=None, *, materials=(), coverage_digest=None,
                 policy=DEFAULT_DELIVERY):
    """列出必须复核的对象，已有独立观察时带出题号和作答位数，判断仍待模型确认。"""
    observed = {question["id"]: item for _, question, item in pairs}
    cross_page = off_page_parts(data)
    pages = []
    for page in data:
        input_image_index = page["input_image_index"]
        parts = [{"id": part["id"], "bbox": part["bbox"], "status": "uncertain", "anchor": ""}
                 for part in cross_page if part["input_image_index"] == input_image_index]
        record = {"input_image_index": input_image_index, "coverage_evidence": "", "missing": None, "off_page_parts": parts}
        if policy.delivery_mode == "low":
            items = []
            for q in page["questions"]:
                item = observed.get(q["id"], {})
                slots = item.get("slots")
                items.append([q["id"], item.get("question_code", ""), len(slots) if slots is not None else None])
            record["regions"] = [{"region": "", "status": "uncertain", "evidence": "", "items": items}] if items else []
            pages.append(record)
            continue
        items = []
        for q in page["questions"]:
            item = observed.get(q["id"], {})
            slots = item.get("slots")
            items.append({"id": q["id"], "printed_code": item.get("question_code", ""),
                          "stem": "uncertain", "answers": "uncertain",
                          "observed_slots": len(slots) if slots is not None else None, "evidence": ""})
        pages.append({**record, "items": items})
    result = {"digest": fingerprint, "input_images": pages}
    if observation_digest is not None:
        result["observation_digest"] = observation_digest
    if policy != DEFAULT_DELIVERY:
        result["delivery_policy"] = policy.record()
    if policy.delivery_mode == "low":
        result["materials"] = [{"id": item["id"], "status": "uncertain", "evidence": ""} for item in materials]
        if coverage_digest is not None:
            result["coverage_digest"] = coverage_digest
    return result


def page_review_context(result, input_image_index):
    """保守依赖：本页题目、跨页落框、相关材料与引用者；没有语义等价假设。"""
    materials = result["materials"]
    all_q = [q for page in result["input_images"] for q in page["questions"]]
    def parts(q):
        return q["question_parts"] + q.get("figure_parts", []) + [p for a in q["answers"] for p in a["answer_parts"]]
    relevant = [q for q in all_q if q["input_image_index"] == input_image_index or any(p["input_image_index"] == input_image_index for p in parts(q))]
    refs = {mid for q in relevant for a in q["answers"] for mid in a.get("material_ids", [])}
    refs.update(m["id"] for m in materials if any(p["input_image_index"] == input_image_index for p in m["parts"]))
    # Include questions referencing relevant materials even if they are elsewhere.
    relevant = [q for q in all_q if q in relevant or any(mid in refs for a in q["answers"] for mid in a.get("material_ids", []))]
    return {"subject": result["subject"], "questions": relevant,
            "materials": [m for m in materials if m["id"] in refs]}


def reuse_review_pages(template, result, old_result, old_audit, images, sizes, policy):
    """只继承已经完整验收且依赖完全不变的页；未变化不等于自动验收新内容。"""
    validate(old_result["input_images"], sizes, old_result["subject"], old_result["materials"], policy=policy)
    old_digest = digest(old_result["input_images"], images, old_result["subject"], old_result["materials"])
    verify_review(old_audit, old_result["input_images"], old_digest, old_result["materials"], policy=policy)
    if any(old_audit.get(key) != template.get(key) for key in ("observation_digest", "coverage_digest")):
        return [], "独立观察或覆盖清单变化，保守地重新复核全部页"
    reused = []
    for index, page in enumerate(template["input_images"], 1):
        if page_review_context(result, index) == page_review_context(old_result, index):
            template["input_images"][index - 1] = old_audit["input_images"][index - 1]
            reused.append(index)
    if policy.delivery_mode == "low":
        # A material's semantic references and geometry must be unchanged, including all referring questions.
        def context(res, ident):
            material = next((m for m in res["materials"] if m["id"] == ident), None)
            refs = [q for page in res["input_images"] for q in page["questions"] if any(ident in a.get("material_ids", []) for a in q["answers"])]
            return res["subject"], material, refs
        old_by_id = {row["id"]: row for row in old_audit["materials"]}
        for i, row in enumerate(template["materials"]):
            ident = row["id"]
            if ident in old_by_id and context(result, ident) == context(old_result, ident):
                template["materials"][i] = old_by_id[ident]
    return reused, None


def write_draft_template(args, sizes):
    """按独立题区清单生成紧凑草稿，保留题号、图序和待填写的作答子问。"""
    by_page = {index: {"input_image_index": index, "questions": []} for index in sizes}
    registered = set()
    for index, codes, slots in coverage_groups(read(args.coverage), by_page):
        registered.add(index)
        by_page[index]["questions"].extend(
            {"question_code": code, "answers": [{} for _ in range(slots)]} for code in codes
        )
    pages = list(by_page.values())
    save_new(args.output, {"subject": args.subject, "materials": [], "input_images": pages})
    return {"status": "draft_template", "draft": str(args.output.resolve()),
            "questions": sum(len(page["questions"]) for page in pages),
            "unlisted_pages": [index for index in by_page if index not in registered]}


def results(args):
    """执行预览或验收，正式导出需要一份覆盖全卷的独立卷面清单。"""
    from tools import batch_patch, bound_review, slot_units, work_state

    if args.command == "render" and args.output.name.casefold() in {"report.html", "result.json"}:
        raise ValueError("render 只生成预览，请使用 preview.html；正式交付请使用 export")
    if args.command == "export" and not (args.observations or args.coverage):
        raise ValueError("正式导出需要 --observations 或 --coverage，须独立登记每张原图和题号")
    images = input_images.load_input_images(args.source, args.workspace)
    sizes = {index: im.size for index, im in enumerate(images.values(), 1)}
    if args.command in ("submit", "snapshot"):
        path = args.workspace / "progress.json"
        state = work_state.read_state(path, read(args.workspace / "inputs.json"))
        if args.command == "submit":
            state = work_state.apply(state, read(args.updates), sizes)
            work_state.save(path, state)
            return {"status": "recorded", "revision": state["revision"], "state": str(path.resolve()),
                    "counts": {k: len(v) for k, v in state["objects"].items()}}
        compact, observations, coverage = work_state.snapshot(state, sizes, args.subject)
        args.output_dir.mkdir(exist_ok=False)
        paths = {}
        for name, value in (("compact", compact), ("observed", observations), ("coverage", coverage)):
            if value:
                dest = args.output_dir / (name + ".json")
                save_new(dest, value)
                paths[name] = str(dest.resolve())
        return {"status": "snapshot_not_validated", "revision": state["revision"], **paths}
    if args.command == "draft-template":
        return write_draft_template(args, sizes)
    if args.command == "resolve":
        return resolve_parts(args, sizes)
    policy = DeliveryPolicy.from_args(args)
    handoff = args.command == "verify" and policy.delivery_mode == "low" and bool(args.observations or args.coverage)
    whole_paper = args.command in ("export", "audit-finish") or handoff
    if args.command == "revise":
        return revision(args, images, sizes, policy=policy)
    result = read_result(args.result if args.command == "render" else args.draft)
    data = result["input_images"]
    subject = result["subject"]
    materials = result["materials"]
    if args.command == "patch":
        old_result = read_result(args.draft)
        result = batch_patch.apply(result, read(args.updates), resolve_part, sizes, all_regions(args.workspace, args.manifest))
        data, materials = result["input_images"], result["materials"]
    pairs = []
    observation_issues = {}
    observation_digest = None
    regions = all_regions(args.workspace, getattr(args, "manifest", None))
    lines_by_page = load_ocr_lines(getattr(args, "ocr_evidence", []), args.workspace, sizes)
    if getattr(args, "observations", None):
        source_observations = read(args.observations)
        observations = resolve_observations(source_observations, regions, lines_by_page, sizes,
                                            question_boxes=policy.question_boxes)
        # 纯像素清单沿用原指纹。使用引用时，也把解析结果绑定到复核指纹。
        bound = source_observations if source_observations == observations else [source_observations, observations]
        observation_digest = sha256(json.dumps(bound, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        pairs, observation_issues = observed_questions(data, observations, sizes, whole_paper=whole_paper,
                                                       question_boxes=policy.question_boxes)
    allow_shared_answers = (args.workspace / "v5-required").exists()
    if args.command == "assemble":
        expand_option_banks(result)
        order_issues = [f"图 {index} {message}" for index, messages in observation_issues.items() for message in messages]
        if order_issues:
            raise ValueError("；".join(order_issues))
        for page in data:
            for question in page["questions"]:
                expand_table_row(question, page["input_image_index"], regions, question_boxes=policy.question_boxes)
        for index, question, item in pairs:
            if "question_parts" in item:
                question.setdefault("question_parts", item["question_parts"])
            slots = item["slots"]
            if slots is not None:
                if len(slots) != len(question["answers"]):
                    raise ValueError(f"图 {index} 题 {item['question_code']} · 原图有 {len(slots)} 个作答位，"
                                     f"草稿有 {len(question['answers'])} 个")
                for parts, answer in zip(slots, question["answers"]):
                    answer.setdefault("answer_parts", parts)
        for material in materials:
            fill_from_ocr(material, lines_by_page, "content", "parts", f"材料 {material['id']}",
                          build_boxes=policy.material_boxes)
        for page in data:
            for question in page["questions"]:
                fill_from_ocr(question, lines_by_page, "question_stem", "question_parts",
                              f"图 {page['input_image_index']} 题 {question['question_code']}",
                              build_boxes=policy.question_boxes)
        questions = assemble_draft(data, sizes, regions, subject, materials, policy=policy,
                                   allow_shared_answers=allow_shared_answers, allow_empty_answers=allow_shared_answers)
    else:
        if "option_banks" in result or any("option_bank_id" in a for p in data for q in p["questions"] for a in q["answers"]):
            raise ValueError("共享选项引用须先 assemble 展开")
        questions = validate(data, sizes, subject, materials, policy=policy,
                             allow_shared_answers=allow_shared_answers, allow_empty_answers=allow_shared_answers)
    coverage = {}
    coverage_digest = None
    slot_records = {question["id"]: [item] for _, question, item in pairs}
    if getattr(args, "coverage", None):
        groups = read(args.coverage)
        coverage = coverage_issues(data, groups, whole_paper=whole_paper and not args.observations,
                                   matched_records=slot_records)
        if policy.delivery_mode == "low":
            coverage_digest = sha256(json.dumps(groups, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    # A partial draft without an independent inventory remains possible. When the
    # model supplies one, enforce slot granularity before assembly/review/export.
    # Formal export already requires a whole-paper coverage or observation file.
    for question in questions:
        records = slot_records.get(question["id"])
        if records:
            coverage.setdefault(question["input_image_index"], []).extend(slot_units.issues(question, records))
    # V5 允许不同逻辑答案共享物理空间；原图复核独立核对真实归属。
    if not allow_shared_answers:
        for index, messages in sibling_overlap_issues(questions,slot_records).items():
            coverage.setdefault(index, []).extend(messages)
    check_observed_parts(pairs, observation_issues, question_boxes=policy.question_boxes)
    for index, messages in observation_issues.items():
        coverage.setdefault(index, []).extend(messages)
    missing = [f"图 {index} {message}" for index, messages in coverage.items() for message in messages]
    if missing:
        raise ValueError("；".join(missing))
    if args.command == "render":
        if policy.question_boxes and any(not question["question_parts"] for question in questions):
            raise ValueError("题目缺少题干框，请先完成结果")
        document = render_result(result, images, f"未验收预览 · {args.title}")
        with args.output.open("x", encoding="utf-8") as output:
            try:
                output.write(document)
            except OSError:
                output.close()
                args.output.unlink()
                raise
        return {"status": "preview", "html": str(args.output.resolve()), "source_json": str(args.result.resolve()),
                "subject": subject}
    fingerprint = digest(data, images, subject, materials)
    v4_build = None
    if args.command in ("verify", "export") and (args.workspace / "v4-required").exists():
        # Bound review must use the draft assembled for the same input images.
        v4_build = record = read(args.workspace / "v4-build.json")
        state = read(args.workspace / "pipeline-v4.json")
        if (record["revision"] != state["revision"] or fingerprint != record["digest"]
                or args.draft.resolve() != Path(record["draft"]).resolve()
                or not args.coverage or args.coverage.resolve() != Path(record["coverage"]).resolve()):
            raise ValueError("V4 交付必须使用当前 v4_build 生成的草稿及覆盖清单")
    if args.command == "export" and args.expected_digest is not None and fingerprint != args.expected_digest:
        raise ValueError("草稿或原图已变化，请重新验收后导出")
    if args.command in ("patch", "audit-status", "audit-record", "audit-finish"):
        targets = bound_review.objects(result, read(args.workspace / "inputs.json"), policy, observation_digest, coverage_digest)
        if args.command == "patch":
            save_new(args.output, result)
            pending = bound_review.status(args.workspace, targets)
            # Return the original and new neighborhoods as suggestions, never infer semantic extent.
            old_targets = bound_review.objects(old_result, read(args.workspace / "inputs.json"), policy, observation_digest, coverage_digest)
            changed = [k for k,t in targets.items() if old_targets.get(k, {}).get("binding") != t["binding"]]
            plan = batch_patch.review_plan(old_targets, targets, changed, sizes)
            return {"status":"patched_not_reviewed", "draft":str(args.output.resolve()), "digest":fingerprint,
                    "changed_objects":changed, "review_plan":plan, "pending_count":len(pending["pending"])}
        if args.command == "audit-status":
            return {"digest":fingerprint, **bound_review.status(args.workspace, targets)}
        if args.command == "audit-record":
            attached = None
            if args.attachments:
                attached = read(args.attachments)
            if environ.get("PAPER_ANALYSIS_REQUIRE_ATTACHMENTS") == "1" and attached is None:
                raise ValueError("本宿主要求复核证据来自实际返回的 MCP 附件")
            recorded = bound_review.record(args.workspace, targets, read(args.records), regions, fingerprint, sizes, attached=attached)
            (args.workspace / "bound-review" / "required").touch()
            return {"digest":fingerprint, **recorded}
        if not (args.observations or args.coverage):
            raise ValueError("audit-finish 需要覆盖全卷的独立观察或覆盖清单")
        records = bound_review.require(args.workspace, targets)
        template = blank_review(data, fingerprint, pairs, observation_digest, materials=materials,
                                coverage_digest=coverage_digest, policy=policy)
        bound_review.finish(template, result, records, policy)
        verify_review(template, data, fingerprint, materials, policy=policy)
        save_new(args.output, template)
        return {"status":"bound_review_ready", "digest":fingerprint,"review":str(args.output.resolve())}
    if args.command == "assemble":
        save_new(args.output, result)
        if args.review_out:
            try:
                save_new(args.review_out, blank_review(data, fingerprint, pairs, observation_digest,
                                                      materials=materials, coverage_digest=coverage_digest, policy=policy))
            except OSError:
                args.output.unlink()
                raise
        return {"status": "valid_structure", "digest": fingerprint, "questions": len(questions),
                "draft": str(args.output.resolve()),
                "review_template": str(args.review_out.resolve()) if args.review_out else None,
                "off_page_parts": off_page_parts(data)}
    if args.command == "review-template":
        template = blank_review(data, fingerprint, pairs, observation_digest,
                                materials=materials, coverage_digest=coverage_digest, policy=policy)
        reused, reason = [], None
        if bool(args.previous_draft) != bool(args.previous_review):
            raise ValueError("--previous-draft 和 --previous-review 必须同时提供")
        if args.previous_draft:
            reused, reason = reuse_review_pages(template, result, read_result(args.previous_draft), read(args.previous_review), images, sizes, policy)
        save_new(args.output, template)
        return {"digest": fingerprint, "review_template": str(args.output.resolve()),
                "off_page_parts": off_page_parts(data), "reused_pages": reused, "reuse_reason": reason}
    if args.command == "validate":
        return {"status": "valid_structure", "digest": fingerprint, "questions": len(questions),
                "off_page_parts": off_page_parts(data)}
    audit = read(args.review)
    if isinstance(audit, dict) and audit.get("observation_digest") != observation_digest:
        raise ValueError("请使用与复核清单绑定的同一份原图观察清单")
    if policy.delivery_mode == "low" and isinstance(audit, dict) and audit.get("coverage_digest") != coverage_digest:
        raise ValueError("请使用与低档复核绑定的同一份题区覆盖清单")
    verify_review(audit, data, fingerprint, materials, policy=policy)
    if allow_shared_answers and v4_build is not None:
        check_no_area_review(audit.get("no_area_checks", []), read(Path(v4_build["slot_map"])))
    if environ.get("PAPER_ANALYSIS_BOUND_REVIEW") == "1" or (args.workspace / "bound-review" / "required").exists():
        targets = bound_review.objects(result, read(args.workspace / "inputs.json"), policy, observation_digest, coverage_digest)
        bound_review.require(args.workspace, targets)
    if args.command == "verify":
        verified = {"status": "reviewed", "digest": fingerprint}
        if handoff:
            fields = ("source", "workspace", "draft", "review", "coverage", "observations", "manifest")
            verified["delivery_policy"] = policy.record()
            verified["export_inputs"] = {
                key: str(getattr(args, key).resolve()) for key in fields if getattr(args, key) is not None
            }
            verified["export_inputs"]["ocr_evidence"] = [str(path.resolve()) for path in args.ocr_evidence]
        return verified
    fill_output_defaults(questions)
    group_errors = list(question_group_errors(result["question_groups"], {q["id"] for q in questions}))
    if group_errors:
        raise ValueError("；".join(f"{path}：{reason}" for path, reason in group_errors))
    result_path = args.output.with_name("result.json")
    write_pair(args.output, render_result(result, images, args.title, policy=policy), result, result_path)
    answer_slots = [answer for q in questions for answer in q["answers"]]
    return {"status": "ready", "html": str(args.output.resolve()), "json": str(result_path.resolve()),
            "digest": fingerprint, "input_image_count": len(images), "subject": subject,
            "questions": len(questions), "answer_slots": len(answer_slots),
            "answer_parts": sum(len(answer["answer_parts"]) for answer in answer_slots),
            "delivery_policy": policy.record()}


def cli():
    """解析独立工具参数，向宿主返回可读的 JSON 状态。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True, help="包含 image/ 的输入目录")
    parser.add_argument("--workspace", type=Path, required=True)
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("input-images")
    prepare = actions.add_parser("prepare", help="一次获取页清单、输入指纹和可选 OCR")
    mineru = actions.add_parser("mineru", help="可选的 MinerU 印刷文字与行框取证")
    mineru.add_argument("--endpoint")
    mineru.add_argument("--workers", type=int, choices=range(1, 9), default=1, help="可选单页 HTTP 并发数，默认1")
    mineru.add_argument("--detail", choices=("lines", "structured"), default="lines")
    mineru.add_argument("--timeout", type=int, choices=range(1, 601), metavar="1..600", default=180)
    mineru_scope = mineru.add_mutually_exclusive_group()
    mineru_scope.add_argument("--input-image-indices", nargs="+", type=int)
    mineru_scope.add_argument("--area", action="append", nargs=5, type=int, metavar=("IMAGE_INDEX", "X1", "Y1", "X2", "Y2"))
    mineru_window = mineru.add_mutually_exclusive_group()
    mineru_window.add_argument("--all-lines", action="store_true", help="返回完整主 OCR 行，长卷可能超出宿主工具输出限制")
    mineru_window.add_argument("--inline", action="store_true", help="返回选中页的前 30 行和下一批起点")
    mineru_window.add_argument("--line-range", nargs=2, type=int, metavar=("START", "END"),
                               help="读取包含两端的 OCR 行范围，序号从 1 起，每次最多 30 行")
    prepare.add_argument("--endpoint")
    prepare.add_argument("--all-lines", action="store_true")
    prepare.add_argument("--timeout", type=int, choices=range(1, 601), default=180)
    prepare.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    prepare.add_argument("--input-image-indices", nargs="+", type=int)
    prepare.set_defaults(area=None, line_range=None, inline=False, detail="lines")
    submit = actions.add_parser("submit", help="增量登记模型独立取得的事实/草稿")
    submit.add_argument("--updates", type=Path, required=True)
    snapshot = actions.add_parser("snapshot", help="从已登记状态导出未验收的草稿和独立观察")
    snapshot.add_argument("--subject", choices=SUBJECTS, default="未知")
    snapshot.add_argument("--output-dir", type=Path, required=True)
    evidence = actions.add_parser("evidence", help="查询本卷全局证据 ID")
    evidence.add_argument("--ids", nargs="+")
    evidence.add_argument("--render", action="store_true")
    evidence.add_argument("--view-region", nargs=4, type=int)
    batch = actions.add_parser("batch", aliases=["inspect"])
    batch_input = batch.add_mutually_exclusive_group(required=True)
    batch_input.add_argument("--plan", type=Path)
    batch_input.add_argument("--from-manifest", type=Path)
    batch.add_argument("--regions", nargs="+")
    batch.add_argument("--marked-only", action="store_true", help="已有原图证据时，复用指定区域并仅生成新叠图")
    batch.add_argument("--output-dir", type=Path, required=True)
    batch.add_argument("--draft", type=Path)
    batch.add_argument("--sheet-max-side", type=int, default=0)
    batch.add_argument("--inline", action="store_true", help="同时返回裁片路径和候选坐标")
    batch.add_argument("--ocr-evidence", type=Path, action="append", default=[], help="同时返回区域相交的已有 OCR 行")
    measure = actions.add_parser("measure")
    measure.add_argument("--area", action="append", type=int, nargs=5, required=True,
                         metavar=("IMAGE_INDEX", "X1", "Y1", "X2", "Y2"))
    measure.add_argument("--output-dir", type=Path, required=True)
    measure.add_argument("--kinds", nargs="+", choices=DETECTION_KINDS + MEASUREMENT_KINDS,
                         default=["ink_row", "horizontal_ink"])
    measure.add_argument("--grid-step", type=int, default=50)
    measure.add_argument("--font-height", type=int, help="已观察到的局部印刷字高，原图像素；仅辅助括号和短线候选")
    measure.add_argument("--sheet-max-side", type=int, default=0)
    measure.add_argument("--inline", action="store_true", help="同次返回所选区域的候选坐标")
    measure.add_argument("--anchors", type=Path, help="短线候选的 OCR 行锚点或原图框清单")
    measure.add_argument("--ocr-evidence", type=Path, action="append", default=[], help="测量引用的本卷 OCR 证据")
    resolve = actions.add_parser("resolve")
    resolve.add_argument("--manifest", type=Path)
    resolve.add_argument("--selections", type=Path, required=True)
    resolve.add_argument("--answer-slots", action="store_true", help="按作答位语义校验墨迹候选")
    draft_template = actions.add_parser("draft-template", help="用已确认的题区清单生成待填写的简写草稿")
    draft_template.add_argument("--coverage", type=Path, required=True)
    draft_template.add_argument("--subject", choices=SUBJECTS, default="未知")
    draft_template.add_argument("--output", type=Path, required=True)
    assemble = actions.add_parser("assemble")
    add_delivery_options(assemble)
    assemble.add_argument("--draft", type=Path, required=True)
    assemble.add_argument("--output", type=Path, required=True)
    assemble.add_argument("--manifest", type=Path)
    assemble.add_argument("--ocr-evidence", type=Path, action="append", default=[],
                          help="提供当前工作目录内 MinerU 返回的页证据路径，可重复")
    assemble.add_argument("--review-out", type=Path)
    assemble.add_argument("--coverage", type=Path, help="核对模型独立观察记录的题区清单")
    assemble.add_argument("--observations", type=Path, help="复用并检查模型从原图取得的逐题观察")
    review_template = actions.add_parser("review-template")
    add_delivery_options(review_template)
    review_template.add_argument("--draft", type=Path, required=True)
    review_template.add_argument("--previous-draft", type=Path)
    review_template.add_argument("--previous-review", type=Path)
    review_template.add_argument("--output", type=Path, required=True)
    review_template.add_argument("--observations", type=Path)
    review_template.add_argument("--coverage", type=Path)
    review_template.add_argument("--manifest", type=Path)
    review_template.add_argument("--ocr-evidence", type=Path, action="append", default=[])
    render = actions.add_parser("render")
    add_delivery_options(render)
    render.add_argument("--result", type=Path, required=True)
    render.add_argument("--output", type=Path, required=True)
    render.add_argument("--title", default="试卷分析")
    for name in ("view", "detect", "compare"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--input-image-index", type=int, required=True)
        cmd.add_argument("--region", type=int, nargs=4)
        cmd.add_argument("--output", type=Path, required=True)
        if name != "view":
            cmd.add_argument("--marked", type=Path, required=True)
        if name == "detect":
            cmd.add_argument("--font-height", type=int)
            cmd.add_argument("--kinds", nargs="+", choices=DETECTION_KINDS + MEASUREMENT_KINDS,
                             default=DETECTION_KINDS)
        if name == "compare":
            cmd.add_argument("--draft", type=Path, required=True)
    for name in ("patch", "audit-status", "audit-record", "audit-finish"):
        cmd = actions.add_parser(name)
        add_delivery_options(cmd)
        cmd.add_argument("--draft", type=Path, required=True)
        cmd.add_argument("--coverage", type=Path)
        cmd.add_argument("--observations", type=Path)
        cmd.add_argument("--manifest", type=Path)
        cmd.add_argument("--ocr-evidence", type=Path, action="append", default=[])
        if name in ("patch", "audit-finish"):
            cmd.add_argument("--output", type=Path, required=True)
        if name == "patch":
            cmd.add_argument("--updates", type=Path, required=True)
        if name == "audit-record":
            cmd.add_argument("--records", type=Path, required=True)
            cmd.add_argument("--attachments", type=Path)
    for name in ("validate", "verify", "revise", "export"):
        cmd = actions.add_parser(name)
        add_delivery_options(cmd)
        cmd.add_argument("--draft", type=Path, required=True)
        if name in ("validate", "verify", "export"):
            cmd.add_argument("--coverage", type=Path, help="核对模型独立观察记录的题区清单")
            cmd.add_argument("--observations", type=Path)
            cmd.add_argument("--manifest", type=Path)
            cmd.add_argument("--ocr-evidence", type=Path, action="append", default=[])
        if name in ("verify", "export"):
            cmd.add_argument("--review", type=Path, required=True)
        if name in ("revise", "export"):
            cmd.add_argument("--output", type=Path, required=True)
        if name == "revise":
            cmd.add_argument("--changes", type=Path, required=True)
            cmd.add_argument("--evidence", required=True)
        if name == "export":
            cmd.add_argument("--title", default="试卷分析")
            cmd.add_argument("--expected-digest", help="只导出对应复核指纹的草稿和原图")
    args = parser.parse_args()
    args.workspace.mkdir(parents=True, exist_ok=True)
    try:
        result = photos(args) if args.command in {"input-images", "view", "detect", "compare", "batch", "inspect", "measure", "mineru", "evidence", "prepare"} else results(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(1, json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2 if args.command == "mineru" else None))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    cli()
