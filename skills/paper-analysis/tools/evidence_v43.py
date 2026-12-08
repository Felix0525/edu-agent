"""Optional joint visual evidence and current-state overlays. Never certify review."""
from copy import deepcopy
from hashlib import sha256
from tools import paper, evidence_registry


def short_ref(ref, regions, page=None):
    """Resolve a page-scoped YOLO label to immutable evidence; reject changed aliases."""
    if not isinstance(ref,str) or not ref: raise ValueError('refs 必须是候选编号字符串')
    index = regions.yolo_candidates if isinstance(regions, evidence_registry.EvidenceIndex) else None
    if index is None:
        index = evidence_registry.EvidenceIndex(regions).yolo_candidates
    hits = index.get(ref, ())
    if not hits: raise ValueError(f'未知 YOLO 候选 {ref}；查看 evidence 或使用完整 region_id/candidate_id')
    if len({(c['input_image_index'],tuple(c['bbox']),c['category']) for _,c in hits})!=1:
        raise ValueError(f'候选 {ref} 存在多个版本；请使用完整 E ID 引用')
    eid,c=sorted(hits,key=lambda x:x[0])[0]
    if page is not None and page!=c['input_image_index']:raise ValueError(f'{ref} 不在指定页')
    return {'region_id':eid,'candidate_id':ref}


def expand_refs(s,regions):
    """把候选 ID 投影到原图分块，语义归属由调用者提供。"""
    if 'candidate_ids' in s:
        if 'refs' in s:raise ValueError('candidate_ids 与 refs 二选一')
        s['refs']=s.pop('candidate_ids')
    if 'refs' not in s:return
    refs=s.pop('refs')
    if any(k in s for k in ('parts','bbox','approx_bbox')):raise ValueError('refs 与 parts/bbox/approx_bbox 二选一；混合框用 parts')
    if not isinstance(refs,list) or not refs or not all(isinstance(x,str) for x in refs) or len(set(refs))!=len(refs):raise ValueError('refs 须为非空、不重复的候选编号数组')
    page=s.pop('input_image_index',None)
    s['parts']=[short_ref(r,regions,page) for r in refs]


def expand_text(record, field, lines):
    """Use explicit ordered lines only; explicit text is the corrected override."""
    if 'text_refs' not in record:return
    refs=record.pop('text_refs')
    if not isinstance(refs,list) or not refs:raise ValueError('text_refs 示例 [{input_image_index:1,line_ids:["L1","L2"]}]')
    if any(not isinstance(ref,dict) or ref.keys() - {'input_image_index','line_ids'} for ref in refs):
        raise ValueError('text_refs 各项仅支持 input_image_index 和 line_ids')
    record['ocr_parts']=refs
    paper.fill_from_ocr(record,lines,field,'unused',field,build_boxes=False)


def question(raw,regions,lines):
    q=deepcopy(raw)
    # Preserve explicit stem alias as override.
    if 'stem' in q and 'text_refs' in q:
        if 'question_stem' in q:raise ValueError('stem 与 question_stem 不可同时填写')
        q['question_stem']=q.pop('stem')
    expand_text(q,'question_stem',lines)
    for s in q.get('slots',[]):
        if isinstance(s,dict):expand_refs(s,regions)
    return q


def current_boxes(p, question_uids=None):
    regions=p.regions(); selected=set(question_uids or [q['uid'] for q in p.ordered()]); boxes={i:[] for i in p.sizes}; pending=[]; records=[]
    if selected-set(p.state['questions']):raise ValueError('未知 question_uids')
    for q in p.ordered():
        if q['uid'] not in selected:continue
        for field,color in [('question_parts','#2563eb'),('figure_parts','#8052ba')]:
            for part in q.get(field,[]):
                r=p.resolve(part,regions);boxes[r['input_image_index']].append((r['bbox'],color,q['uid']))
        for s in q['slots']:
            parts=p.parts(s)
            if (not parts and s.get('location_status')!='no_printed_area') or any(x is None for x in parts):pending.append(s['slot_id'])
            resolved=[]
            for i,part in enumerate(parts,1):
                if part is None:continue
                r=p.resolve(part,regions,True);label=f"{s['slot_id']}.{i}"
                boxes[r['input_image_index']].append((r['bbox'],'#047857',label));resolved.append(r)
            records.append({'question_uid':q['uid'],'slot_id':s['slot_id'],'parts':resolved})
    # Only location data/identities, not solutions or answer revision.
    return boxes,pending,records


def auto_plan(p, boxes, pad=90):
    out=[]
    for page,rows in boxes.items():
        if not rows:continue
        b=[x[0] for x in rows];w,h=p.sizes[page]
        out.append({'mode':'compare','input_image_index':page,'region':[max(0,min(x[0] for x in b)-pad),max(0,min(x[1] for x in b)-pad),min(w,max(x[2] for x in b)+pad),min(h,max(x[3] for x in b)+pad)]})
    return out


