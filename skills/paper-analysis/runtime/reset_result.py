"""校验单 Agent 生成的正式草稿，展开证据引用并保留实际复核记录。"""
from collections import defaultdict
from itertools import combinations
import re

from tools import evidence_v43, paper
from answer_sources import check_answer_source, check_card_position
from shared_answer_regions import split_shared_answer_regions


ANSWER_STEM_MARKER = re.compile(r"【(?:第([0-9]+))?作答位】")


ANSWER_DEFAULTS={
    "answer_code":"","score":None,"correct_rule":"","fallibility_error_analysis":"",
    "solve_thought":"","knowledge_points":[],"choice_options":[],"score_points":[],"material_ids":[],
}


def essay_blank_errors(answer):
    """作文作答项的留空约束同时用于校验和判断是否允许补主问题题型。"""
    for key in ("answer_code", "standard_answer", "correct_rule", "fallibility_error_analysis", "solve_thought"):
        if answer.get(key) != "":
            yield key, "作文作答位此字段须为空字符串"
    for key in ("knowledge_points", "choice_options", "score_points"):
        if answer.get(key) != []:
            yield key, "作文作答位此字段须为空数组"


def missing_essay_type(question):
    """仅当原稿已有完整一致的作文依据且主问题没有 type 键时，允许显式补写。"""
    answers = question.get("answers")
    if ("type" in question or not isinstance(answers, list) or len(answers) != 1
            or not isinstance(answers[0], dict) or answers[0].get("type") != "作文题"):
        return False
    answer = answers[0]
    return (type(answer.get("index")) is int and answer["index"] == 1
            and "answer_source" not in answer
            and not any(paper.essay_errors({**question, "type": "作文题"}))
            and not any(essay_blank_errors({**ANSWER_DEFAULTS, **answer})))


def resolve_model_part(part, registry, sizes, *, answer_slot=False):
    """解析草稿的候选或裁片引用，直接原图坐标由调用方按其场景校验。"""
    ref = {key: value for key, value in part.items() if key not in {"input_image_index", "bbox"}}
    if "ref" in ref:
        if set(ref) != {"ref"}:
            raise ValueError("短候选 ref 不可混用其它引用形式")
        ref = evidence_v43.short_ref(ref["ref"], registry)
    if "region_id" in ref:
        return paper.resolve_part(ref, registry, sizes, answer_slot=answer_slot)
    if ref:
        raise ValueError("坐标分块只可填写 input_image_index、bbox 或有效证据引用")
    return None


