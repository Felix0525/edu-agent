"""检查答题卡作答形式与逐项答案来源。来源证据只保存在运行目录中。"""

POSITION_TYPES = ("answer_sheet_option", "underline", "parenthesis", "large_answer_area",
                  "drawing_area", "matching_area", "other")
SOURCE_STATUSES = ("matched", "not_found", "unclear", "conflict")


def check_card_position(answer):
    """填涂编号是卡上实际印刷的标记，与试卷上的题型、选项文本分开核验。"""
    from tools.paper import choice_code, nonempty

    kind = answer.get("answer_position_type")
    if kind not in POSITION_TYPES:
        raise ValueError("answer_position_type 须为答题卡实际作答形式")
    codes = answer.get("option_codes")
    if (not isinstance(codes, list) or not all(map(nonempty, codes))
            or len(set(map(choice_code, codes))) != len(codes)):
        raise ValueError("option_codes 须为不重复的非空编号字符串数组")
    if bool(codes) != (kind == "answer_sheet_option"):
        raise ValueError("填涂区须记录卡上可见的选项编号，其他作答形式的 option_codes 必须为 []")


def check_answer_source(source, answer, page_count):
    """校验答案卷页码、转录与最终答案的关系，只有明确命中才允许越界选项。"""
    from tools.paper import nonempty

    if not isinstance(source, dict) or set(source) != {"status", "answer_image_indices", "raw_answer", "evidence"}:
        raise ValueError("须提供 status、answer_image_indices、raw_answer 和 evidence")
    status = source["status"]
    pages = source["answer_image_indices"]
    raw = source["raw_answer"]
    if status not in SOURCE_STATUSES or not isinstance(raw, str) or not nonempty(source["evidence"]):
        raise ValueError("须给出合法匹配状态、字符串转录及非空的实际核查依据")
    if (not isinstance(pages, list) or any(type(i) is not int or not 1 <= i <= page_count for i in pages)
            or len(set(pages)) != len(pages)):
        raise ValueError(f"answer_image_indices 须为不重复的答案卷页码，范围 1–{page_count}")
    if status == "not_found":
        if pages or raw:
            raise ValueError("明确缺答时 answer_image_indices 填 []，raw_answer 填空字符串")
        return False
    if not pages:
        raise ValueError("须列出实际核对的答案卷来源页码")
    if status == "matched":
        if not nonempty(raw) or raw != answer.get("standard_answer"):
            raise ValueError("答案卷已命中，standard_answer 须与非空 raw_answer 一致")
        return True
    if answer.get("standard_answer") != "":
        raise ValueError("答案卷内容模糊或冲突，复核仍不确定时 standard_answer 须留空")
    return False


def source_records(draft):
    """提取同一份通过校验的草稿中的来源记录，不把草稿证据混入正式结果。"""
    rows = []
    for page in draft["input_images"]:
        for question in page["questions"]:
            if question.get("type") == "作文题":
                continue
            for answer in question["answers"]:
                record = answer.get("answer_source", {"status": "not_provided"})
                value = answer["standard_answer"]
                origin = "answer_image" if record["status"] == "matched" else "model" if value.strip() else "missing"
                rows.append({"question_id": question["id"], "answer_index": answer["index"],
                             "source": origin, "standard_answer": value, **record})
    return rows
