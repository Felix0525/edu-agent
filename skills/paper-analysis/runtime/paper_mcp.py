"""Reset 宿主的 stdio MCP 取证桥，复用 Skill 的原图、OCR 和检测工具。"""
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
from collections import OrderedDict
from dataclasses import dataclass
from uuid import uuid4

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
IMAGE_MODES = {"enum": ["original", "marked", "both", "none"]}


def array(items):
    """构造 MCP 数组字段的 Schema。"""
    return {"type": "array", "items": items}


def review_record(fields):
    """构造所有字段必填的复核记录 Schema。"""
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


REGION = {"properties": {"mode": {"enum": ["view", "detect", "compare", "evidence"]},
          "input_image_index": INTEGER, "region": {**array(INTEGER), "minItems": 4, "maxItems": 4},
          "grid_step": INTEGER, "font_height": INTEGER}}
TOOLS = {"evidence": ("查看证据", {"ids": array(STRING), "images": IMAGE_MODES,
                      "max_images": INTEGER, "view_region": array(INTEGER)}, ("ids",))}


@dataclass
class GeometryBatch:
    """几何批次的工作区和本次输出路径，沿用 CLI 渲染参数。"""
    workspace: Path
    output_dir: Path
    sheet_max_side: int = 0


def publish_evidence(payload,workspace):
    """发布模型可读的证据，剔除原始 MinerU 响应链接。"""
    from tools import paper
    folder=workspace/"public-evidence"
    copies={}

    def replace_link(raw):
        if not isinstance(raw,str) or not raw.lower().endswith(".json"):
            return raw
        path=Path(raw)
        if not path.is_absolute():return raw
        path=path.resolve()
        if not path.is_relative_to(workspace) or not path.is_file():return raw
        if path.is_relative_to(folder):return raw
        if path in copies:return copies[path]
        data=path.read_bytes()
        digest=sha256(str(path).encode("utf-8")+b"\0"+data).hexdigest()[:24]
        target=folder/f"{digest}-{path.name}"
        copies[path]=str(target)
        if not target.exists():
            folder.mkdir(exist_ok=True)
            paper.save_new(target,walk(json.loads(data)))
        return str(target)

    def walk(value):
        if isinstance(value,list):return [walk(child) for child in value]
        if not isinstance(value,dict):return value
        out={}
        for key,child in value.items():
            if key=="raw_middle_json":continue
            if key in {"details","manifest","evidence","path","inputs"}:
                child=replace_link(child)
            out[key]=walk(child)
        return out

    return walk(payload)