def normalize(raw,sizes,policy,registry,lines,*,card_mode=False,answer_page_count=0):
    """校验并展开草稿，拆分共享作答区，返回正式视图、核查信息及拆分记录。"""
    issues=[]
    hints=[]
    answers={}
    exact_frames=defaultdict(set)

    def problem(path,reason):
        issues.append({"path":path,"reason":str(reason)})

    def record(obj,path,required,optional=()):
        if not isinstance(obj,dict):
            problem(path,"须为对象")
            return {}
        for key in sorted(set(required)-obj.keys()):problem(f"{path}.{key}","缺少字段")
        for key in sorted(obj.keys()-set(required)-set(optional)):problem(f"{path}.{key}","非正式字段或有效引用")
        return obj.copy()

    def sequence(value,path):
        if not isinstance(value,list):
            problem(path,"须为数组")
            return []
        return value

    def parts(value,path,answer_key=None):
        """解析来源证据并检查显式声明与来源坐标一致。"""
        result=[]
        for index,part in enumerate(sequence(value,path)):
            field=f"{path}[{index}]"
            try:
                if not isinstance(part,dict):raise ValueError("坐标分块须为对象")
                binding = resolve_model_part(part, registry, sizes, answer_slot=answer_key is not None)
                if binding is not None:
                    image=binding["input_image_index"]
                    bbox=binding["bbox"]
                    if "input_image_index" in part and (type(part["input_image_index"]) is not int or part["input_image_index"]!=image):
                        problem(f"{field}.input_image_index",f"与来源证据的输入原图 {image} 冲突")
                    if "bbox" in part and (not paper.frame(part["bbox"],sizes[image]) or part["bbox"]!=bbox):
                        problem(f"{field}.bbox",f"与来源证据的原图坐标 {bbox} 冲突")
                else:
                    image=part.get("input_image_index")
                    if type(image) is not int or image not in sizes:
                        problem(f"{field}.input_image_index",f"须为 1–{len(sizes)} 的输入原图整数索引")
                        continue
                    bbox=part.get("bbox")
                    if not paper.frame(bbox,sizes[image]):
                        problem(f"{field}.bbox",f"须为输入原图 {image} 尺寸内的整数像素框")
                        continue
                resolved = {"input_image_index":image,"bbox":bbox}
                if answer_key is not None and (reason := paper.answer_height_error(resolved)):
                    qid, slot = answer_key
                    problem(f"{field}.bbox", f"题 {qid} 第 {slot} 个作答位{reason}")
                result.append(resolved)
            except (ValueError,TypeError,KeyError) as exc:
                problem(field,exc)
        return result

    def text(obj,key,path):
        # 明确抄录的正文优先，不再解析同一字段下面的备用 OCR 引用。
        if key in obj:obj.pop("text_refs",None)
        if "text_refs" in obj:
            blocked = False
            for i,ref in enumerate(sequence(obj["text_refs"],f"{path}.text_refs")):
                binding=ref.get("input_image_index") if isinstance(ref,dict) else None
                if type(binding) is not int or binding not in sizes:
                    problem(f"{path}.text_refs[{i}].input_image_index",f"须为 1–{len(sizes)} 的输入原图整数索引")
                    blocked = True
                    continue
                ids = ref.get("line_ids")
                if not isinstance(ids, list) or not ids or any(not paper.nonempty(line_id) for line_id in ids):
                    problem(f"{path}.text_refs[{i}].line_ids", "须为非空的 OCR 行编号数组")
                    blocked = True
                    continue
                missing = [line_id for line_id in ids if line_id not in lines.get(binding, {})]
                if missing:
                    action = ("可按图序调用 collect_input_aux_evidence，或直接填写已核对的文字"
                              if binding not in lines else "核对 OCR 行编号，或直接填写已核对的文字")
                    problem(f"{path}.text_refs[{i}].line_ids",
                            f"第 {binding} 张原图缺少 OCR 行：{', '.join(missing)}。{action}")
                    blocked = True
            if blocked:
                return
        try:evidence_v43.expand_text(obj,key,lines)
        except (ValueError,TypeError,KeyError) as exc:problem(f"{path}.text_refs",exc)
        if not isinstance(obj.get(key),str):problem(f"{path}.{key}","须为字符串或可解析的 text_refs")

    obj=record(raw,"$",("subject","materials","input_images"),("question_groups",))
    subject=obj.get("subject")
    if not isinstance(subject,str) or subject not in paper.SUBJECTS:
        problem("subject","须为约定学科，无法判断时填「未知」")
        subject="未知"
    materials=[]
    ids=set()
    for i,m in enumerate(sequence(obj.get("materials"),"materials")):
        path=f"materials[{i}]"
        m=record(m,path,("id","parts"),("content","text_refs"))
        text(m,"content",path)
        mid=m.get("id")
        if not paper.nonempty(mid) or mid in ids:problem(f"{path}.id","须为全卷唯一的非空字符串")
        else:ids.add(mid)
        m["parts"]=parts(m.get("parts"),f"{path}.parts")
        if not policy.material_boxes and m["parts"]:problem(f"{path}.parts","本轮关闭了材料框，须填 []")
        if policy.material_boxes and not card_mode and not m["parts"]:problem(f"{path}.parts","本轮须覆盖材料区域")
        materials.append(m)
    input_images=[]
    number=0
    raw_input_images=sequence(obj.get("input_images"),"input_images")
    if len(raw_input_images)!=len(sizes):problem("input_images",f"须覆盖全部 {len(sizes)} 张原图，包括无题页")
    for i,pg in enumerate(raw_input_images,1):
        path=f"input_images[{i-1}]"
        pg=record(pg,path,("input_image_index","questions"))
        if type(pg.get("input_image_index")) is not int or pg["input_image_index"]!=i:problem(f"{path}.input_image_index",f"须为原图序号 {i}")
        questions=[]
        for j,q in enumerate(sequence(pg.get("questions"),f"{path}.questions")):
            qp=f"{path}.questions[{j}]"
            number+=1
            q=record(q,qp,("id","input_image_index","question_code","question_parts","answers"),
                     ("question_stem","text_refs","score","figure_parts","type",*paper.ESSAY_FIELDS))
            text(q,"question_stem",qp)
            if not paper.nonempty(q.get("question_stem")):problem(f"{qp}.question_stem","须有卷面题干")
            if type(q.get("id")) is not int or q["id"]!=number:problem(f"{qp}.id",f"须按全卷阅读顺序编号为 {number}")
            if type(q.get("input_image_index")) is not int or q["input_image_index"]!=i:problem(f"{qp}.input_image_index",f"须等于题目所属定位图 {i}")
            if not isinstance(q.get("question_code"),str):problem(f"{qp}.question_code","须为字符串，无印刷题号填空字符串")
            q.setdefault("score",None)
            try:paper.check_score(q,f"{qp}.score")
            except ValueError as exc:problem(f"{qp}.score",exc)
            q["question_parts"]=parts(q.get("question_parts"),f"{qp}.question_parts")
            q["figure_parts"]=parts(q.get("figure_parts",[]),f"{qp}.figure_parts")
            # 答题卡可能只有作答区，题干和材料来自试卷文本，不能补入试卷框。
            if not policy.question_boxes and q["question_parts"]:
                problem(f"{qp}.question_parts","本轮关闭了题干框，须填 []")
            if not card_mode and policy.question_boxes and not q["question_parts"]:
                problem(f"{qp}.question_parts","须给出题干框")
            if not card_mode and q["question_parts"] and q["question_parts"][0]["input_image_index"]!=i:
                problem(f"{qp}.question_parts[0].input_image_index","题干首分块须在题目起始原图")
            composition=q.get("type")=="作文题"
            if type(q.get("id")) is int and q["id"] == number and missing_essay_type(q):
                # 只给出可提交的更新，校验与导出均不能悄悄补值，也不要误要求作文提供答案来源。
                issues.append({"path": f"{qp}.type", "code": "missing_essay_type",
                               "reason": "作文主问题缺少 type。核对题意后将 update 放入 patch_draft 的 updates 数组。",
                               "update": {"question_id": number, "question_fields": {"type": "作文题"}}})
                composition = True
            else:
                for field,reason in paper.essay_errors(q):
                    problem(f"{qp}.{field}",reason)
            raw_answers=q.get("answers")
            if composition and (not isinstance(raw_answers,list) or len(raw_answers)!=1):
                actual=(str(len(raw_answers)) if isinstance(raw_answers,list)
                        else type(raw_answers).__name__ if "answers" in q else "缺失")
                problem(f"{qp}.answers",f"作文题必须保留 1 个作答单位，实际为 {actual}；"
                        "无书写区时仍保留 answer，并令 answer_parts=[]")
            result_answers=[]
            required = ["index", "input_image_index", "type", "answer_stem", "standard_answer", "answer_parts"]
            if card_mode:
                required.extend(("answer_position_type", "option_codes", "answer_location_desc"))
            if answer_page_count and not composition:
                required.append("answer_source")
            for k,a in enumerate(sequence(raw_answers,f"{qp}.answers"),1):
                ap=f"{qp}.answers[{k-1}]"
                a={**ANSWER_DEFAULTS,**record(a,ap,required,ANSWER_DEFAULTS)}
                if card_mode:
                    if "answer_location_desc" in a and not paper.nonempty(a["answer_location_desc"]):
                        problem(f"{ap}.answer_location_desc", "须用非空字符串描述该项在答题卡上的实际位置")
                    try:
                        check_card_position(a)
                    except ValueError as exc:
                        problem(ap, exc)
                matched = False
                if answer_page_count and not composition and "answer_source" in a:
                    try:
                        matched = check_answer_source(a.pop("answer_source"), a, answer_page_count)
                    except ValueError as exc:
                        problem(f"{ap}.answer_source", exc)
                if type(a.get("index")) is not int or a["index"]!=k:problem(f"{ap}.index",f"须为 {k}")
                for key in ("type","standard_answer","answer_code","correct_rule","fallibility_error_analysis","solve_thought"):
                    if not isinstance(a.get(key),str):problem(f"{ap}.{key}","须为字符串")
                if "answer_stem" in a:
                    stem=a["answer_stem"]
                    if not isinstance(stem,str):
                        problem(f"{ap}.answer_stem","须为字符串")
                    elif not stem.strip():
                        hints.append({"path":f"{ap}.answer_stem","reason":"请填写可见局部原文；原文未提供时写「作答说明：」及卷面可确认的要求"})
                    else:
                        markers = ANSWER_STEM_MARKER.findall(stem)
                        if len(markers) > 1:
                            problem(f"{ap}.answer_stem", "当前作答单位最多使用一个作答位标记")
                        elif markers and markers[0] and markers[0] != str(k):
                            problem(f"{ap}.answer_stem", f"标记编号须与作答索引一致，当前应为【第{k}作答位】")
                        if stem.strip() == "作答说明：":
                            problem(f"{ap}.answer_stem", "作答说明须包含卷面可确认的要求")
                if composition:
                    for field, reason in essay_blank_errors(a):
                        problem(f"{ap}.{field}", reason)
                if isinstance(a.get("type"),str) and isinstance(a.get("standard_answer"),str):
                    try:
                        paper.check_answer_details(a, ap, subject, allow_missing_choice_options=True,
                                                   matched_reference=matched)
                        a["score_points"] = paper.score_points_with_defaults(a["score_points"])
                        if not matched and any(point["score"] is not None for point in a["score_points"]):
                            problem(f"{ap}.score_points", "未命中答案卷，得分点的 score 须填 null")
                    except (TypeError,ValueError) as exc:problem(ap,exc)
                try:paper.check_score(a,f"{ap}.score")
                except ValueError as exc:problem(f"{ap}.score",exc)
                refs=sequence(a["material_ids"],f"{ap}.material_ids")
                if any(not isinstance(ref,str) or ref not in ids for ref in refs):
                    problem(f"{ap}.material_ids","含未登记材料 ID")
                elif len(set(refs))!=len(refs):problem(f"{ap}.material_ids","材料 ID 重复")
                a["answer_parts"]=parts(a.get("answer_parts"),f"{ap}.answer_parts",answer_key=(number,k))
                if card_mode and a.get("answer_position_type") == "answer_sheet_option" and not a["answer_parts"]:
                    problem(f"{ap}.answer_parts", "卡上已有填涂选项，须框选本题完整填涂区域")
                expected=a["answer_parts"][0]["input_image_index"] if a["answer_parts"] else i
                if type(a.get("input_image_index")) is not int or a["input_image_index"]!=expected:
                    problem(f"{ap}.input_image_index",f"须为首分块原图页码，无框取所属题目页码，本项为 {expected}")
                box_keys=[(p["input_image_index"],tuple(p["bbox"])) for p in a["answer_parts"]]
                if len(box_keys)!=len(set(box_keys)):problem(f"{ap}.answer_parts","同一答案中有重复分块")
                answers[number,k]=(a,ap,composition)
                result_answers.append(a)
            if card_mode:
                if not result_answers:
                    problem(f"{qp}.answers", "答题卡题目至少保留一个作答项")
                first = next((a["answer_parts"][0] for a in result_answers if a["answer_parts"]), None)
                if first and first["input_image_index"] != i:
                    problem(f"{qp}.input_image_index", "题目须归入首个实际作答区所在的答题卡页")
            questions.append({**q,"answers":result_answers})
        input_images.append({**pg,"questions":questions})
    question_groups = obj.get("question_groups", [])
    for path, reason in paper.question_group_errors(question_groups, range(1, number + 1)):
        problem(path, reason)
    result={"subject":subject,"materials":materials,"input_images":input_images,"question_groups":question_groups}
    audit=[]
    if not issues:
        replacements,audit=split_shared_answer_regions(result)
        for key,parts in replacements.items():
            answer=answers[key][0]
            answer["answer_parts"]=parts
            answer["input_image_index"]=parts[0]["input_image_index"]
        for event in audit:
            if event["status"]=="invalid":
                key=(event["question_id"],event["answer_indexes"][0])
                problem(answers[key][1]+".answer_parts",f"题 {key[0]} 作答 {event['answer_indexes']}：{event['reason']}")
    for owner,(answer,_,_) in answers.items():
        for part in answer["answer_parts"]:
            exact_frames[part["input_image_index"],tuple(part["bbox"])].add(owner)
    shared=[tuple(sorted(owners)) for owners in exact_frames.values() if len(owners)>1]
    for owners in dict.fromkeys(shared):
        hints.append({"path":"shared_areas","reason":"多个答案使用相同实框，请核对实际共享关系","answers":owners})
    return result,issues,hints,answers,shared,audit


