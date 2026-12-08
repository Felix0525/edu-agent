"""Batch edits to an assembled draft; no automatic changes to independent observations."""
from copy import deepcopy


def apply(result, updates, resolve, sizes, regions):
    result=deepcopy(result)
    qs={q['id']:q for p in result['input_images'] for q in p['questions']}
    ms={m['id']:m for m in result['materials']}
    seen=set()
    if not isinstance(updates,list) or not updates: raise ValueError('patch updates 须为非空数组')
    for u in updates:
        if not isinstance(u,dict) or set(u)-{'question_id','answer_index','material_id','fields'}: raise ValueError('无效 patch 对象')
        fields=u.get('fields')
        if not isinstance(fields,dict) or not fields: raise ValueError('patch fields 须为非空对象')
        if 'material_id' in u:
            if 'question_id' in u or 'answer_index' in u: raise ValueError('patch 对象歧义')
            obj=ms[u['material_id']]; key=('M',u['material_id']); allowed={'content','parts'}
        else:
            q=qs[u['question_id']]; key=('Q',u['question_id']); obj=q
            if 'answer_index' in u:
                i=u['answer_index']
                if type(i)!=int or not 1<=i<=len(q['answers']): raise ValueError('answer_index 从 1 开始')
                obj=q['answers'][i-1]; key+= (i,); allowed=set(obj)-{'index','input_image_index','answer_code','type'}
            else:
                allowed={'question_stem','question_parts','figure_parts','score'}
        if not set(fields)<=allowed: raise ValueError('patch 不支持结构/身份修改；请重新 assemble')
        for k,v in fields.items():
            if (*key,k) in seen: raise ValueError('同一字段重复修订')
            seen.add((*key,k))
            if k in ('parts','question_parts','figure_parts','answer_parts'):
                if not isinstance(v,list): raise ValueError('分块须为数组')
                v=[resolve(p,regions,sizes,answer_slot=k=='answer_parts') if 'region_id' in p else p for p in v]
            obj[k]=v
            if k=='answer_parts' and v: obj['input_image_index']=v[0]['input_image_index']
    return result


def review_plan(old, new, changed, sizes):
    """Suggested local compare views including old and new geometry. Group overlapping neighborhoods only."""
    areas=[]
    for key in changed:
        if new[key]['kind']!='geometry': continue
        for src in (old.get(key,{}),new[key]):
            for part in src.get('parts',[]):
                p=part['input_image_index']; x,y,r,b=part['bbox']; w,h=sizes[p]
                pad=max(12,min(100,b-y)); box=[max(0,x-pad),max(0,y-pad),min(w,r+pad),min(h,b+pad)]
                merged=[]
                for n,prev in areas:
                    if n==p and box[0]<prev[2] and prev[0]<box[2] and box[1]<prev[3] and prev[1]<box[3]:
                        box=[min(box[0],prev[0]),min(box[1],prev[1]),max(box[2],prev[2]),max(box[3],prev[3])]
                    else: merged.append((n,prev))
                areas=merged+[(p,box)]
    return [{'mode':'compare','input_image_index':p,'region':box} for p,box in sorted(areas)]
