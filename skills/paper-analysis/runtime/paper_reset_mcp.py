"""Agent Reset 的取证、草稿修订、校验和正式导出接口。"""
import argparse
import base64
from contextlib import ExitStack
import importlib
from io import BytesIO
import json
from math import isfinite, sqrt
import os
from pathlib import Path
import sys
from time import perf_counter
from uuid import uuid4

from answer_sources import POSITION_TYPES, SOURCE_STATUSES, source_records
from paper_mcp import PaperTools, REGION, STRING, INTEGER, array, publish_evidence, review_record, serve


ANSWER=review_record({"question_id":INTEGER,"answer_index":INTEGER})
ANSWER_EVIDENCE=review_record({**ANSWER["properties"],"evidence":STRING})
IMAGE_REVIEW={"type":"object","properties":{"input_image_index":INTEGER,"coverage_evidence":STRING,
             "evidence_ids":array(STRING)},"required":["input_image_index","coverage_evidence"],"additionalProperties":False}
REVIEW={"type":"object","properties":{
    "input_images":array(IMAGE_REVIEW),"no_answer_area":array(ANSWER_EVIDENCE),
    "shared_areas":array(review_record({"answers":array(ANSWER),"evidence":STRING})),
    "input_limitations":{
        **array(review_record({"scope":STRING,"missing":STRING,"evidence":STRING,
                               "input_image_indices":{**array(INTEGER),"minItems":1,"uniqueItems":True}})),
        "description":"模型已复核确认的输入缺失。记录受影响范围、缺少的内容、核查依据和涉及的原图索引。合法记录允许导出。"
    },
    "unresolved":{
        **array(review_record({"path":STRING,"reason":STRING})),
        "description":"存在未完成核查或需修正的问题时填写。已确认的输入缺失使用 input_limitations。"
    },
    "missing_answer_evidence":array(ANSWER_EVIDENCE),
},"required":["input_images"],"additionalProperties":False}
IMAGE_REGION={"type":"object","properties":REGION["properties"],
              "required":["mode","input_image_index"],"additionalProperties":False}
PLAN={"plan":array(IMAGE_REGION),"images":{"enum":["original","marked","both","none"]},
      "max_images":{"type":"integer","minimum":0,"maximum":8}}


BBOX = {**array(INTEGER), "minItems": 4, "maxItems": 4}
INPUT_INDEX = {**INTEGER, "minimum": 1}
REGION_FIELDS = {"input_image_index": INPUT_INDEX, "region": BBOX}
ATTACHMENTS = {key: PLAN[key] for key in ("images", "max_images")}
MAX_IMAGE_ZOOM = 6
ZOOM = {"type": "number", "minimum": 1, "maximum": MAX_IMAGE_ZOOM}


def view_size(region, zoom):
    """限制原图和参考图局部放大的比例及像素开销。"""
    if type(zoom) not in (int, float) or not 1 <= zoom <= MAX_IMAGE_ZOOM or not isfinite(zoom):
        raise ValueError(f"zoom 须为 1–{MAX_IMAGE_ZOOM}，省略时保持原像素尺度")
    width, height = region[2] - region[0], region[3] - region[1]
    effective = min(zoom, max(1, sqrt(16_000_000 / (width * height))))
    return [round(width * effective), round(height * effective)]


def reference_display_size(size, max_side):
    """对应 Pi 的先限宽、再限高。每步正数四舍五入，避免 Python 的偶数舍入。"""
    width, height = size
    if width > max_side:
        height = int(height * max_side / width + 0.5)
        width = max_side
    if height > max_side:
        width = int(width * max_side / height + 0.5)
        height = max_side
    return [width, height] if min(width, height) > 0 else size


def encode_reference(crop, size, compare_formats):
    """从原裁片直接生成附件。只对需要缩图的参考页比较两种同尺寸编码。"""
    from PIL import Image

    start = perf_counter()
    if list(crop.size) != size:
        crop = crop.resize(size, Image.Resampling.LANCZOS)
    resize_time = perf_counter() - start
    png = BytesIO()
    crop.save(png, format="PNG")
    if compare_formats:
        jpeg = BytesIO()
        try:
            crop.save(jpeg, format="JPEG", quality=85, subsampling=0, optimize=True)
        except OSError:
            # 优化编码可能受本机 JPEG 编码器限制，仍可使用无损附件。
            pass
        else:
            if jpeg.tell() < png.tell():
                return jpeg, "image/jpeg", resize_time
    return png, "image/png", resize_time


def image_plan(**fields):
    """声明支持批量的无模式题区参数，图序必填且区域可选。"""
    return {**array({"type": "object", "properties": {**REGION_FIELDS, **fields},
                     "required": ["input_image_index"], "additionalProperties": False}),
            "minItems": 1, "maxItems": 32}


