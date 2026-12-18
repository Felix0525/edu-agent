"""基于原图测量横线、括号与表格等几何元素，并转换坐标。"""

import numpy as np
from PIL import Image, ImageFilter


def norm(box, size):
    """将像素框映射到当前图的 0–1000 坐标。"""
    w, h = size
    return [round(v * 1000 / (w if i % 2 == 0 else h)) for i, v in enumerate(box)]


def pixel_box(box, size):
    """将原页归一框转为绘图及评价的像素框。"""
    return [round(v * size[i % 2] / 1000) for i, v in enumerate(box)]


def horizontal_lines(gray, page_width, fine=False, *, min_ink_pixels=None):
    """提取较细的水平墨迹，可指定每段所需的最少墨迹像素。"""
    height, width = gray.shape
    lines = []
    minimum = min_ink_pixels if min_ink_pixels is not None else max(27, round(page_width * (.010 if fine else .018)))
    for y in range(height):
        xs = np.flatnonzero(gray[y] < 195)
        starts = np.r_[0, np.flatnonzero(np.diff(xs) > 3) + 1]
        for start, end in zip(starts, np.r_[starts[1:], len(xs)]):
            if end - start < minimum:
                continue
            left, right = int(xs[start]), int(xs[end - 1]) + 1
            length = right - left
            if (end - start) < length * .90:
                continue
            prior = next((r for r in reversed(lines[-16:]) if y - r[3] <= 1 and
                          min(right, r[2]) - max(left, r[0]) >= .83 * max(length, r[2] - r[0])), None)
            if prior:
                prior[:] = [min(left, prior[0]), prior[1], max(right, prior[2]), y + 1]
            else:
                lines.append([left, y, right, y + 1])
    return [line for line in lines if line[3] - line[1] <= max(5, width // 325)]


def closed_frames(gray, lines, unit):
    """从相对齐的横线及两侧竖边生成独立框候选。"""
    frames = []
    for i, (x, y, right, bottom) in enumerate(lines):
        if right - x < unit:
            continue
        for x2, y2, right2, bottom2 in lines[i + 1:]:
            height = y2 - y
            if height > unit * 11:
                break
            if height < unit * .8 or abs(x - x2) > 4 or abs(right - right2) > 4:
                continue
            left_edge = gray[bottom:y2, max(0, x - 3):x + 4]
            right_edge = gray[bottom:y2, right - 4:right + 3]
            if left_edge.size and right_edge.size and all((np.min(edge, axis=1) < 190).mean() >= .7
                                                         for edge in [left_edge, right_edge]):
                frames.append([x, y, right, bottom2])
                break
    return frames


def _supported_edges(ink, box):
    """在原始墨迹上分别检查四边。窄带允许边线轻微倾斜。"""
    x, y, r, b = box
    tile = ink[y:b, x:r]
    if not tile.size:
        return False
    for plane in (tile, tile.T):
        depth = min(max(1, plane.shape[0] // 4), max(4, min(24, round(plane.shape[1] * .025))))
        for edge in (plane[:depth], plane[::-1][:depth]):
            # 靠边也须有实线，防止把裁片内侧的相邻行误当成裁切处的边。
            if edge[:4].max(axis=0).mean() < .12 or edge.max(axis=0).mean() < .84:
                return False
    return True


def _frame_contours(cv2, mask, ink, minimum, *, repaired=False):
    """按连通边框组织内部空洞。共边区可分开，密集网格只补外框，逐格测量交给 cell。"""
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    groups = {}
    for i, contour in enumerate(contours):
        parent = int(hierarchy[0, i, 3])
        if parent < 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if min(w, h) >= minimum // 2 and cv2.contourArea(contour) >= .72 * w * h:
            groups.setdefault(parent, []).append([x, y, x + w, y + h])
    for parent, children in groups.items():
        x, y, w, h = cv2.boundingRect(contours[parent])
        outer = [x, y, x + w, y + h]
        # 同一框内密排的小格（表格、田字格、考号栏）不逐一转成 frame。
        dense = len(children) >= 6 and sum(min(r - a, b - t) <= minimum * 4
                                            for a, t, r, b in children) >= len(children) * .75
        # 经过较长距离补线的小孔可能来自相邻文字，补线只用于长边框。
        minimum_side = minimum * 1.5 if repaired else minimum
        for box in children:
            short = min(box[2] - box[0], box[3] - box[1])
            if short >= minimum_side and not (dense and short <= minimum * 4) and _supported_edges(ink, box):
                yield box, False
        # 补断线时相邻框可能被连在一起，不能把拼出的外轮廓当作新框。
        if (not repaired and min(w, h) >= minimum and cv2.contourArea(contours[parent]) >= .80 * w * h
                and _supported_edges(ink, outer)):
            yield outer, dense


def _same_frame(a, b):
    """合并边线内外缘和双线，保留有明显间距的嵌套框。"""
    tolerance = max(6, min(12, round(min(a[2] - a[0], a[3] - a[1]) * .05)))
    return all(abs(u - v) <= tolerance for u, v in zip(a, b))


def _frame_minimum(size):
    return max(32, min(52, round(min(size) * .03)))


def _page_border(box, size, region):
    """只排除原页四周的纸边，紧贴局部裁片的真框仍可测量。"""
    x, y, r, b = box
    return (x + region[0] <= 4 and y + region[1] <= 4 and
            r + region[0] >= size[0] - 4 and b + region[1] >= size[1] - 4)


def rectangular_frames(gray, legacy, size, region):
    """补充跨尺度框。尺度取自原页；返回局部像素，统一由 detect 平移。"""
    try:
        import cv2
    except ImportError:
        return legacy  # 单独运行 Skill、未安装 OpenCV 时保留原有线对检测。
    minimum = _frame_minimum(size)
    if min(gray.shape) < minimum:
        return legacy
    ink = (gray < 190).astype(np.uint8)
    closed = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8),
                              borderType=cv2.BORDER_REPLICATE)
    found = list(_frame_contours(cv2, closed, ink, minimum))
    del closed
    # 只沿长直线方向衔接断墨，避免把一行文字连成框边。
    strokes = np.zeros_like(ink)
    gap = minimum | 1
    for shape in ((1, gap), (gap, 1)):
        kernel = np.ones(shape, np.uint8)
        lines = cv2.morphologyEx(ink, cv2.MORPH_OPEN, kernel)
        strokes |= cv2.morphologyEx(lines, cv2.MORPH_CLOSE, kernel, borderType=cv2.BORDER_REPLICATE)
    grids = [box for box, dense in found if dense]
    for box, dense in _frame_contours(cv2, strokes, ink, minimum, repaired=True):
        if not any(area(intersection(box, grid)) >= .95 * area(box) for grid in grids):
            found.append((box, dense))
    # 线对法允许一段竖边缺墨。若同处已有四边完整的候选，剔除跨行或截断的弱框。
    strong = [box for box, _ in found]
    legacy = [box for box in legacy if _supported_edges(ink, box)
              or not any(iou(box, other) >= .3 for other in strong)]
    result = []
    for box in legacy + strong:
        x, y, r, b = box
        if _page_border(box, size, region):
            continue
        if any(_same_frame(box, other) for other in result):
            continue
        # 田字格中的浅色虚线有时会被线对法误配为半行框。
        if any(abs(x - left) <= 4 and abs(r - right) <= 4 and top - 4 <= y < b <= bottom + 4
               and b - y < .8 * (bottom - top) for left, top, right, bottom in grids):
            if any((gray[max(0, k - 2):k + 3, x:r] < 150).any(axis=0).mean() < .85 for k in (y, b - 1)):
                continue
        result.append(box)
    return result


def _has_frame_divider(cv2, ink, box, minimum):
    """断裂的分隔线可能让两块区域连通。只在两端接边、两侧各能成框时拦截。"""
    x, y, r, b = box
    tile = ink[y:b, x:r]
    for plane in (tile, tile.T):
        height, width = plane.shape
        # 沿线的法向容许轻微倾斜，不沿线补墨，避免把留有边距的书写线延长到框边。
        radius = max(2, min(8, round(width * .005)))
        bands = cv2.dilate(plane, np.ones((2 * radius + 1, 1), np.uint8))
        span = max(8, round(width * .02))
        rows = np.flatnonzero(bands[minimum:-minimum].mean(axis=1) >= .84) + minimum
        for row in rows:
            if min(bands[row, :span].mean(), bands[row, -span:].mean()) < .84:
                continue
            # 用原线实际占据的行收紧分界。直接拿搜索带的上下缘验框会错过细横线。
            band = plane[row - radius:row + radius + 1, span:-span]
            occupied = np.flatnonzero(band.mean(axis=1) >= .5 / len(band))
            if not len(occupied):
                continue
            top, bottom = row - radius + occupied[[0, -1]]
            if (_supported_edges(plane, [0, 0, width, bottom + 1]) and
                    _supported_edges(plane, [0, top, width, height])):
                return True
    return False


def repaired_large_frames(gray, size, region, existing):
    """按原页尺度补检断续大框，只追加经原始墨迹验证的独立闭合区域。"""
    minimum = _frame_minimum(size)
    # 沿用密排小格的尺度分界，避免对小题图和字格做强闭运算。
    if min(gray.shape) < 4 * minimum:
        return []
    try:
        import cv2
    except ImportError:
        return []
    ink = (gray < 190).astype(np.uint8)
    gap = max(5, min(15, round(min(size) * .006) | 1))
    closed = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((gap, gap), np.uint8),
                              borderType=cv2.BORDER_REPLICATE)
    added = []
    # repaired 只取轮廓内部的孔洞，不取相邻矩形连通后形成的总外框。
    for box, _ in _frame_contours(cv2, closed, ink, minimum, repaired=True):
        x, y, r, b = box
        if min(r - x, b - y) < 4 * minimum or _page_border(box, size, region):
            continue
        if any(_same_frame(box, other) for other in existing + added):
            continue
        if not _has_frame_divider(cv2, ink, box, minimum):
            added.append(box)
    return added


def bracket_candidates(gray, questions, region, size):
    """在模型识别的选择题区域找纵向反复出现的成对括号。"""
    hints = []
    for q in questions:
        if q["kind"] != "choice_space" or not q["box"]:
            continue
        x, y, right, bottom = pixel_box(q["box"], size)
        if region[0] <= (x + right) / 2 < region[2] and region[1] <= (y + bottom) / 2 < region[3]:
            hints.append([x - region[0], y - region[1], right - region[0], bottom - region[1]])
    if len(hints) < 2:
        return []
    width = gray.shape[1]
    height = gray.shape[0]
    origin_x = round(float(np.median([q[0] for q in hints])))
    top = max(0, min(q[1] for q in hints) - round(width * .025))
    bottom = min(height, max(q[3] for q in hints))
    unit = max(10, round(width * .016))
    bins = {}
    for x in range(max(0, origin_x - 2 * unit), min(width - 4, origin_x + 7 * unit), 3):
        ys = np.flatnonzero((gray[top:bottom, x:x + 4] < 185).any(axis=1)) + top
        runs = np.split(ys, np.flatnonzero(np.diff(ys) > 3) + 1)
        bins[x] = [round(float((r[0] + r[-1]) / 2)) for r in runs if unit * .41 <= len(r) <= unit * 1.16]
    pairs = []
    for left, left_ys in bins.items():
        if abs(left - origin_x) > unit * 1.6 or not left_ys:
            continue
        for right, right_ys in bins.items():
            if not unit * 1.2 <= right - left <= unit * 5.5:
                continue
            ys = [y for y in left_ys if any(abs(y - other) <= max(2, unit // 5) for other in right_ys)
                  and (gray[max(0, y - unit // 3):y + unit // 3 + 1, left + 6:right - 2] < 175).mean() < .055]
            if len(ys) >= 2:
                pairs.append((len(ys), -abs(left - origin_x), left, right, ys))
    if not pairs:
        return []
    _, _, left, right, ys = max(pairs)
    return [[max(0, left - 3), y - unit // 2, min(width, right + 5), y + unit // 2] for y in ys]


def proposals(image, crop, questions, region, fine=False, *, include_frames=True, extra_frames=None):
    """按可见印刷特征提供作答候选，编号与图像一一对应。"""
    gray = np.asarray(crop.convert("L"))
    height, width = gray.shape
    unit = max(12, round(width * .017))
    raw_gray = gray
    offsets = np.zeros(width, dtype=np.int32)
    if width >= 2300:
        gray, offsets = straighten_lines(gray)
    lines = horizontal_lines(gray, image.width, fine=fine)
    distinct_lines = [{"kind": "line", "box": [x, max(0, y - unit), right, min(height, bottom + 4)]}
                      for x, y, right, bottom in lines]
    frames = [{"kind": "frame", "box": box} for box in closed_frames(gray, lines, unit)] if include_frames else []
    for item in distinct_lines + frames:
        left, top, right, bottom = item["box"]
        low, high = sorted([int(offsets[left]), int(offsets[right - 1])])
        item["box"] = [left, max(0, top + low), right, min(height, bottom + high)]
    if include_frames:
        boxes = rectangular_frames(raw_gray, [item["box"] for item in frames], image.size, region)
        frames = [{"kind": "frame", "box": box} for box in boxes]
        if extra_frames is not None:
            extra_frames.extend(repaired_large_frames(raw_gray, image.size, region, boxes))
    braces = [{"kind": "brackets", "box": box} for box in bracket_candidates(raw_gray, questions, region, image.size)]
    return sorted(distinct_lines + frames + braces, key=lambda row: (row["box"][3] // 5, row["box"][0]))


def straighten_lines(gray):
    """在不改变原图的前提下，校正高分辨率扫描中的轻微水平倾斜。"""
    height, width = gray.shape
    scale = max(3, width // 780)
    thin = gray[::scale, ::scale] < 135
    sample_h, sample_w = thin.shape
    y, x = np.nonzero(thin)
    scores = []
    for slope in (0, -.0015, .0015, -.003, .003, -.0045, .0045, -.006, .006, -.009, .009):
        corrected = np.clip(y - np.rint((x - sample_w / 2) * slope).astype(int), 1, sample_h - 2)
        counts = np.bincount(corrected, minlength=sample_h)
        scores.append((float(np.square(counts[2:-2]).sum()), slope))
    _, slope = max(scores, key=lambda result: result[0])
    offsets = np.rint((np.arange(width) - width / 2) * slope).astype(np.int32)
    if not slope:
        return gray, offsets
    rows = np.clip(np.arange(height, dtype=np.int32)[:, None] + offsets, 0, height - 1)
    return np.take_along_axis(gray, rows, axis=0), offsets


def components(ink, expected_height):
    """在小窗里找细而弯的括号轮廓及其开口方向。"""
    height, width = ink.shape
    unvisited = set(map(int, np.flatnonzero(ink)))
    result = []
    while unvisited:
        first = unvisited.pop()
        group = [first]
        for pos in group:
            y, x = divmod(pos, width)
            for yy in range(max(0, y - 1), min(height, y + 2)):
                for xx in range(max(0, x - 1), min(width, x + 2)):
                    other = yy * width + xx
                    if other in unvisited:
                        unvisited.remove(other)
                        group.append(other)
        if len(group) < 5:
            continue
        ys, xs = np.divmod(np.array(group), width)
        left, top, right, bottom = min(xs), min(ys), max(xs) + 1, max(ys) + 1
        w, h = right - left, bottom - top
        if not expected_height * .44 <= h <= expected_height * 1.55 or not .12 <= w / h <= .66:
            continue
        mid = xs[(ys >= top + .33 * h) & (ys < top + .67 * h)]
        tips = xs[(ys < top + .26 * h) | (ys >= top + .74 * h)]
        if not len(mid) or not len(tips):
            continue
        bend = float(np.mean(tips) - np.mean(mid))
        if abs(bend) >= max(.42, w * .12):
            result.append(([int(left), int(top), int(right), int(bottom)], 1 if bend > 0 else -1))
    return result


def printed_rows(gray):
    """检测成行墨迹；此处并不判断该行是题干、选项还是作答位置。"""
    height, width = gray.shape
    ink = gray < 160
    ys = np.flatnonzero((ink.sum(axis=1) >= 4))
    rows = []
    for band in np.split(ys, np.flatnonzero(np.diff(ys) > 5) + 1):
        if len(band) < 3:
            continue
        y, b = int(band[0]), int(band[-1]) + 1
        xs = np.flatnonzero(ink[y:b].any(axis=0))
        if len(xs) and xs[-1] - xs[0] > width * .045:
            rows.append([int(xs[0]), y, int(xs[-1]) + 1, b])
    return rows


def parenthesis_pairs(gray, top, bottom):
    """在题干附近枚举真实的成对括号，排除中间有印刷字的组合。"""
    ink = gray[top:bottom] < 172
    unit = max(12, round(gray.shape[1] * .016))
    marks = components(ink, unit)
    for a, direction in marks:
        if direction != 1:
            continue
        for b, other in marks:
            if other != -1 or not unit * .45 <= b[0] - a[2] <= unit * 3.2:
                continue
            if abs((a[1] + a[3]) - (b[1] + b[3])) > unit * .55:
                continue
            y, low = min(a[1], b[1]), max(a[3], b[3])
            if ink[y:low, a[2]:b[0]].mean() < .10:
                yield [a[0], y + top, b[2], low + top]


def printed_parenthesis_pairs(gray, image_size, *, font_height=None):
    """按印刷笔画枚举同一行的括号对，允许内部有文字，输出行号和原尺寸局部框。"""
    height_hint = font_height or max(12, round(min(image_size) * .021))
    marks = sorted(components(gray < 175, height_hint), key=lambda mark: mark[0][0])
    pairs = []
    for index, (left, direction) in enumerate(marks):
        if direction != 1:
            continue
        height = left[3] - left[1]
        width = left[2] - left[0]
        middle = (left[1] + left[3]) / 2
        scores = []
        for other_index in range(index + 1, len(marks)):
            right, closing = marks[other_index]
            gap = right[0] - left[2]
            if gap > 11 * height:
                break
            right_height = right[3] - right[1]
            offset = abs((right[1] + right[3]) / 2 - middle)
            if offset > min(height, right_height) * .30 or right_height < height * .65 or right_height > height * 1.5:
                continue
            # 遇到同行下一组的左括号，当前组不应跨过去配对。
            if closing == 1:
                break
            if gap < height * .16:
                continue
            width_change = abs(right[2] - right[0] - width)
            score = abs(right_height - height) + width_change + offset + gap / height * .2
            scores.append((score, right))
        if scores:
            _, right = min(scores)
            pairs.append(([left[0], min(left[1], right[1]), right[2], max(left[3], right[3])], left, right))

    rows = []
    from collections import Counter
    right_counts = Counter(tuple(right) for _, _, right in pairs)
    for box, left, right in sorted(pairs, key=lambda item: (item[0][1] + item[0][3], item[0][0])):
        center = (box[1] + box[3]) / 2
        if not rows or center - rows[-1][0] > (box[3] - box[1]) * .5:
            rows.append((center, []))
        rows[-1][1].append((box, left, right))
    for row, (_, boxes) in enumerate(rows, 1):
        for span, (box, left, right) in enumerate(sorted(boxes), 1):
            yield {"kind": "printed_brackets", "row": row, "span": span, "box": box,
                   "left_mark": left, "right_mark": right,
                   "pair_conflict": right_counts[tuple(right)] > 1}


def grid_axes(image):
    """返回在同一裁片中贯穿大半张表的水平和垂直网格线。"""
    ink = np.asarray(image.convert("L")) < 155
    axes = []
    for axis in (0, 1):
        strong = np.flatnonzero(ink.sum(axis=axis) >= ink.shape[axis] * .53)
        axes.append([int(round(np.median(run))) for run in np.split(strong, np.flatnonzero(np.diff(strong) > 2) + 1)
                     if len(run)])
    return axes


def normalize_light(image):
    """通过低频纸张背景抑制渐变阴影，保持每个像素的原图位置。"""
    gray = image.convert("L")
    raw = np.asarray(gray, dtype=np.float32)
    paper = np.asarray(gray.filter(ImageFilter.GaussianBlur(max(24, image.width / 24))), dtype=np.float32)
    enhanced = np.clip(248 - np.maximum(0, paper - raw) * 2.45, 0, 255).astype(np.uint8)
    return Image.fromarray(enhanced).convert("RGB")


def line_candidates(image, horizontal_lines, *, short=False, font_height=None):
    """合并倾斜线的墨迹，短线模式额外衔接间隔很小的断段并保留短线。"""
    gray = np.asarray(normalize_light(image).convert("L"))
    if short:
        fragments = horizontal_lines(gray, image.width, fine=True, min_ink_pixels=(max(5, min(16, round(font_height * .4))) if font_height else 16))
    else:
        fragments = horizontal_lines(gray, image.width, fine=True)
    active, finished = [], []
    for x, y, r, b in fragments:
        recent = []
        for track in active:
            if y - track[3] > 2:
                finished.append(track)
            else:
                recent.append(track)
        active = recent
        cluster = [track for track in active if min(track[2], r) - max(x, track[0]) >= 12]
        if cluster:
            active = [track for track in active if track not in cluster]
            x = min(x, *(track[0] for track in cluster))
            r = max(r, *(track[2] for track in cluster))
            y = min(y, *(track[1] for track in cluster))
            b = max(b, *(track[3] for track in cluster))
        active.append([x, y, r, b])
    finished.extend(active)
    if short:
        return short_spans(finished, image.width, min_length=(max(8, min(30, round(font_height * .75))) if font_height else 30))
    return [row for row in sorted(finished, key=lambda box: (box[1], box[0]))
            if row[2] - row[0] >= image.width * .055 and row[3] - row[1] <= image.height * .017]


def short_spans(tracks, crop_width, *, min_length=30):
    """用行高差和两端距离衔接短断线，保留独立且足够长的扁平候选。"""
    max_gap = max(5, min(16, round(crop_width * .015)))
    spans = []
    for x, top, right, bottom in sorted(tracks):
        # 只连接左右相邻的片段。水平范围重合的上下两条线不能合成一条。
        matches = [box for box in spans if 0 <= x - box[2] <= max_gap
                   and abs(top + bottom - box[1] - box[3]) <= 6
                   and max(bottom, box[3]) - min(top, box[1]) <= 10]
        if matches:
            last = max(matches, key=lambda box: box[2])
            last[:] = [last[0], min(top, last[1]), right, max(bottom, last[3])]
        else:
            spans.append([x, top, right, bottom])
    # 相对线长限制允许局部裁片里的斜线，同时剔除近方形的文字墨迹。
    return [box for box in sorted(spans, key=lambda box: (box[1], box[0]))
            if box[2] - box[0] >= max(min_length, (box[3] - box[1]) * 10)]


def tilted_candidates(image, *, font_height=None):
    """Optional local straight-line evidence, not a semantic slot detector.

    Hough finds angled lines; support is measured against original dark pixels.
    """
    try:
        import cv2
    except ImportError as exc:
        raise ValueError('tilted_line 需要可选依赖 opencv-python-headless；可继续使用 curved_ink 或原图') from exc
    gray=np.asarray(normalize_light(image).convert('L'))
    h,w=gray.shape
    if min(h,w)<8: return []
    unit=font_height or max(8,min(48,round(h*.10)))
    dark=(gray<195).astype(np.uint8)
    min_len=max(24,round(w*.30),unit*2)
    if min_len>=w: return []
    lines=cv2.HoughLinesP(dark*255,1,np.pi/360,threshold=max(15,min_len//3),minLineLength=min_len,maxLineGap=max(4,min(24,unit)))
    if lines is None: return []
    out=[]
    for x,y,r,b in lines[:,0].tolist():
        if r<x: x,y,r,b=r,b,x,y
        length=r-x
        if length<min_len or abs(b-y)>length*.18: continue
        # Evaluate along the segment (a narrow band allows line thickness / rasterization).
        xs=np.arange(x,r+1); ys=np.rint(y+(b-y)*(xs-x)/length).astype(int)
        covered=np.zeros(len(xs),dtype=bool)
        for offset in range(-2,3): covered |= dark[np.clip(ys+offset,0,h-1),xs]>0
        support=float(covered.mean())
        if support<.78: continue
        box=[x,max(0,min(y,b)-2),r+1,min(h,max(y,b)+3)]
        # Collapse near-identical Hough detections, not neighboring parallel lines.
        slope=(b-y)/length; intercept=y-slope*x
        if any(abs(slope-v['slope'])<.015 and abs(intercept-v['intercept'])<=max(3,unit*.15) and min(r,v['end'][0])-max(x,v['start'][0])>=.65*min(length,v['end'][0]-v['start'][0]) for v in out): continue
        poly=[[x,max(0,y-unit)],[r,min(h,max(0,b-unit))],[r,min(h-1,b+2)],[x,min(h-1,y+2)]]
        out.append({'box':box,'kind':'tilted_line','start':[x,y],'end':[r,b],'slope':slope,'intercept':intercept,
                    'support':round(support,3),'writing_polygon':poly,'estimated_font_height':unit,
                    'suggested_answer_bbox':[min(p[0] for p in poly),min(p[1] for p in poly),max(p[0] for p in poly)+1,min(h,max(p[1] for p in poly)+1)]})
    return sorted(out,key=lambda v:(v['box'][1],v['box'][0]))


def area(b):
    """计算像素框的面积。"""
    return max(0,b[2]-b[0])*max(0,b[3]-b[1])


def intersection(a,b):
    """计算两个像素框的相交坐标。"""
    return [max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3])]


def iou(a,b):
    """计算两个像素框的交并比。"""
    i=area(intersection(a,b)); return i/max(1,area(a)+area(b)-i)
