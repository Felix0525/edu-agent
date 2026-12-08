"""Version-bound review records. This checks provenance/coverage, not model truth."""
import json
from hashlib import sha256
from pathlib import Path
from .evidence_registry import canonical


def hash_value(value):
    return sha256(canonical(value)).hexdigest()


def contains(region, part):
    a, b, c, d = region['region']; x, y, r, s = part['bbox']
    return region['input_image_index'] == part['input_image_index'] and a <= x and b <= y and c >= r and d >= s


def parts(q):
    return q['question_parts'] + q.get('figure_parts', []) + [p for a in q['answers'] for p in a['answer_parts']]


def overlaps(a, b, margin=0):
    x,y,r,s=a['bbox']; X,Y,R,S=b['bbox']
    return a['input_image_index']==b['input_image_index'] and x<R+margin and X<r+margin and y<S+margin and Y<s+margin


def objects(result, inputs, policy, observation_digest=None, coverage_digest=None):
    """Granular dependencies. Renumbering invalidates conservatively; no semantic equivalence inference."""
    qs = [q for p in result['input_images'] for q in p['questions']]
    ms = {m['id']: m for m in result['materials']}
    base = [inputs, policy.record(), result['subject'], observation_digest, coverage_digest]
    out = {}
    def add(key, kind, payload, **meta):
        out[key] = {'kind':kind, 'binding':hash_value([base, key, payload]), **meta}
    def refs(q):
        return sorted({m for a in q['answers'] for m in a.get('material_ids',[])})
    def text(q):
        return {k:v for k,v in q.items() if k not in ('question_parts','figure_parts','answers')} | {
            'answers':[{k:v for k,v in a.items() if k not in ('answer_parts','input_image_index')} for a in q['answers']]}
    def geometry(q):
        return [q['question_code'], q['question_stem'], [a['type'] for a in q['answers']], q['input_image_index'], q['question_parts'], q.get('figure_parts', []), [a['answer_parts'] for a in q['answers']]]
    for p in result['input_images']:
        n=p['input_image_index']
        # Page coverage is independent of small geometry changes, but depends on identities and slot counts.
        add(f'P{n}:coverage','coverage',[(q['id'],q['question_code'],len(q['answers'])) for q in p['questions']], input_image_index=n)
    for i,q in enumerate(qs):
        key=f"Q{q['id']}"; pp=parts(q); pages=sorted({q['input_image_index'], *(p['input_image_index'] for p in pp)})
        # Neighbor dependencies include reading-order neighbors on a shared page and nearby/intersecting boxes.
        nearby=[]
        for j,other in enumerate(qs):
            if i==j: continue
            op=parts(other)
            if (abs(i-j)==1 and set(pages)&{other['input_image_index'],*(p['input_image_index'] for p in op)}) or any(overlaps(a,b,margin=0) for a in pp for b in op):
                nearby.append([other['id'],geometry(other)])
        add(key+':content','content',[text(q),[{k:v for k,v in ms[m].items() if k!='parts'} for m in refs(q)]],
            input_image_index=q['input_image_index'], parts=q['question_parts'], texts=[q['question_stem']] + [o['content'] for a in q['answers'] for o in a.get('choice_options',[])], label=q['question_code'])
        add(key+':geometry','geometry',[geometry(q),nearby,[(m,ms[m]['parts']) for m in refs(q)]],parts=pp,input_image_index=q['input_image_index'],label=q['question_code'])
    for ident,m in ms.items():
        referring=[q for q in qs if ident in refs(q)]
        add('M:'+ident+':content','material',[{k:v for k,v in m.items() if k!='parts'},[(q['id'],refs(q)) for q in referring]],texts=[m['content']],parts=m['parts'])
        if m['parts']:
            add('M:'+ident+':geometry','geometry',[m['parts'],[(q['id'],geometry(q)) for q in referring]],parts=m['parts'])
    return out


def valid_records(workspace, targets):
    out={}
    for key,target in targets.items():
        path=workspace/'bound-review'/ (hash_value([key,target['binding']])+'.json')
        if path.exists():
            rec=json.loads(path.read_text(encoding='utf-8'))
            if rec.get('key')==key and rec.get('binding')==target['binding'] and rec.get('status')=='ok':
                out[key]=rec
    return out


def status(workspace, targets):
    done=valid_records(workspace,targets)
    return {'status':'review_pending' if len(done)!=len(targets) else 'review_complete', 'confirmed':list(done),'pending_count':len(targets)-len(done), 'confirmed_count':len(done),
            'pending':[{ 'id':key, **{k:v for k,v in obj.items() if k!='texts'}} for key,obj in targets.items() if key not in done]}


