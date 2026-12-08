"""载入并统一原图，记录供后续工具使用的输入清单。"""

from hashlib import sha256
import json
import re

from PIL import Image, ImageOps


def get_images(source):
    """按文件名载入并统一 EXIF 显示方向。"""
    return {p.stem: ImageOps.exif_transpose(Image.open(p)).convert("RGB")
            for p in sorted(source.iterdir()) if p.suffix.lower() in {".jpg", ".jpeg", ".png"}}


def save(path, data):
    """以 UTF-8 保存可复查的实验数据。"""
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_evidence(path):
    """读取随原图提交的 JSON，限制在输入目录内。"""
    if not path.resolve().is_relative_to(path.parent.parent.resolve()):
        raise ValueError("证据路径必须位于输入目录内")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_input_images(source, output):
    """固定本次实验输入清单和内容摘要，避免更换图片复用缓存。"""
    source = source / "image"
    if not source.is_dir():
        raise SystemExit(f"缺少原图目录：{source}")
    allowed = {".jpg", ".jpeg", ".png"}
    files = sorted((p for p in source.iterdir() if p.suffix.lower() in allowed),
                   key=lambda p: [int(v) if v.isdigit() else v.casefold() for v in re.split(r"(\d+)", p.name)])
    if not files or len({p.stem for p in files}) != len(files):
        raise SystemExit("需要至少一张图片，且各图片文件名去掉扩展名后应唯一")
    manifest = [{"name": f.name, "sha256": sha256(f.read_bytes()).hexdigest()} for f in files]
    manifest_path = output / "inputs.json"
    if manifest_path.exists():
        if json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
            raise SystemExit("输入与当前结果目录中的清单不同，请使用新结果目录")
    else:
        save(manifest_path, manifest)
    raw = get_images(source)
    return {p.stem: raw[p.stem] for p in files}