PATCH_FIELDS = {
    "standard_answer": STRING,
    "correct_rule": STRING,
    "answer_stem": STRING,
    "type": STRING,
    "score": {"type": ["number", "null"]},
    "choice_options": array(review_record({"code": STRING, "content": STRING})),
    "answer_parts": array({"type": "object", "additionalProperties": False, "properties": {
        "input_image_index": INTEGER, "bbox": BBOX, "ref": STRING,
        "region_id": STRING, "candidate_id": STRING, "local_bbox": BBOX,
        "row": INTEGER, "column": INTEGER, "bbox_role": {"enum": ["geometry", "suggested_answer"]},
    }}),
    "fallibility_error_analysis": STRING,
    "solve_thought": STRING,
    "knowledge_points": array(STRING),
    "score_points": array(review_record({
        "name": STRING, "correct_rule": STRING,
        "score": {"type": ["number", "null"], "minimum": 0, "description": "答案卷明确标出的本步分值，未标明填 null"},
    })),
    "material_ids": array(STRING),
}

def patch_fields(card_mode, has_answers):
    """按本轮图片角色开放可修改字段，校验和导出仍核对完整草稿。"""
    fields = PATCH_FIELDS.copy()
    if card_mode:
        fields.update(answer_position_type={"enum": list(POSITION_TYPES)}, option_codes=array(STRING),
                      answer_location_desc={**STRING, "minLength": 1, "description": "仅用卡上可见信息独立描述本项作答位置"})
    if has_answers:
        fields["answer_source"] = review_record({
            "status": {"enum": list(SOURCE_STATUSES)}, "answer_image_indices": array(INPUT_INDEX),
            "raw_answer": STRING, "evidence": STRING,
        })
    return fields

QUESTION_MOVE = review_record({
    "question_ids": {**array(INPUT_INDEX), "minItems": 1, "uniqueItems": True,
                     "description": "草稿中要移动的题目 ID，使用 question.id。"},
    "target_input_image_index": {**INPUT_INDEX, "description": "题目所属定位图索引；答题卡模式取首个实际作答区所在卡页。"},
})


class OriginalEvidence:
    """复用取证桥所需的原图和证据索引，无语义状态或模型客户端。"""
    def __init__(self,source,workspace):
        from tools import evidence_registry, paper
        self.workspace=workspace
        self.evidence = evidence_registry.WorkspaceEvidence(workspace)
        self.images=paper.input_images.load_input_images(source,workspace)
        self.fingerprints=paper.image_fingerprints(self.images)
        self.sizes={i:image.size for i,image in enumerate(self.images.values(),1)}
        self.source_id=paper.read(workspace/"inputs.json")
        self.ocr_lines={}

    def regions(self):
        return self.evidence.load()


