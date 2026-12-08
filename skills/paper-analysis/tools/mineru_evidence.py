"""从可选的 MinerU 接口取得原图像素坐标下的印刷文字证据。"""

from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPException
from io import BytesIO
import json
from math import ceil, floor, isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


def endpoint_url(address):
    """接受宿主指定的服务地址或完整 file_parse 地址，保持部署配置在技能外。"""
    endpoint = urlsplit(address)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.query or endpoint.fragment):
        raise ValueError("MinerU 地址须为 HTTP(S) 服务地址或完整 /file_parse 地址")
    base = address.rstrip("/")
    return base if endpoint.path.rstrip("/").endswith("/file_parse") else base + "/file_parse"


def fetch_page(endpoint, index, image, timeout):
    """每个 HTTP 请求只提交一张图，文件名保留原图序号。"""
    boundary = uuid4().hex
    fields = {"backend": "pipeline", "parse_method": "ocr", "return_middle_json": "true", "return_md": "false"}
    with BytesIO() as body:
        for name, value in fields.items():
            body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        body.write((f'--{boundary}\r\nContent-Disposition: form-data; name="files"; '
                    f'filename="page-{index}.png"\r\nContent-Type: image/png\r\n\r\n').encode())
        image.save(body, "PNG")
        body.write(f"\r\n--{boundary}--\r\n".encode())
        request = Request(endpoint, data=body.getvalue(),
                          headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
            if response.status == 202:
                raise ValueError("MinerU 只接受了任务，尚未返回解析结果")
    except HTTPError as exc:
        exc.close()
        raise ValueError(f"MinerU 返回 HTTP {exc.code}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), dict):
        raise ValueError("MinerU 响应缺少解析结果")
    return payload.get("version"), payload["results"]


def original_bbox(box, page_size, image_size):
    """将有效的 MinerU 页内坐标换算为方向已统一的原图像素框。"""
    if (not isinstance(box, list) or len(box) != 4
            or any(type(value) not in (int, float) or not isfinite(value) for value in box)
            or not (0 <= box[0] < box[2] <= page_size[0] and 0 <= box[1] < box[3] <= page_size[1])):
        return None
    sx, sy = (image_size[i] / page_size[i] for i in range(2))
    return [floor(box[0] * sx), floor(box[1] * sy),
            min(image_size[0], ceil(box[2] * sx)), min(image_size[1], ceil(box[3] * sy))]


class TableText(HTMLParser):
    """把表格单元格转换为普通文本，保留印刷行顺序并忽略脚本样式。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if self.hidden:
            return
        if tag == "tr":
            self.row = []
        if tag in {"td", "th"} and self.row is not None:
            self.cell = []
        if tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if self.hidden:
            return
        if tag in {"td", "th"} and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        if tag == "tr" and self.row is not None:
            if any(self.row):
                self.rows.append(self.row)
            self.row = self.cell = None

    def handle_data(self, data):
        if self.cell is not None and not self.hidden:
            self.cell.append(data)


def page_evidence(entry, index, image_size, version):
    """保留 MinerU 行序、文本、原图框和丢失坐标提示，供模型核对卷面。"""
    middle = entry["middle_json"]
    middle = json.loads(middle) if isinstance(middle, str) else middle
    pages = middle["pdf_info"]
    if len(pages) != 1 or pages[0]["page_idx"] != 0:
        raise ValueError("单图请求应对应一页 MinerU 结果")
    page = pages[0]
    size = page["page_size"]
    if len(size) != 2 or any(type(value) not in (int, float) or not isfinite(value) or value <= 0 for value in size):
        raise ValueError("MinerU 页尺寸无效")
    source_ratio = size[0] * image_size[1]
    target_ratio = size[1] * image_size[0]
    # 容许服务端取整，但不把明显转向或变形的页面强行映射到原图。
    if abs(source_ratio - target_ratio) > max(max(image_size) * 2, target_ratio * .02):
        raise ValueError("MinerU 页尺寸比例与原图不符，需检查方向或缩放")
    lines, blocks, line_details, supplemental, tables = [], [], [], [], []
    skipped = 0
    # Preserve primary reading order and old compact line representation.
    primary = "para_blocks" if page.get("para_blocks") else "preproc_blocks"
    sources = [primary] + [key for key in ("preproc_blocks", "para_blocks", "discarded_blocks") if key != primary]
    seen = set()
    seen_tables = set()

    def visit(block, source, parent=None):
        nonlocal skipped
        if not isinstance(block, dict):
            return
        bid = f"B{len(blocks) + 1}"
        blocks.append({"id": bid, "parent_id": parent, "source": source,
                       "type": block.get("type"), "bbox": original_bbox(block.get("bbox"), size, image_size)})
        for line in block.get("lines", []) or []:
            if not isinstance(line, dict):
                continue
            spans = [span for span in line.get("spans", []) or [] if isinstance(span, dict)]
            for span in spans:
                html = span.get("html")
                if not isinstance(html, str) or len(html) > 262_144 or "<table" not in html.lower():
                    continue
                box = (original_bbox(span.get("bbox"), size, image_size)
                       or original_bbox(block.get("bbox"), size, image_size))
                parser = TableText()
                parser.feed(html)
                parser.close()
                key = (tuple(box or ()), tuple(map(tuple, parser.rows)))
                if parser.rows and key not in seen_tables:
                    seen_tables.add(key)
                    tables.append({"id": f"T{len(tables) + 1}", "block_id": bid, "source": source,
                                   "bbox": box, "rows": parser.rows})
            text = "".join(span["content"] for span in spans if isinstance(span.get("content"), str)).strip()
            if not text:
                continue
            box = original_bbox(line.get("bbox"), size, image_size)
            if box is None:
                skipped += 1
                continue
            key = (tuple(box), text)
            if key in seen:
                continue
            seen.add(key)
            # Supplemental observations are separate: never silently merge discarded text into the stem.
            target = lines if source == primary else supplemental
            prefix = "L" if source == primary else "X"
            lid = f"{prefix}{len(target) + 1}"
            target.append({"id": lid, "bbox": box, "text": text})
            line_details.append({"id": lid, "block_id": bid, "source": source,
                                 "spans": [{"id": f"{lid}:S{i}", "type": sp.get("type"),
                                            "text": sp.get("content"),
                                            "bbox": original_bbox(sp.get("bbox"), size, image_size)}
                                           for i, sp in enumerate(spans, 1)]})
        # MinerU nested block trees (e.g. image/table captions).
        for key in ("blocks", "children", "sub_blocks"):
            for child in block.get(key, []) or []:
                visit(child, source, bid)

    for source in sources:
        for block in page.get(source, []) or []:
            visit(block, source)
    return {"schema_version": 3, "input_image_index": index, "image_size": list(image_size), "mineru_page_size": size,
            "mineru_version": version, "skipped_lines": skipped, "lines": lines,
            "supplemental_lines": supplemental, "blocks": blocks, "line_details": line_details, "table_blocks": tables}


def collect(endpoint, workspace, images, timeout, workers=1):
    """各图分别请求，保留成功页和零行缓存；一页失败时继续处理其他页。"""
    # 调用方先用输入清单校验图片内容；额外按端点隔离不同服务的证据。
    directory = workspace / "mineru" / sha256(endpoint.encode()).hexdigest()[:16] / "v3"
    directory.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((workspace / "inputs.json").read_text(encoding="utf-8-sig"))
    rows, errors = {}, {}

    def one(index, image):
        path = directory / f"page-{index}.json"
        raw_path = directory / f"page-{index}.middle.json"
        if path.is_file():
            evidence = json.loads(path.read_text(encoding="utf-8"))
            return index, (path, evidence, True), None, 0
        try:
            version, entries = fetch_page(endpoint, index, image, timeout)
            entry = entries[f"page-{index}"]
            middle = entry["middle_json"]
            save_evidence(raw_path, json.loads(middle) if isinstance(middle, str) else middle)
            evidence = page_evidence(entry, index, image.size, version)
            evidence["image_sha256"] = manifest[index - 1]["sha256"]
            save_evidence(path, evidence)
            return index, (path, evidence, False), None, 1
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return index, None, f"第 {index} 图 MinerU 取证失败：{exc}", 1

    if workers > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(workers, len(images) or 1)) as pool:
            results = list(pool.map(lambda pair: one(*pair), images.items()))
    else:
        results = [one(index, image) for index, image in images.items()]
    requests = 0
    for index, row, error, count in results:
        requests += count
        if error is not None:
            errors[index] = error
        else:
            rows[index] = row
    return rows, errors, requests


def save_evidence(path, evidence):
    """以多行 JSON 原子写入 OCR 证据，兼容宿主按文件行截断的读取方式。"""
    pending = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    staged = Path(pending.name)
    try:
        with pending:
            json.dump(evidence, pending, ensure_ascii=False, indent=2)
            pending.write("\n")
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