class PaperTools:
    """将已校验的 MCP 请求交给本轮 Skill，并返回对应证据。"""

    def __init__(self, skill, run, flags):
        self.skill = Path(skill).resolve(strict=True)
        self.run = Path(run).resolve(strict=True)
        self.source = self.file("input")
        self.workspace = self.file("work")
        self.workspace.mkdir(exist_ok=True)
        self.prepared = {}
        self.ocr_paths = []
        self.ocr_tables = {}
        self.yolo_indexes = {}
        self.geometry_views = OrderedDict()

    def file(self, value):
        """解析仅属于本轮运行目录的路径，防止通过链接越界。"""
        path = (self.run / value).resolve()
        if not path.is_relative_to(self.run):
            raise ValueError("路径必须位于本轮运行目录中")
        return path

    def run_cli(self, command, *flags):
        """通过固定参数调用 Skill CLI，失败时保留 stderr 并返回工具错误。"""
        process = subprocess.run([sys.executable, "-B", str(self.skill / "tools/paper.py"),
                                  "--source", str(self.source), "--workspace", str(self.workspace),
                                  command, *flags], capture_output=True, encoding="utf8", timeout=375)
        if process.returncode:
            raise ValueError(process.stderr.strip()[-4000:] or f"{command} 运行失败")
        return json.loads(process.stdout)

    def prepare(self, input_image_indices=None):
        """采集尚未取证的原图，按页复用 OCR、YOLO 与服务状态；返回原图路径和尺寸。"""
        from tools import paper

        selected = list(self.v4.sizes) if input_image_indices is None else input_image_indices
        if (not isinstance(selected, list) or not selected
                or any(type(index) is not int or index not in self.v4.sizes for index in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError("input_image_indices 须使用本轮不重复的原图索引")
        missing = [index for index in selected if index not in self.prepared]
        if missing:
            result = self.run_cli("prepare", "--input-image-indices", *map(str, missing))
            ocr = {row["input_image_index"]: row for row in result.get("ocr", {}).get("input_images", [])}
            yolo = result.get("yolo", {"status": "not_configured"})
            indexes = {row["input_image_index"]: row for row in yolo.get("image_evidence", [])}
            registry = self.v4.regions() if indexes else {}
            new_paths = [self.file(row["evidence"]) for row in ocr.values() if row.get("evidence")]
            paths = list(dict.fromkeys([*self.ocr_paths, *new_paths]))
            if new_paths:
                self.v4.ocr_lines = paper.load_ocr_lines(paths, self.workspace, self.v4.sizes,
                                                         table_blocks=self.ocr_tables)
                self.ocr_paths = paths
            for page in result["input_images"]:
                index = page["input_image_index"]
                ocr_page = ocr.get(index, {"status": result["ocr"].get("status", "unavailable")})
                ocr_page.pop("raw_middle_json", None)
                ocr_page["compact_lines"] = [{k: line[k] for k in ("id", "text", "bbox")}
                                             for line in self.v4.ocr_lines.get(index, {}).values()
                                             if not line["id"].startswith("X")]
                ocr_page["compact_tables"] = [{k: v for k, v in table.items()
                                               if k in {"id", "bbox", "text", "rows"}}
                                              for table in self.ocr_tables.get(index, [])]
                categories = [row for row in yolo.get("input_images", []) if row["input_image_index"] == index]
                failed = sum(row["status"] == "unavailable" for row in categories)
                if categories:
                    status = "unavailable" if failed == len(categories) else "partial" if failed else "available"
                else:
                    status = yolo["status"]
                detected = {"status": status, "categories": categories}
                if index in indexes:
                    eid = indexes[index]["evidence_id"]
                    self.yolo_indexes[index] = eid
                    detected.update(evidence_id=eid, candidates=[
                        {k: c[k] for k in ("id", "kind", "bbox")} for c in registry[eid]["candidates"]
                    ])
                elif yolo.get("error"):
                    detected["error"] = yolo["error"]
                original = self.file(self.source / "image" / self.v4.source_id[index - 1]["name"])
                self.prepared[index] = {**page, "original_image": str(original), "ocr": ocr_page, "yolo": detected}
        return self.reply({"status": "collected", "input_images": [self.prepared[index] for index in selected]})

    def attach_regions(self, result, rows, mode, limit):
        """按题区选择原图和叠图，保留未附载路径供后续引用。"""
        if mode not in IMAGE_MODES["enum"] or type(limit) is not int or not 0 <= limit <= 8:
            raise ValueError("无效的附件类型或数量")
        if mode == "both" and all(row.get("marked_view") for row in rows):
            views = [(row, key) for key in ("marked_view", "original_view") for row in rows]
        else:
            keys = {"original": ["original_view"], "marked": ["marked_view"],
                    "both": ["original_view", "marked_view"], "none": []}
            views = [(row, key) for row in rows for key in keys[mode]]
        budget = int(os.environ.get("PAPER_MCP_IMAGE_BYTES", "6000000"))
        images, attached, omitted, items = [], [], [], []
        for row, key in views:
            value = row.get(key)
            if not value:
                continue
            path = self.file(value)
            size = path.stat().st_size
            if len(images) >= limit or size > budget:
                omitted.append(value)
                continue
            budget -= size
            attached.append(value)
            items.append({"evidence_id": row.get("evidence_id"), "input_image_index": row["input_image_index"],
                          "region": row["region"], "path": value, "kind": key.removesuffix("_view")})
            images.append({"type": "image", "mimeType": "image/png", "data": base64.b64encode(path.read_bytes()).decode()})
        result.update(attached_images=attached, unattached_images=omitted, attachment_items=items)
        return self.reply(result, images)

    def joint_views(self, args):
        """在本地裁图并读取本轮已加载的 OCR、YOLO，分别返回辅助证据状态。"""
        from tools import evidence_v43
        result = evidence_v43.views(self.v4, args["plan"], self.workspace / "v43-views",
                                    self.v4.ocr_lines, self.ocr_tables, yolo_indexes=self.yolo_indexes)
        for region in result["regions"]:
            collected = self.prepared.get(region["input_image_index"], {})
            region["source_status"] = {source: collected.get(source, {}).get("status", "not_collected")
                                       for source in ("ocr", "yolo")}
        return self.attach_regions(result, result["regions"], args.get("images", "both"), args.get("max_images", 4))

    def geometry_view(self, args, *, comparison=None):
        """在宿主内生成或复用测量图和叠图，共用 CLI 的绘图函数。"""
        from tools import evidence_registry, paper

        plan = args["plan"]
        pages = sorted({row["input_image_index"] for row in plan})
        boxes = {str(index): comparison[1][index] for index in pages} if comparison else None
        overlay_digest = paper.sha256(evidence_registry.canonical(boxes)).hexdigest() if comparison else None
        inputs = tuple(str(path) for path in self.ocr_paths)
        key = paper.sha256(evidence_registry.canonical([plan, boxes, inputs])).hexdigest()
        cached = self.geometry_views.get(key)
        if cached is not None:
            result, regions = cached
            if not all(Path(path).is_file() for path in result["images"]):
                cached = None
        if cached is None:
            folder = self.workspace / f"inspect-{uuid4().hex[:12]}"
            folder.mkdir()
            options = GeometryBatch(self.workspace, folder / "out")
            result = paper.batch_views(
                options, self.v4.images, plan, inline=any(row["mode"] == "detect" for row in plan),
                comparison=(overlay_digest, comparison[1]) if comparison else None,
                ocr_data=(self.v4.ocr_lines, self.ocr_tables) if self.ocr_paths else None,
            )
            regions = paper.read(self.file(result["manifest"]))["regions"]
            details = folder / "result.json"
            paper.save_new(details, result)
            result["details"] = str(details)
            self.geometry_views[key] = result, regions
        self.geometry_views.move_to_end(key)
        if len(self.geometry_views) > 64:
            self.geometry_views.popitem(last=False)
        # 图像可复用，草稿摘要仍按当前内容返回。
        public_regions = [{key: value for key, value in row.items() if key != "candidates"} for row in regions]
        if comparison:
            for row in public_regions:
                row["digest"] = comparison[0]
        return self.attach_regions({**result, "regions": public_regions, "image_cache_hit": cached is not None},
                                   regions, args.get("images", "both"), args.get("max_images", 4))


def serve(tools, specs):
    """通过 JSON-RPC stdio 提供工具，单次工具异常不结束连接。"""
    sys.stdin.reconfigure(encoding="utf8")
    sys.stdout.reconfigure(encoding="utf8")
    descriptors = [{"name": name, "description": desc, "inputSchema": {
                    "type": "object", "properties": fields, "required": list(required),
                    "additionalProperties": False}} for name, (desc, fields, required) in specs.items()]
    for line in sys.stdin:
        message = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or "id" not in message:
                continue
            method = message.get("method")
            params = message.get("params") or {}
            if method == "initialize":
                value = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                         "serverInfo": {"name": "paper", "version": "7"}}
            elif method == "tools/list":
                value = {"tools": descriptors}
            elif method == "tools/call":
                try:
                    value = tools.call(params["name"], params.get("arguments", {}))
                except Exception as exc:
                    if not isinstance(exc, (ValueError, KeyError, TypeError, OSError)):
                        traceback.print_exc(file=sys.stderr)
                    value = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            elif method == "ping":
                value = {}
            else:
                raise NotImplementedError(method)
            response = {"id": message["id"], "result": value}
        except (ValueError, TypeError, AttributeError, NotImplementedError) as exc:
            response = {"id": message.get("id") if isinstance(message, dict) else None,
                        "error": {"code": -32601 if isinstance(exc, NotImplementedError) else -32600,
                                  "message": str(exc)}}
        print(json.dumps({"jsonrpc": "2.0", **response}, ensure_ascii=False), flush=True)