class ResetTools(PaperTools):
    """直接读写用户的正式草稿，无题目登记、解题队列或验收状态机。"""
    reference_limits = None

    def __init__(self,skill,run,flags):
        super().__init__(skill,run,flags)
        sys.path.insert(0,str(skill.resolve()))
        # 在握手前核对全部校验依赖，避免处理第一份草稿时才发现宿主缺文件。
        self.result_protocol=importlib.import_module("reset_result")
        from tools.delivery_policy import DeliveryPolicy,add_delivery_options
        from tools import paper
        parser=argparse.ArgumentParser(add_help=False)
        add_delivery_options(parser)
        parser.add_argument("--reference-preview-limits", nargs=2, type=int, metavar=("MAX_SIDE", "BASE64_BYTES"))
        options = parser.parse_args(flags)
        self.reference_limits = options.reference_preview_limits
        self.policy = DeliveryPolicy.from_args(options)
        self.v4=OriginalEvidence(self.source,self.workspace)
        # 仅 input/image 进入取证、坐标校验和报告。其他两组按需解码，绝不登记定位候选。
        self.references = {}
        for role in ("paper", "answer"):
            directory = self.file(self.source / role)
            if directory.is_dir():
                self.references[role] = [self.file(p) for p in sorted(directory.iterdir())
                                         if p.suffix.lower() in {".jpg", ".jpeg", ".png"}]
        self.card_mode = bool(self.references.get("paper"))
        self.answer_page_count = len(self.references.get("answer", []))
        self.patch_fields = patch_fields(self.card_mode, self.answer_page_count > 0)
        answer_patch = review_record({
            "question_id": INPUT_INDEX, "answer_index": INPUT_INDEX,
            "fields": {"type": "object", "minProperties": 1, "additionalProperties": False,
                       "properties": self.patch_fields},
        })
        question_patch = review_record({
            "question_id": INPUT_INDEX,
            "question_fields": review_record({"type": {"enum": ["作文题"]}}),
        })
        (self.workspace/"allow-empty-and-shared").touch()
        kinds = {**array({"enum": list(paper.DETECTION_KINDS + paper.MEASUREMENT_KINDS)}), "minItems": 1}
        self.specs={
            "collect_input_aux_evidence":("采集指定输入图的原图信息、OCR 和 YOLO。省略索引时采集全部输入图。",
                                           {"input_image_indices": {**array(INPUT_INDEX), "minItems": 1,
                                                                    "uniqueItems": True}}, ()),
            "read_aux_evidence":("按原图题区或证据区域编号读取已经采集的 OCR、YOLO 和可选裁片。未采集时返回状态，不调用外部服务。",
                                  {"plan": image_plan(), "evidence_ids": {**array(STRING), "minItems": 1, "maxItems": 32},
                                   **ATTACHMENTS}, ()),
            "read_image":(f"读取整张原图或局部裁片。可一次查看多个区域，每个 plan 项的 zoom 为 1–{MAX_IMAGE_ZOOM} 倍，默认 1 倍。",
                            {"plan": image_plan(zoom=ZOOM),
                             "max_images": ATTACHMENTS["max_images"]}, ("plan",)),
            "detect_image":("按需测量原图题区。矩形边界（含大框）用 frame，表格逐格用 cell，也可测横线、括号等。区域 kinds 优先，顶层 kinds 是批次默认值。",
                              {"plan": image_plan(kinds=kinds,
                                                  font_height={**INTEGER, "minimum": 4, "maximum": 500},
                                                  grid_step=INTEGER),
                               "kinds": {**kinds, "description": "仅适用于未单独指定 kinds 的题区。"},
                               **ATTACHMENTS}, ("plan",)),
            "mark_and_compare_image":("将草稿的实际作答框叠到选定原图或题区，按需同时返回原图。",
                                       {"draft": STRING, "plan": image_plan(grid_step=INTEGER),
                                        **ATTACHMENTS}, ("draft","plan")),
            "validate_draft":("拆分已确认的共享填空区并校验草稿，保留原文件。需要叠图时传 compare plan。",
                            {"draft":STRING,**PLAN},("draft",)),
            "patch_draft":("修改已有作答项用 answer_index 和 fields。仅补作文主问题缺失的 type 时用 question_fields。整稿校验通过才写回。",
                            {"draft": STRING, "updates": {**array({"anyOf": [answer_patch, question_patch]}),
                                                          "minItems": 1}}, ("draft", "updates")),
            "move_draft_questions": ("按题目 ID 批量修正草稿的原图归属。校验通过后写回，按题目 ID 保持顺序，不改原图坐标。",
                                     {"draft": STRING, "moves": {**array(QUESTION_MOVE), "minItems": 1}},
                                     ("draft", "moves")),
            "export_final_result":("读取当前草稿及实际原图核查记录，确定性导出 result.json 和 report.html。",
                             {"draft":STRING,"review":REVIEW},("draft","review")),
        }
        if self.references:
            self.specs["read_reference_image"] = (
                f"查看语义试卷 paper 或答案卷 answer。page 在本组内从 1 开始，region 可选，顶层 zoom 为 1–{MAX_IMAGE_ZOOM} 倍，默认 1 倍。仅供辨读，不能作为定位证据。",
                {"role": {"enum": list(self.references)}, "page": INPUT_INDEX, "region": BBOX, "zoom": ZOOM},
                ("role", "page"))
        mode={**IMAGE_REGION,"properties":{**IMAGE_REGION["properties"],"kinds":kinds}}
        self.specs["validate_draft"][1]["plan"]=array({**mode,"properties":{**mode["properties"],"mode":{"enum":["compare"]}}})

    @staticmethod
    def reply(result,images=()):
        """返回 MCP 文本和可选证据附件。"""
        return {"content":[{"type":"text","text":json.dumps(result,ensure_ascii=False,separators=(",",":"))},*images]}

    def call(self,name,args):
        """按已注册的工具 Schema 分发取证、草稿及导出操作。"""
        if name not in self.specs:raise ValueError("Agent Reset 工具不存在")
        _,fields,required=self.specs[name]
        if not isinstance(args,dict) or args.keys()-fields.keys() or set(required)-args.keys():
            raise ValueError("请按工具 Schema 填写参数")
        if name == "collect_input_aux_evidence":
            response = self.prepare(args.get("input_image_indices"))
            return self.reply(publish_evidence(json.loads(response["content"][0]["text"]), self.workspace))
        if name == "read_aux_evidence":
            return self.read_aux_evidence(args)
        if name == "read_image":
            return self.read_images(args)
        if name == "read_reference_image":
            return self.read_reference_image(args)
        if name == "detect_image":
            request = self.with_image_mode(args, "detect")
            if "kinds" in request:
                from tools import paper
                default_kinds = request.pop("kinds")
                if (not isinstance(default_kinds, list) or not default_kinds
                        or any(kind not in paper.DETECTION_KINDS + paper.MEASUREMENT_KINDS for kind in default_kinds)):
                    raise ValueError("顶层 kinds 须为非空数组，使用工具列出的检测或测量类型")
                for row in request["plan"]:
                    row.setdefault("kinds", default_kinds)
            return self.inspect_regions(request)
        if name == "mark_and_compare_image":
            return self.inspect_regions(self.with_image_mode(args, "compare"))
        if name=="patch_draft":return self.patch_draft(args)
        if name == "move_draft_questions":
            return self.move_draft_questions(args)
        return self.draft_result(args,export=name=="export_final_result")

    @staticmethod
    def with_image_mode(args, mode):
        """将新接口的题区转换为现有几何工具的批量计划。"""
        plan = args["plan"]
        if not isinstance(plan, list) or any(not isinstance(row, dict) or "mode" in row for row in plan):
            raise ValueError("plan 须为题区对象数组，由工具名称决定操作")
        return {**args, "plan": [{**row, "mode": mode} for row in plan]}

    def read_aux_evidence(self, args):
        """按原图题区或已登记的区域编号联合读取证据与可选裁片。"""
        if ("plan" in args) == ("evidence_ids" in args):
            raise ValueError("plan 和 evidence_ids 须提供其中之一")
        if "evidence_ids" in args:
            ids = args["evidence_ids"]
            registry = self.v4.regions()
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 32
                    or any(not isinstance(eid, str) or eid not in registry for eid in ids)):
                raise ValueError("evidence_ids 须为 1–32 个有效的本轮证据区域编号")
            plan = [{"input_image_index": registry[eid]["input_image_index"], "region": registry[eid]["region"]}
                    for eid in ids]
            args = {key: value for key, value in args.items() if key != "evidence_ids"}
            args["plan"] = plan
        return self.inspect_regions(self.with_image_mode(args, "evidence"))

    def read_reference_image(self, args):
        """只读参考页或局部，不使用定位页的缓存、页号或证据注册表。"""
        from PIL import Image, ImageOps
        from tools import paper

        role, page = args["role"], args["page"]
        pages = self.references.get(role, [])
        if type(page) is not int or not 1 <= page <= len(pages):
            raise ValueError("参考图角色或页码超出本轮范围")
        start = perf_counter()
        with Image.open(pages[page - 1]) as image:
            ImageOps.exif_transpose(image, in_place=True)
            region = args.get("region", [0, 0, *image.size])
            if not paper.frame(region, image.size):
                raise ValueError("region 必须位于方向校正后的参考图内")
            size = view_size(region, args.get("zoom", 1))
            crop = image.crop(region)
        if crop.mode != "RGB":
            crop = crop.convert("RGB")
        cropped = perf_counter()
        max_bytes = int(os.environ.get("PAPER_MCP_IMAGE_BYTES", "6000000"))
        limits = self.reference_limits
        target = reference_display_size(size, limits[0]) if limits else size
        data, mime, resize_time = encode_reference(crop, target, target != size)
        # Pi 对 Base64 使用严格小于上限的判断。无法保证一次处理完成时，
        # 从原裁片恢复原流程，让宿主根据自身的字节预算处理并生成尺寸说明。
        if target != size and (data.tell() > max_bytes or (data.tell() + 2) // 3 * 4 >= limits[1]):
            target = size
            data, mime, retry_resize = encode_reference(crop, size, False)
            resize_time += retry_resize
        if data.tell() > max_bytes:
            raise ValueError("参考图附件过大，请缩小 region 或降低 zoom")
        encoded = base64.b64encode(data.getbuffer()).decode("ascii")
        done = perf_counter()
        response = self.reply({"role": role, "page": page, "region": region, "image_size": size},
                              [{"type": "image", "mimeType": mime, "data": encoded}])
        # 计时只随 MCP 元数据传回宿主，不进入模型看到的文本和图片。
        response["_meta"] = {"reference_ms": {
            "crop": round((cropped - start) * 1000, 3),
            "resize": round(resize_time * 1000, 3),
            "encode": round((done - cropped - resize_time) * 1000, 3),
        }}
        if target != size:
            response["_meta"]["preview"] = {
                "originalWidth": size[0], "originalHeight": size[1], "width": target[0], "height": target[1],
            }
        return response

    def read_images(self, args):
        """裁切指定原图并可选放大，保留与原图坐标的换算关系。"""
        from PIL import Image
        from tools import evidence_registry, paper

        plan = args["plan"]
        limit = args.get("max_images", 4)
        if not isinstance(plan, list) or not 1 <= len(plan) <= 32 or type(limit) is not int or not 0 <= limit <= 8:
            raise ValueError("plan 须为 1–32 个题区，max_images 须为 0–8")
        validated = []
        for item in plan:
            if not isinstance(item, dict) or set(item) - {"input_image_index", "region", "zoom"}:
                raise ValueError("read_image 每个题区须指定 input_image_index，可选 region、zoom")
            index = item.get("input_image_index")
            if type(index) is not int or index not in self.v4.sizes:
                raise ValueError("input_image_index 超出本轮原图范围")
            region = item.get("region", [0, 0, *self.v4.sizes[index]])
            zoom = item.get("zoom", 1)
            if not paper.frame(region, self.v4.sizes[index]):
                raise ValueError("region 必须是有效的原图像素框")
            validated.append((index, region, view_size(region, zoom)))

        directory = self.workspace / "image-views"
        directory.mkdir(exist_ok=True)
        rows = []
        for index, region, size in validated:
            width, height = region[2] - region[0], region[3] - region[1]
            key = evidence_registry.canonical([index, region, size])
            path = directory / (paper.sha256(key).hexdigest()[:24] + ".png")
            if not path.is_file():
                _, crop, _ = paper.prepare_view(self.v4.images, "view", index, region, ())
                if list(crop.size) != size:
                    crop = crop.resize(size, Image.Resampling.LANCZOS)
                paper.save_views({}, crop, None, path, None)
            row = {"input_image_index": index, "region": region, "image_size": size, "original_view": str(path),
                   "display_scale": [size[0] / width, size[1] / height]}
            rows.append({**row, "evidence_id": evidence_registry.register(self.workspace, row)})
        response = self.attach_regions({"regions": rows}, rows, "original", limit)
        return self.reply(publish_evidence(json.loads(response["content"][0]["text"]), self.workspace),
                          response["content"][1:])

    def read_draft(self,value):
        """读取本轮草稿文件，校验使用已采集的证据。"""
        from tools import paper
        path=self.file(value)
        if path.suffix.lower()!=".json" or path.is_relative_to(self.run/"delivery"):
            raise ValueError("draft 须指向本轮草稿 JSON，例如 work/draft.json")
        return paper.read(path)

    def patch_draft(self, args):
        """按题目 ID 补作文题型或按作答索引修订作答项，整批校验后原子写回。"""

        path = self.file(args["draft"])
        if path.suffix.lower() != ".json" or not path.is_relative_to(self.workspace):
            raise ValueError("patch_draft 的 draft 须为本轮 work 目录内的 JSON 草稿")
        original = path.read_bytes()
        draft = json.loads(original.decode("utf-8-sig"))
        updates = args["updates"]
        if not isinstance(updates, list) or not updates:
            raise ValueError("updates 须为非空数组")

        targets = {}
        question_ids = set()
        missing_types = {}
        try:
            for page in draft["input_images"]:
                for question in page["questions"]:
                    qid = question["id"]
                    if type(qid) is not int or qid < 1 or qid in question_ids:
                        raise ValueError(f"草稿中的题目 ID 无效或重复：{qid}")
                    question_ids.add(qid)
                    # 只依据原稿判断，不能在同一批先改作答项再用它证明主问题是作文。
                    if self.result_protocol.missing_essay_type(question):
                        missing_types[qid] = question
                    for answer in question["answers"]:
                        key = qid, answer["index"]
                        if key in targets:
                            raise ValueError(f"草稿中的题目 ID 与作答索引重复：{key}")
                        targets[key] = question, answer
        except (KeyError, TypeError) as exc:
            raise ValueError("草稿结构无法按题目 ID 和作答索引定位") from exc

        source = self.v4
        registry = source.regions()
        changes = []
        seen = set()
        for i, update in enumerate(updates):
            label = f"updates[{i}]"
            if isinstance(update, dict) and "question_fields" in update:
                if set(update) != {"question_id", "question_fields"} or update["question_fields"] != {"type": "作文题"}:
                    raise ValueError(f"{label} 补主问题题型只传 question_id 和 question_fields={{\"type\":\"作文题\"}}")
                qid = update["question_id"]
                if type(qid) is not int or qid not in missing_types:
                    raise ValueError(f"{label} 仅允许为原稿中缺少 type 且作文信息完整一致的主问题补写一次，请核对 validate_draft")
                missing_types.pop(qid)["type"] = "作文题"
                changes.append({"question_id": qid, "question_fields": ["type"]})
                continue
            if not isinstance(update, dict) or set(update) != {"question_id", "answer_index", "fields"}:
                raise ValueError(f"{label} 须包含 question_id、answer_index 和 fields")
            key = update["question_id"], update["answer_index"]
            if any(type(value) is not int or value < 1 for value in key) or key not in targets:
                raise ValueError(f"{label}：找不到题目 ID 与作答索引 {key}")
            if key in seen:
                raise ValueError(f"{label} 重复修改同一个作答位，请合并 fields")
            seen.add(key)
            fields = update["fields"]
            if not isinstance(fields, dict) or not fields or fields.keys() - self.patch_fields.keys():
                raise ValueError(f"{label}.fields 须包含可修改的作答字段")
            question, answer = targets[key]
            changed = {field: value for field, value in fields.items() if field not in answer or json.dumps(answer[field], sort_keys=True) != json.dumps(value, sort_keys=True)}
            if "answer_parts" in changed:
                parts = changed["answer_parts"]
                if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
                    raise ValueError(f"{label}.fields.answer_parts 须为对象数组")
                src = question["input_image_index"]
                if parts:
                    try:
                        binding = self.result_protocol.resolve_model_part(parts[0], registry, source.sizes, answer_slot=True)
                        src = binding["input_image_index"] if binding else parts[0].get("input_image_index")
                    except (ValueError, TypeError, KeyError) as exc:
                        raise ValueError(f"{label}.fields.answer_parts[0]：{exc}") from exc
                if src != answer.get("input_image_index"):
                    changed["input_image_index"] = src
            if changed:
                answer.update(changed)
                changes.append({"question_id": key[0], "answer_index": key[1], "fields": list(changed)})

        if not changes:
            return self.reply({"status": "unchanged", "draft": args["draft"], "changes": []})
        issues = self._save_validated_draft(path, original, draft, registry)
        if issues:
            return self.reply({"status": "invalid", "errors": issues[:25], "error_count": len(issues)})
        return self.reply({"status": "patched", "draft": args["draft"], "changes": changes})

    def move_draft_questions(self, args):
        """按题目 ID 和目标原图批量修正归属，保留题目 ID、题文和物理坐标。"""
        path = self.file(args["draft"])
        if path.suffix.lower() != ".json" or not path.is_relative_to(self.workspace):
            raise ValueError("move_draft_questions 的 draft 须为本轮 work 目录内的 JSON 草稿")
        original = path.read_bytes()
        draft = self.read_draft(args["draft"])
        moves = args["moves"]
        if not isinstance(moves, list) or not moves:
            raise ValueError("moves 须为非空数组")

        pages = {}
        locations = {}
        try:
            for page in draft["input_images"]:
                image_index = page["input_image_index"]
                if type(image_index) is not int or image_index not in self.v4.sizes or image_index in pages:
                    raise ValueError(f"草稿的原图索引无效或重复：{image_index}")
                if not isinstance(page["questions"], list):
                    raise TypeError("原图的 questions 须为数组")
                pages[image_index] = page["questions"]
                for question in page["questions"]:
                    question_id = question["id"]
                    if type(question_id) is not int or question_id < 1 or question_id in locations:
                        raise ValueError(f"草稿中的题目 ID 无效或重复：{question_id}")
                    locations[question_id] = (image_index, question)
        except (KeyError, TypeError) as exc:
            raise ValueError("草稿结构无法按原图与题目 ID 定位") from exc

        requested = {}
        for i, move in enumerate(moves):
            label = f"moves[{i}]"
            if not isinstance(move, dict) or set(move) != {"question_ids", "target_input_image_index"}:
                raise ValueError(f"{label} 须包含 question_ids 和 target_input_image_index")
            target = move["target_input_image_index"]
            if type(target) is not int or target not in pages:
                raise ValueError(f"{label}.target_input_image_index：草稿中没有原图 {target}")
            question_ids = move["question_ids"]
            if not isinstance(question_ids, list) or not question_ids:
                raise ValueError(f"{label}.question_ids 须为非空数组")
            for question_id in question_ids:
                if type(question_id) is not int or question_id not in locations:
                    raise ValueError(f"{label}.question_ids：草稿中没有题目 ID {question_id}")
                if question_id in requested:
                    raise ValueError(f"{label}：题目 ID {question_id} 重复移动")
                requested[question_id] = target

        changes = []
        destinations = set()
        for question_id, target in requested.items():
            source, question = locations[question_id]
            if source == target and question.get("input_image_index") == target:
                continue
            if source != target:
                pages[source].remove(question)
                pages[target].append(question)
                destinations.add(target)
            question["input_image_index"] = target
            for answer in question["answers"]:
                # 无物理分块的作答项以题干图序为准，有框时沿用自身的图序。
                if answer.get("answer_parts") == []:
                    answer["input_image_index"] = target
            changes.append({"question_id": question_id, "from_input_image_index": source,
                            "to_input_image_index": target})

        if not changes:
            return self.reply({"status": "unchanged", "draft": args["draft"], "changes": []})
        for target in destinations:
            pages[target].sort(key=lambda question: question["id"])

        issues = self._save_validated_draft(path, original, draft, self.v4.regions())
        if issues:
            return self.reply({"status": "invalid", "errors": issues[:25], "error_count": len(issues)})
        return self.reply({"status": "moved", "draft": args["draft"], "changes": changes})

    def _normalize(self, raw, registry):
        """修订、校验、叠图和交付只使用宿主从本轮输入认定的角色。"""
        return self.result_protocol.normalize(
            raw, self.v4.sizes, self.policy, registry, self.v4.ocr_lines,
            card_mode=self.card_mode, answer_page_count=self.answer_page_count)

    def _save_validated_draft(self, path, original, draft, registry):
        """校验整份草稿，通过后原子写回。结构错误时返回明细并保留原文件。"""
        from tools import paper
        _, issues, _, _, _, _ = self._normalize(draft, registry)
        if issues:
            return issues
        staged = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            paper.save_new(staged, draft)
            if path.read_bytes() != original:
                raise ValueError("草稿在修订期间发生变化，请重新读取最新草稿")
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
        return []

    def normalize_draft(self,draft,raw=None):
        """为校验、叠图和交付构造同一派生视图，独立保存共享区域处理记录。"""
        from tools import paper
        if raw is None:
            raw = self.read_draft(draft)
        obj,issues,hints,answers,shared,audit=self._normalize(raw,self.v4.regions())
        info={}
        if audit:
            path=self.workspace/("shared-answer-regions-"+uuid4().hex[:12]+".json")
            paper.save_new(path,{"draft":draft,"groups":audit})
            info={"shared_answer_regions_log":str(path),"split_groups":sum(e["status"]=="split" for e in audit)}
        return obj,issues,hints,answers,shared,info

    @staticmethod
    def review_fields(value, schema, path):
        """检查复核中未声明的字段，避免误写索引或拼错核查项。"""
        if isinstance(value, dict) and "properties" in schema:
            fields = schema["properties"]
            return [issue for key, child in value.items()
                    for issue in (ResetTools.review_fields(child, fields[key], f"{path}.{key}") if key in fields
                                  else [{"path": f"{path}.{key}", "reason": "不支持的复核字段"}])]
        if isinstance(value, list) and "items" in schema:
            return [issue for index, child in enumerate(value)
                    for issue in ResetTools.review_fields(child, schema["items"], f"{path}[{index}]")]
        return []

    def draft_result(self,args,*,export):
        """统一使用拆分后的视图校验、叠图及正式导出。"""
        from tools import paper
        source=self.v4
        raw=self.read_draft(args["draft"])
        obj,issues,hints,answers,shared,info=self.normalize_draft(args["draft"],raw)
        if export and not issues:
            issues.extend(self.review_fields(args["review"], REVIEW, "review"))
        if export and not issues:
            issues.extend(self.result_protocol.review_errors(args["review"],source.sizes,source.regions(),answers,shared))
        if not export:
            hints.extend({"path":f"{path}.answer_parts","reason":"正式导出前须提供实际无书写区依据",
                          "review":{"question_id":qid,"answer_index":index,"field":"no_answer_area"}}
                         for (qid,index),(answer,path,_) in answers.items() if not answer["answer_parts"])
        if issues:
            report={"status":"invalid","errors":issues,"warnings":hints}
            if len(issues)>25:
                details=self.workspace/("errors-"+uuid4().hex[:12]+".json")
                paper.save_new(details,report)
                report={**report,"errors":issues[:25],"error_count":len(issues),"details":str(details)}
            return self.reply({**report,**info})
        stats={"input_image_count":len(obj["input_images"]),"questions":sum(len(pg["questions"]) for pg in obj["input_images"]),
               "answer_slots":len(answers),"answer_parts":sum(len(a["answer_parts"]) for a,_,_ in answers.values())}
        if not export:
            if not args.get("plan"):return self.reply({"status":"valid_structure",**stats,"warnings":hints,**info})
            views=self.inspect_regions(args,normalized=obj)
            return self.reply({"status":"valid_structure",**stats,"warnings":hints,**info,
                               "views":json.loads(views["content"][0]["text"])},views["content"][1:])
        directory=self.run/"delivery";directory.mkdir(exist_ok=True)
        if directory.resolve()!=directory:raise ValueError("交付目录不得为链接")
        report=directory/"report.html";result=directory/"result.json"
        digest=paper.digest(obj["input_images"],source.images,obj["subject"],obj["materials"],
                            fingerprints=source.fingerprints)
        review_path=self.workspace/("export-review-"+uuid4().hex[:12]+".json")
        html=paper.render_result(obj,source.images,"答题卡分析" if self.card_mode else "试卷分析",policy=self.policy)
        source_path = self.workspace / "answer_sources.json"
        # 交付冲突时只撤销本次新增的记录，保留已有文件并允许修复后重新导出。
        with ExitStack() as rollback:
            paper.save_new(source_path, {"digest": digest, "answers": source_records(raw)})
            rollback.callback(source_path.unlink, missing_ok=True)
            info["answer_sources"] = str(source_path)
            paper.save_new(review_path,{"draft":args["draft"],"digest":digest,"review":args["review"],**info})
            rollback.callback(review_path.unlink, missing_ok=True)
            paper.write_pair(report,html,obj,result)
            rollback.pop_all()
        stem_warnings=[item for item in hints if item["path"].endswith(".answer_stem")]
        return self.reply({"status":"ready",**stats,"subject":obj["subject"],"digest":digest,"html":str(report),
                           "json":str(result),"review":str(review_path),"delivery_policy":self.policy.record(),**info,
                           **({"warnings":stem_warnings} if stem_warnings else {})})

    def inspect_regions(self,args,normalized=None):
        """同一请求可包含多种题区证据，保留请求顺序和统一附件预算。"""
        from tools import paper
        plan=args["plan"]
        limit=args.get("max_images",4)
        if not isinstance(plan,list) or not 1<=len(plan)<=32 or type(limit) is not int or not 0<=limit<=8:
            raise ValueError("plan 须为 1–32 个题区，max_images 须为 0–8")
        if any(not isinstance(row,dict) or row.get("mode") not in {"evidence","view","detect","compare"} for row in plan):
            raise ValueError("plan[].mode 须为 view、evidence、detect 或 compare")
        issues=[]
        for i,row in enumerate(plan):
            allowed = REGION["properties"].keys() | ({"kinds"} if row["mode"] in {"detect", "compare"} else set())
            for key in row.keys() - allowed:
                issues.append({"path":f"plan[{i}].{key}","reason":"不支持的题区字段"})
            index=row.get("input_image_index")
            if type(index) is not int or index not in self.v4.sizes:
                issues.append({"path":f"plan[{i}].input_image_index",
                               "reason":f"须为 1–{len(self.v4.sizes)} 的输入原图整数索引"})
        if issues:return self.reply({"status":"invalid","errors":issues})
        comparison=None
        info={}
        if any(row["mode"]=="compare" for row in plan):
            if "draft" not in args:raise ValueError("compare 须提供顶层 draft 路径")
            if normalized is None:
                normalized,issues,_,_,_,info=self.normalize_draft(args["draft"])
                if issues:return self.reply({"status":"invalid","errors":issues[:25],"error_count":len(issues),**info})
            items = normalized["input_images"]
            materials = normalized["materials"]
            questions = [question for page in items for question in page["questions"]]
            comparison = (paper.digest(items, self.v4.images, normalized["subject"], materials,
                                       fingerprints=self.v4.fingerprints),
                          paper.compare_boxes(questions, materials, self.v4.sizes))
        groups=[]
        for row in plan:
            joint=row["mode"]=="evidence"
            if groups and groups[-1][0]==joint:groups[-1][1].append(row)
            else:groups.append((joint,[row]))
        results=[];attached=[]
        for joint,rows in groups:
            query={"plan":rows,"max_images":limit-len(attached),"images":args.get("images","both")}
            if joint:
                response=self.joint_views(query)
            else:
                response=self.geometry_view(query, comparison=comparison)
            results.append(publish_evidence(json.loads(response["content"][0]["text"]),self.workspace))
            attached.extend(response["content"][1:])
        result=results[0] if len(results)==1 else {"groups":results}
        return self.reply({**result,**info},attached)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("skill",type=Path)
    parser.add_argument("run",type=Path)
    args,flags=parser.parse_known_args()
    tools=ResetTools(args.skill,args.run,flags)
    serve(tools,tools.specs)
