"""Independent slot inventory. No guessing from geometry, separators or answer text."""
import re
import unicodedata

SHORT_OR_AMBIGUOUS = frozenset({"", "填空题", "选择题", "判断题", "计算题", "翻译题", "听力题", "开放题", "其他题型"})


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _key(value):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip().casefold()


def validate_record(record, count, label, *, grouped=False):
    """Check provided anchors in answer slot order."""
    has_anchors = 'slot_anchors' in record
    has_reasons = 'multipart_reasons' in record
    shared=record.get('shared_pairs',[])
    if not isinstance(shared,list) or (shared and (grouped or any(
            not isinstance(v,dict) or set(v)!={'first','second','evidence'} or not _text(v['evidence'])
            or type(v['first']) is not int or type(v['second']) is not int
            or not 1<=v['first']<v['second']<=count for v in shared))):
        raise ValueError(f'{label} · shared_pairs 须为同题的作答索引和原图共享依据')
    if not has_anchors and not has_reasons:
        return
    if grouped:
        raise ValueError(f'{label} · slot_anchors/multipart_reasons 只能逐题登记，question_codes 须仅有一个题号')
    anchors = record.get('slot_anchors')
    if (type(count) is not int or not isinstance(anchors, list) or len(anchors) != count
            or not all(_text(a) for a in anchors)):
        raise ValueError(f'{label} · slot_anchors 须按原图阅读顺序登记 {count} 个独立作答锚点（非标准答案）')
    if len({_key(a) for a in anchors}) != len(anchors):
        raise ValueError(f'{label} · slot_anchors 重复；同文锚点须用行列、出现次序或相邻文字区分')
    reasons = record.get('multipart_reasons', {})
    if (not isinstance(reasons, dict) or any(not isinstance(k, str) or not k.isascii()
            or not k.isdecimal() or len(k) > 12 or str(int(k)) != k or not 1 <= int(k) <= count
            or not _text(v) for k, v in reasons.items())):
        raise ValueError(f'{label} · multipart_reasons 须为按 1 起算的作答位索引到原图续接依据的对象')


def risky_parts(question, answer):
    """Only flag ambiguous grouping; legitimate multi-line or cross-page answers remain possible."""
    parts = answer.get('answer_parts', [])
    if len(parts) <= 1 or question.get('type') == '作文题':
        return False
    return (answer.get('type', '') in SHORT_OR_AMBIGUOUS
            or len({p['input_image_index'] for p in parts}) < len(parts))


def issues(question, records):
    """Require independent inventory for multiple logical slots or suspicious physical grouping.

    records were matched by page and question occurrence by paper.py. Never fabricate an
    inventory from a draft; a text anchor is evidence asserted by the observing model,
    not automatic proof of semantic correctness. Geometry matching is handled separately.
    """
    answers = question['answers']
    risky = [i for i, a in enumerate(answers, 1) if risky_parts(question, a)]
    if len(answers) <= 1 and not risky:
        return []
    label = f"题 {question['question_code']}（Q{question['id']}）· 独立作答单位"
    inventories = [r for r in records if isinstance(r.get('slot_anchors'), list)
                   and len(r['slot_anchors']) == len(answers)]
    if not inventories:
        return [f'{label} · 当前 {len(answers)} 个 answer，需从原图逐项登记 slot_anchors。'
                '多个独立词语、空、设问不得合成一个 answer；只有同一回答的延续才可多分块。'
                '先修正 answers 与覆盖/观察清单，再组装；不要从草稿反填。']
    missing = [i for i in risky if not any(str(i) in r.get('multipart_reasons', {}) for r in inventories)]
    if missing:
        return [f'{label} · 第 {i} 个 answer 有多个物理分块。请从原图确认是否包含多个独立作答要求；'
                '若是则拆成多个 answer 并更新独立清单，若确为同一回答续接，在同一清单的 '
                f'multipart_reasons["{i}"] 写明具体原图依据。' for i in missing]
    return []
