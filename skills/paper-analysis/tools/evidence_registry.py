"""Immutable geometric evidence scoped to the current workspace."""
import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def register(workspace, region):
    source = json.loads((workspace / 'inputs.json').read_text(encoding='utf-8-sig'))
    # Include view paths and all candidates: no reassignment after another batch.
    payload = {'source_images': source, 'region': region}
    ident = 'E' + sha256(canonical(payload)).hexdigest()[:24]
    directory = workspace / 'evidence'
    directory.mkdir(exist_ok=True)
    path = directory / (ident + '.json')
    if path.exists():
        if json.loads(path.read_text(encoding='utf-8')) != payload:
            raise ValueError(f'证据 ID 冲突：{ident}')
    else:
        with NamedTemporaryFile(dir=directory, delete=False) as f:
            temp = Path(f.name)
            f.write(canonical(payload))
        try:
            # Same content for concurrent writes of this ID.
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return ident


def read_region(path, source):
    """用持久化指纹和本轮输入清单校验证据，返回题区数据。"""
    payload = json.loads(path.read_text(encoding="utf-8"))
    ident = "E" + sha256(canonical(payload)).hexdigest()[:24]
    if path.stem != ident or payload.get("source_images") != source:
        raise ValueError(f"证据已修改或不属于当前卷面：{path.name}")
    return payload["region"]


def load(workspace):
    """逐个校验本轮工作区证据，供独立 CLI 调用。"""
    source = json.loads((workspace / "inputs.json").read_text(encoding="utf-8-sig"))
    return {path.stem: read_region(path, source)
            for path in sorted((workspace / "evidence").glob("E*.json"))}


class EvidenceIndex(dict):
    """证据编号及 YOLO 短编号索引，构建后由当前调用方只读使用。"""

    def __init__(self, entries):
        super().__init__(entries)
        self.yolo_candidates = {}
        for ident, region in self.items():
            if region.get("mode") != "yolo" or region.get("parent_evidence_id") or "category" not in region:
                continue
            for candidate in region.get("candidates", ()):
                self.yolo_candidates.setdefault(candidate["id"], []).append((ident, candidate))


class WorkspaceEvidence:
    """为单个运行复用已验证的证据；文件或输入清单变化时重新校验。"""

    def __init__(self, workspace):
        self.workspace = workspace
        self.source = None
        self.files = {}
        self.index = EvidenceIndex(())

    def load(self):
        """返回当前工作区的快照，重新读取新增或变更的文件。"""
        source = json.loads((self.workspace / "inputs.json").read_text(encoding="utf-8-sig"))
        entries = {}
        for path in sorted((self.workspace / "evidence").glob("E*.json")):
            info = path.stat()
            signature = info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino
            cached = self.files.get(path.stem) if source == self.source else None
            entries[path.stem] = (signature, read_region(path, source)) if cached is None or cached[0] != signature else cached
        if entries != self.files or source != self.source:
            self.index = EvidenceIndex((ident, region) for ident, (_, region) in entries.items())
        self.source, self.files = source, entries
        return self.index
