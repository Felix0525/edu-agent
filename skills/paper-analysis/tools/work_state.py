"""Optional progressive draft store. Observations remain independent user/model submissions."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep

KINDS = {'question', 'material', 'option_bank', 'observation', 'coverage'}


def read_state(path, source):
    if not path.exists():
        return {'source_images': source, 'revision': 0, 'objects': {k: {} for k in sorted(KINDS)}}
    state = json.loads(path.read_text(encoding='utf-8'))
    if state['source_images'] != source:
        raise ValueError('工作状态不属于当前试卷')
    return state


def apply(state, updates, sizes):
    """Updates are explicit field replacements, not inferred merges. Single writer per workspace."""
    if not isinstance(updates, list) or not updates:
        raise ValueError('updates 应为非空数组')
    result = deepcopy(state)
    for update in updates:
        kind, uid = update['kind'], update['uid']
        if kind not in KINDS or not isinstance(uid, str) or not uid.strip():
            raise ValueError('记录需要有效 kind 和稳定 uid')
        if set(update) - {'kind', 'uid', 'input_image_index', 'order', 'fields', 'answer_index', 'op'}:
            raise ValueError('未知 submit 更新字段')
        rows = result['objects'][kind]
        if update.get('op', 'upsert') == 'delete':
            if uid not in rows or set(update) != {'kind', 'uid', 'op'}:
                raise ValueError('删除需提供已登记的 kind、uid、op=delete')
            del rows[uid]
            continue
        if update.get('op', 'upsert') != 'upsert':
            raise ValueError('op 应为 upsert 或 delete')
        fields = update['fields']
        if not isinstance(fields, dict) or not fields:
            raise ValueError('fields 应为非空对象')
        entry = rows.setdefault(uid, {'fields': {}})
        for key in ('input_image_index', 'order'):
            if key in update:
                if type(update[key]) is not int or (key == 'input_image_index' and update[key] not in sizes) or (key == 'order' and update[key] < 1):
                    raise ValueError(f'{uid} 的 {key} 无效')
                entry[key] = update[key]
        if kind in ('question', 'observation', 'coverage') and not {'input_image_index', 'order'} <= entry.keys():
            raise ValueError(f'{uid} 首次登记必须有 input_image_index 和 order')
        if 'answer_index' in update:
            if kind != 'question' or type(update['answer_index']) is not int or update['answer_index'] < 1:
                raise ValueError('answer_index 只用于题目子问且从1开始')
            index = update['answer_index'] - 1
            answers = entry['fields'].get('answers')
            if not isinstance(answers, list) or index >= len(answers) or not isinstance(answers[index], dict):
                raise ValueError('先独立登记该题逻辑作答位，再逐子问更新')
            answers[index].update(deepcopy(fields))
        else:
            entry['fields'].update(deepcopy(fields))
    # Detect two independent objects accidentally claiming the same ordinal.
    for kind in ('question', 'observation', 'coverage'):
        keys = [(r['input_image_index'], r['order']) for r in result['objects'][kind].values()]
        if len(keys) != len(set(keys)):
            raise ValueError(f'{kind} 中有重复的页内 order')
    result['revision'] += 1
    return result


def save(path, state):
    """用同目录临时文件替换状态，对短暂占用只重试文件操作。"""
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        json.dump(state, f, ensure_ascii=False, indent=2)
    try:
        for attempt in range(3):
            try:
                temp.replace(path)
                break
            except OSError as error:
                if attempt==2 or getattr(error,"winerror",None) not in (5,32,33):
                    raise
                sleep(.05*(attempt+1))
    finally:
        temp.unlink(missing_ok=True)


def snapshot(state, sizes, subject):
    """Never synthesize observations/coverage from questions or mark them reviewed."""
    objects = state['objects']
    def ordered(kind, page):
        return [deepcopy(r['fields']) for r in sorted(objects[kind].values(), key=lambda r: (r['input_image_index'], r['order'])) if r['input_image_index'] == page]
    pages = [{'input_image_index': p, 'questions': ordered('question', p)} for p in sizes]
    compact = {'subject': subject, 'materials': [dict(deepcopy(r['fields']), id=uid) for uid, r in objects['material'].items()],
               'input_images': pages, 'option_banks': [dict(deepcopy(r['fields']), id=uid) for uid, r in objects['option_bank'].items()]}
    observations = []
    for p in sizes:
        rows = ordered('observation', p)
        if not rows:
            continue
        empty = [r for r in rows if r.get('empty_page') is True]
        if empty:
            if len(rows) != 1 or not isinstance(empty[0].get('evidence'), str) or not empty[0]['evidence'].strip():
                raise ValueError('无题页观察必须单独登记，并提供原图依据')
            observations.append({'input_image_index': p, 'questions': [], 'evidence': empty[0]['evidence']})
        else:
            observations.append({'input_image_index': p, 'questions': rows})
    coverage = [dict(row, input_image_index=p) for p in sizes for row in ordered('coverage', p)]
    return compact, observations, coverage