def check_marks(entry,target,raw):
    """Independent visible mark inventory; exact excerpt and occurrence verify representation, never invent marks."""
    if entry.get('marks_checked') is not True or not isinstance(entry.get('inline_marks'),list):
        raise ValueError('内容复核须登记 marks_checked=true 和 inline_marks（无标记用 []）')
    texts=target['texts']; used=set()
    for mark in entry['inline_marks']:
        if not isinstance(mark,dict): raise ValueError('inline_marks 元素须为对象')
        excerpt=mark.get('excerpt'); token=mark.get('token'); occurrence=mark.get('occurrence',1); index=mark.get('text_index',0)
        if (not isinstance(excerpt,str) or not excerpt or not isinstance(token,str) or not token.strip() or excerpt.count(token)!=1 or type(index)!=int or not 0<=index<len(texts) or type(occurrence)!=int or occurrence<1 or not mark.get('kind') or mark.get('evidence_id') not in raw):
            raise ValueError('印刷标记须提供 kind、唯一 token、含该 token 的原文 excerpt、原图 E ID')
        text=texts[index]; starts=[]; start=0
        while (pos:=text.find(excerpt,start))!=-1:
            starts.append(pos); start=pos+1
        if occurrence>len(starts): raise ValueError(f'正文缺少已观察印刷标记：{excerpt}')
        span=(index,starts[occurrence-1]+excerpt.index(token),len(token))
        if any(span[0]==s[0] and span[1]<s[1]+s[2] and s[1]<span[1]+span[2] for s in used):
            raise ValueError('同一印刷标记被重复登记')
        used.add(span)


def record(workspace,targets,entries,regions,fingerprint,sizes,*,attached=None):
    """Check all entries before committing. attached maps evidence IDs to returned raw/marked paths in MCP mode."""
    if not isinstance(entries,list) or not entries: raise ValueError('需要非空复核记录数组')
    records=[]; seen=set()
    for entry in entries:
        keys=entry.get('ids'); ids=entry.get('evidence_ids'); note=entry.get('note')
        if not isinstance(keys,list) or not keys or not isinstance(ids,list) or not ids or not isinstance(note,str) or not note.strip():
            raise ValueError('复核需要 ids、evidence_ids、note')
        if any(k not in targets or k in seen for k in keys) or len(set(keys))!=len(keys): raise ValueError('未知或重复复核对象')
        if any(e not in regions or not e.startswith('E') for e in ids): raise ValueError('复核须引用当前卷全局证据 E')
        def visible(e,field):
            path=regions[e].get(field)
            return bool(path and Path(path).is_file() and (attached is None or path in attached.get(e,[])))
        raw={e:regions[e] for e in ids if visible(e,'original_view')}
        marked={e:regions[e] for e in ids if visible(e,'marked_view') and regions[e].get('digest')==fingerprint}
        for key in keys:
            target=targets[key]; kind=target['kind']
            if kind=='coverage':
                n=target['input_image_index']; full={'input_image_index':n,'bbox':[0,0,*sizes[n]]}
                if not any(contains(r,full) for r in raw.values()): raise ValueError(f'{key} 需要完整页原图证据（覆盖，不等于已核对）')
            elif kind=='geometry':
                if (not target['parts'] and not any(r['input_image_index']==target.get('input_image_index') for r in raw.values())) or any(not any(contains(r,p) for r in marked.values()) or not any(contains(r,p) for r in raw.values()) for p in target['parts']):
                    raise ValueError(f'{key} 需要当前版本叠图和覆盖全部分块的原图')
            else:
                if not raw or (kind=='content' and not any(r['input_image_index']==target['input_image_index'] for r in raw.values())) or any(not any(contains(r,p) for r in raw.values()) for p in target.get('parts',[])):
                    raise ValueError(f'{key} 缺少原图正文证据')
                marks=entry.get('marks_by_id',{}).get(key,entry)
                check_marks(marks,target,raw)
            records.append({'key':key,'binding':target['binding'],'status':'ok','note':note,'evidence_ids':ids,
                            'draft_digest':fingerprint,'inline_marks':entry.get('marks_by_id',{}).get(key,entry).get('inline_marks',[])})
            seen.add(key)
    directory=workspace/'bound-review'; directory.mkdir(exist_ok=True)
    for rec in records:
        path=directory/(hash_value([rec['key'],rec['binding']])+'.json')
        if not path.exists():
            with path.open('x',encoding='utf-8') as f: json.dump(rec,f,ensure_ascii=False)
    return status(workspace,targets)


def require(workspace,targets):
    records=valid_records(workspace,targets)
    missing=sorted(set(targets)-set(records))
    if missing: raise ValueError('对象复核未完成或已失效：'+', '.join(missing))
    return records


def finish(template,result,records,policy):
    """Convert recorded decisions into the CLI review receipt."""
    for p, review in zip(result['input_images'],template['input_images']):
        n=p['input_image_index']; review.update(coverage_evidence=records[f'P{n}:coverage']['note'],missing=[])
        for row in review['off_page_parts']:
            key=row['id'].split('.')[0]+':geometry'
            row.update(status='ok',anchor=records[key]['note'])
        if policy.delivery_mode=='low':
            items=[]; notes=[]
            for q in p['questions']:
                key=f"Q{q['id']}"; items.append([q['id'],q['question_code'],len(q['answers'])])
                notes.append(key+': '+records[key+':content']['note']+' / '+records[key+':geometry']['note'])
            review['regions']=[{'region':f'P{n}', 'status':'ok', 'evidence':'；'.join(notes), 'items':items}] if items else []
        else:
            for q,row in zip(p['questions'],review['items']):
                key=f"Q{q['id']}"
                row.update(printed_code=q['question_code'], observed_slots=len(q['answers']),stem='ok',answers='ok',
                           evidence=records[key+':content']['note']+' / '+records[key+':geometry']['note'])
    if policy.delivery_mode=='low':
        for m in template['materials']:
            m.update(status='ok',evidence=records['M:'+m['id']+':content']['note'])