def review_errors(review,sizes,registry,answers,shared):
    """校验原图覆盖、已确认的输入限制及可交付性；结构通过后保留输入限制作为复核记录。"""
    problems=[]

    def error(path,reason):
        problems.append({"path":path,"reason":reason})

    if not isinstance(review,dict):return [{"path":"review","reason":"须为对象"}]
    def rows(key):
        value=review.get(key,[])
        if not isinstance(value,list) or any(not isinstance(row,dict) for row in value):
            error(f"review.{key}","须为对象数组")
            return []
        return value
    input_images=rows("input_images")
    if len(input_images)!=len(sizes):
        error("review.input_images","须按原图页序覆盖全部原图")
    for i,row in enumerate(input_images):
        if type(row.get("input_image_index")) is not int or row["input_image_index"]!=i+1 or i+1 not in sizes:
            error(f"review.input_images[{i}].input_image_index",f"须填写当前原图索引 {i+1}，不得重排或重复")
        if not paper.nonempty(row.get("coverage_evidence")):error(f"review.input_images[{i}].coverage_evidence","须填写实际原图核查依据")
        if (not isinstance(ids:=row.get("evidence_ids",[]),list)
                or any(not isinstance(eid,str) or eid not in registry for eid in ids)):
            error(f"review.input_images[{i}].evidence_ids","含无效或缺失的本轮 E ID")
    limitations = rows("input_limitations")
    for i,row in enumerate(limitations):
        path=f"review.input_limitations[{i}]"
        for key in ("scope","missing","evidence"):
            if not paper.nonempty(row.get(key)):
                error(f"{path}.{key}","须填写非空的受影响范围、缺失内容或实际核查依据")
        indices=row.get("input_image_indices")
        if (not isinstance(indices,list) or not indices
                or any(type(index) is not int or index not in sizes for index in indices)
                or len(set(indices))!=len(indices)):
            error(f"{path}.input_image_indices","须填写核查过的本轮原图索引，不可重复")
    if not limitations and any(a["type"]=="选择题" and not a["choice_options"] and a["standard_answer"].strip()
                               for a, _, _ in answers.values()):
        error("review.input_limitations","选择题有标准答案但无选项时，须记录缺少选项的题目范围和原图依据")
    for i,row in enumerate(rows("unresolved")):
        error(f"review.unresolved[{i}]",f"{row.get('path','')} {row.get('reason','尚有未解决问题')}")

    def answer_key(row):
        q,a=row.get("question_id"),row.get("answer_index")
        return (q,a) if type(q) is int and type(a) is int else None

    for field,expected in (
        ("no_answer_area",{key for key,(a,_,_) in answers.items() if not a["answer_parts"]}),
        ("missing_answer_evidence",{key for key,(a,_,composition) in answers.items()
                                   if not composition and not a.get("standard_answer","").strip()}),
    ):
        actual=set()
        for i,row in enumerate(rows(field)):
            key=answer_key(row)
            if key not in expected or key in actual or not paper.nonempty(row.get("evidence")):
                error(f"review.{field}[{i}]","须填写相应题目 ID、作答索引与非空的实际证据，且不能重复")
            else:actual.add(key)
        for key in sorted(expected-actual):
            suffix="answer_parts" if field=="no_answer_area" else "standard_answer"
            error(f"{answers[key][1]}.{suffix}",f"空值须在 review.{field} 登记依据（题 {key[0]}，作答 {key[1]}）")
    covered_pairs=set()
    for i,row in enumerate(rows("shared_areas")):
        raw=row.get("answers")
        keys=[answer_key(item) for item in raw if isinstance(item,dict)] if isinstance(raw,list) else []
        if (len(keys)<2 or len(keys)!=len(raw) or len(set(keys))!=len(keys)
                or any(key not in answers for key in keys) or not paper.nonempty(row.get("evidence"))):
            error(f"review.shared_areas[{i}]","须登记至少两个不同的正式作答 ID 和实际共享依据")
        else:covered_pairs.update(combinations(sorted(keys),2))
    for owners in dict.fromkeys(shared):
        if any(pair not in covered_pairs for pair in combinations(owners,2)):
            error("review.shared_areas",f"相同实框须核对并记录共享依据：{owners}")
    return problems
