"""将已确定独立答案的共享原图区域拆为独立作答框。"""
from collections import Counter
from itertools import accumulate, combinations, groupby

from tools.image_geometry import area, intersection, iou


def split_bbox(bbox, count):
    """仅沿 X 轴均分整数像素，保持完整覆盖及原来的纵向范围。"""
    left, top, right, bottom = bbox
    width = right - left
    if count < 1 or width < count or bottom <= top:
        raise ValueError("区域尺寸不足，无法给每项分配有效作答框")
    edges = [left + width * i // count for i in range(count + 1)]
    return [[x1, top, x2, bottom] for x1, x2 in zip(edges, edges[1:])]


def _width(part):
    """取得一段原图作答区域的横向可用像素。"""
    return part["bbox"][2] - part["bbox"][0]


def _enclose_on_image(parts):
    """为同图上的数段作答区域构造外接框。"""
    boxes = [part["bbox"] for part in parts]
    return {"input_image_index": parts[0]["input_image_index"],
            "bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                     max(b[2] for b in boxes), max(b[3] for b in boxes)]}


def _image_quotas(widths, count):
    """逻辑拼接图宽，按每个等宽区间最大占比归图，同比分给先出现的图。"""
    total = sum(widths)
    # 把坐标乘以 count，避免浮点舍入改变恰好五五开的归属。
    edges = [0, *(x * count for x in accumulate(widths))]
    quotas = [0] * len(widths)
    for i in range(count):
        left, right = i * total, (i + 1) * total
        owner = max(range(len(widths)), key=lambda j: min(edges[j + 1], right) - max(edges[j], left))
        quotas[owner] += 1
    return quotas


def _row_quotas(widths, count):
    """已确认每段承载独立填写项时，按宽度分整数份，每段至少一份。"""
    total = sum(widths)
    if total < count:
        raise ValueError("图内有效宽度不足，无法为每项分配至少一像素")
    quotas = [1] * len(widths)
    for _ in range(count - len(widths)):
        owner = max((i for i, width in enumerate(widths) if quotas[i] < width),
                    key=lambda i: count * widths[i] - quotas[i] * total)
        quotas[owner] += 1
    return quotas


def _allocate(parts, count):
    """按原图顺序分配答案后生成物理框，零份原图只留在日志里。"""
    by_image = {}
    for part in parts:
        by_image.setdefault(part["input_image_index"], []).append(part)
    if len(by_image) != sum(1 for _ in groupby(parts, key=lambda part: part["input_image_index"])):
        raise ValueError("共享区域按阅读顺序提交，每张原图的分块须连续")
    # 段数超过空数时改用同图外接框，物理坐标从不跨原图合并。
    image_parts = [[_enclose_on_image(rows)] if len(parts) > count else rows for rows in by_image.values()]
    widths = [sum(map(_width, rows)) for rows in image_parts]
    quotas = _image_quotas(widths, count)
    frames, allocation = [], []
    for rows, width, quota in zip(image_parts, widths, quotas):
        image = rows[0]["input_image_index"]
        allocation.append({"input_image_index": image, "effective_width": width, "answer_count": quota})
        if not quota:
            continue
        if len(rows) > quota:
            rows = [_enclose_on_image(rows)]
        row_quotas = _row_quotas(list(map(_width, rows)), quota)
        allocation[-1]["segments"] = [{"bbox": row["bbox"], "answer_count": n} for row, n in zip(rows, row_quotas)]
        for row, n in zip(rows, row_quotas):
            frames.extend({"input_image_index": image, "bbox": box} for box in split_bbox(row["bbox"], n))
    return frames, allocation


def _match(first, second):
    """逐分块比较同图且同序的区域，返回最弱的 IoU。"""
    if len(first) != len(second):
        return 0.0
    return min((iou(a["bbox"], b["bbox"]) if a["input_image_index"] == b["input_image_index"] else 0.0
                for a, b in zip(first, second)), default=0.0)


def split_shared_answer_regions(result, iou_threshold=0.90):
    """返回按题号和答案索引键控的区域替换及审计记录，原输入和语义字段保持原样。"""
    if not 0 < iou_threshold <= 1:
        raise ValueError("共享区域 IoU 阈值须在 (0, 1] 内")
    replacements, audit = {}, []
    for image in result["input_images"]:
        for question in image["questions"]:
            if question.get("type") == "作文题":
                continue
            answers = question["answers"]
            # 卡上多个逻辑小问可能共用一个完整大区，不按填空数切割真实书写空间。
            eligible = [a["answer_parts"] if a["type"] == "填空题" and not a.get("choice_options")
                        and a.get("answer_position_type") in (None, "underline", "parenthesis") else []
                        for a in answers]
            start = 0
            while start < len(answers):
                stop = start + 1
                while (stop < len(answers) and answers[stop]["index"] == answers[stop - 1]["index"] + 1
                       and all(_match(eligible[stop], eligible[j]) >= iou_threshold for j in range(start, stop))):
                    stop += 1
                if stop - start >= 2:
                    group = eligible[start:stop]
                    indexes = [a["index"] for a in answers[start:stop]]
                    similarities = [{"answers": [indexes[i], indexes[j]], "iou": _match(group[i], group[j])}
                                    for i, j in combinations(range(len(group)), 2)]
                    signatures = [tuple((p["input_image_index"], tuple(p["bbox"])) for p in parts) for parts in group]
                    frequency = Counter(signatures)
                    representative = max(range(len(group)), key=lambda i: (frequency[signatures[i]],
                                         sum(_match(group[i], parts) for parts in group)))
                    event = {"question_id": question["id"], "answer_indexes": indexes,
                             "original_regions": group, "pairwise_iou": similarities,
                             "basis": group[representative]}
                    audit.append(event)
                    try:
                        frames, allocation = _allocate(event["basis"], len(group))
                        event.update(allocation=allocation, split_parts=frames)
                        for other in answers[:start] + answers[stop:]:
                            if any(a["input_image_index"] == b["input_image_index"] and area(intersection(a["bbox"], b["bbox"]))
                                   for a in frames for b in other["answer_parts"]):
                                raise ValueError(f"拆分框与作答 {other['index']} 的既有区域重叠")
                    except ValueError as exc:
                        event.update(status="invalid", reason=str(exc))
                    else:
                        event["status"] = "split"
                        replacements.update({(question["id"], index): [frame] for index, frame in zip(indexes, frames)})
                start = stop
    return replacements, audit