def question_plan(p,records,question_uids):
    """按题和实际落框页生成局部视图，保留跨页框及原图边界。"""
    out=[]
    selected=list(dict.fromkeys(question_uids or [q['uid'] for q in p.ordered()]))
    for uid in selected:
        boxes={}
        for record in records:
            if record['question_uid']==uid:
                for part in record['parts']:
                    boxes.setdefault(part['input_image_index'],[]).append((part['bbox'],))
        for region in auto_plan(p,boxes):
            out.append({**region,'question_uid':uid})
    return out


def views(p,plan,folder,lines,tables,*,current=False,question_uids=None,yolo_indexes=None,include_ocr=True,by_question=False):
    """返回指定原图题区及已登记证据，视图的身份随实框和检测内容变化。"""
    registry=p.regions(); boxes,pending,records=current_boxes(p,question_uids) if current else ({},[],[])
    if not plan and current:
        plan=question_plan(p,records,question_uids) if by_question else auto_plan(p,boxes)
    if not isinstance(plan,list) or len(plan)>32:raise ValueError('plan 最多32个区域')
    results=[]; folder.mkdir(parents=True,exist_ok=True)
    for i,r in enumerate(plan,1):
        page=r['input_image_index']; mode=r['mode'];
        if type(page) is not int or page not in p.sizes:raise ValueError('input_image_index 无效')
        area=r.get('region',[0,0,*p.sizes[page]])
        if not paper.frame(area,p.sizes[page]):raise ValueError('region 原图坐标越界')
        row={'input_image_index':page,'region':area}
        question_uid=r.get('question_uid')
        if question_uid:row['question_uid']=question_uid
        if mode=='compare' and current:
            visible=[b for b in boxes[page] if paper.boxes_overlap(area,b[0])]
            row.update(mode='current_compare',location_records=[{'slot_id':s['slot_id'],'parts':[b for b in s['parts'] if b['input_image_index']==page and paper.boxes_overlap(area,b['bbox'])]} for s in records if any(b['input_image_index']==page and paper.boxes_overlap(area,b['bbox']) for b in s['parts'])]);row['location_digest']=sha256(evidence_registry.canonical([p.source_id,page,area,visible])).hexdigest()
        elif mode=='evidence':
            eid=(yolo_indexes or {}).get(page); candidates=[]
            if eid and eid in registry:
                candidates=[c for c in registry[eid]['candidates'] if paper.boxes_overlap(area,c['bbox'])]
            # Only fully contained candidates are registered under this crop E; short refs remain global.
            visible=[(c['bbox'],'#b45309' if c['category']==0 else '#047857',c['id']) for c in candidates]
            row.update(mode='joint_evidence',parent_evidence_id=eid,candidate_count=len(candidates),candidates=[c for c in candidates if area[0]<=c['bbox'][0] and area[1]<=c['bbox'][1] and area[2]>=c['bbox'][2] and area[3]>=c['bbox'][3]])
        else:raise ValueError('联合证据用 mode:evidence；即时复核用 source:current, mode:compare；其他模式单独调用 inspect')
        # Reuse pixels across answer-only changes. Content hash includes boxes/labels and crop.
        raw_key=sha256(evidence_registry.canonical([p.source_id,page,area])).hexdigest()[:32]
        key=sha256(evidence_registry.canonical([p.source_id,row,visible])).hexdigest()[:32]
        raw=folder/(raw_key+'-raw.png');overlay=folder/(key+'-marked.png')
        # Both views available on demand; do not attach both by default.
        if not raw.exists() or not overlay.exists():
            crop=list(p.images.values())[page-1].crop(area)
            if not raw.exists():crop.save(raw,'PNG')
            if not overlay.exists():
                paper.annotate(crop,visible,area[:2])
                crop.save(overlay,'PNG')
        row.update(original_view=str(raw.resolve()),marked_view=str(overlay.resolve()))
        ident=evidence_registry.register(p.workspace,row)
        out={'id':f'R{i}','evidence_id':ident,'input_image_label':f'IMAGE-{page}',**row}
        if mode=='evidence':out['candidates']=[{'id':c['id'],'kind':c['kind'],'bbox':c['bbox'],'partially_visible':not (area[0]<=c['bbox'][0] and area[1]<=c['bbox'][1] and area[2]>=c['bbox'][2] and area[3]>=c['bbox'][3])} for c in candidates]
        if include_ocr:
            out['ocr_lines']=[{k:l[k] for k in ('id','text','bbox')} for l in lines.get(page,{}).values() if paper.boxes_overlap(area,l['bbox'])]
            out['table_blocks']=[t for t in tables.get(page,[]) if paper.boxes_overlap(area,t['bbox'])]
        results.append(out)
    return {'status':'evidence_only','regions':results,'locations_pending':pending,'note':'当前叠图仅用于定位观察，不是正式草稿复核；仍须完成独立覆盖及最终验收。'}
