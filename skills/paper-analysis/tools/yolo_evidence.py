"""Optional page detector; evidence only, never creates logical answer slots."""
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from tools import evidence_registry, input_images, mineru_evidence

ROUTE = '/model-svc/svc/infer_all/get_page_detect_boxes'
KINDS = {0: ('bracket', 'B'), 5: ('underline', 'U'), 6: ('answer_sheet_option', 'O')}


def endpoint_url(address):
    u = urlsplit(address)
    if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError('YOLO URL must be an HTTP(S) service prefix')
    base = address.rstrip('/')
    return base if base.endswith(ROUTE) else base + ROUTE


def metadata(image):
    # 沿用 RemoteWrapper 的 ndarray 元数据，shape 使用 EXIF 校正后的 RGB 尺寸。
    defaults = {'rgb_image': {'type':'ndarray','dtype':'uint8','shape':[image.height,image.width,3],'mode':'RGB'},
                'cls_ids': {'type':'json'}}
    raw = os.environ.get('PAPER_ANALYSIS_YOLO_META_JSON')
    if raw:
        override = json.loads(raw)
        if not isinstance(override,dict) or set(override)-defaults.keys():
            raise ValueError('YOLO_META_JSON must contain rgb_image and/or cls_ids objects')
        for key, value in override.items():
            if not isinstance(value,dict): raise ValueError('YOLO metadata override must be an object')
            defaults[key].update(value)
        # Never allow stale dimensions or a non-RGB byte contract.
        defaults['rgb_image'].update(dtype='uint8',shape=[image.height,image.width,3])
    return defaults


def request_body(image, category):
    """按 RemoteWrapper 编码，各字段均作为 Flask request.files 的文件项。"""
    meta = metadata(image)
    boundary = uuid4().hex
    parts = []
    def field(name, filename, data, binary=False):
        disposition = f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'
        content_type = 'application/octet-stream' if binary else 'application/json'
        parts.extend([f'--{boundary}\r\n{disposition}\r\nContent-Type: {content_type}\r\n\r\n'.encode(), data, b'\r\n'])
    encode = lambda x: json.dumps(x,separators=(',',':')).encode()
    field('rgb_image__meta','rgb_image.meta',encode(meta['rgb_image']))
    field('rgb_image__bin','rgb_image.bin',image.tobytes(),True)
    field('cls_ids__meta','cls_ids.meta',encode(meta['cls_ids']))
    field('cls_ids__json','cls_ids.json',encode([category]))
    parts.append(f'--{boundary}--\r\n'.encode())
    return f'multipart/form-data; boundary={boundary}', b''.join(parts)


def parse_response(content_type, body):
    msg = BytesParser(policy=policy.default).parsebytes(('Content-Type: '+content_type+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+body)
    if not msg.is_multipart(): raise ValueError('YOLO response is not multipart')
    fields = {}
    for part in msg.iter_parts():
        name = part.get_param('name',header='content-disposition')
        if name in fields: raise ValueError('duplicate YOLO response field')
        if name: fields[name] = part.get_payload(decode=True)
    if '0__json' in fields:
        rows = json.loads(fields['0__json'])
        if not isinstance(rows,list): raise ValueError('0__json must contain a list')
        return rows
    if '0__meta' in fields:
        meta = json.loads(fields['0__meta'])
        if isinstance(meta,dict) and meta.get('type')=='list[ndarray]' and meta.get('length')==0 and meta.get('items')==[]:
            return []
        shape = meta.get('shape') if isinstance(meta,dict) else None
        if isinstance(shape,list) and shape and all(type(n) is int and n>=0 for n in shape) and 0 in shape and not fields.get('0__bin',b''):
            return []
    raise ValueError('missing 0__json or empty ndarray response')


def fetch(endpoint,image,category,timeout):
    ct, body = request_body(image,category)
    req = Request(endpoint,data=body,headers={'Content-Type':ct},method='POST')
    with urlopen(req,timeout=timeout) as r:
        body=r.read(16*1024*1024+1)
        if len(body)>16*1024*1024: raise ValueError('YOLO response exceeds 16 MiB')
        return parse_response(r.headers.get('Content-Type',''),body)


def validate_boxes(rows,size):
    if not isinstance(rows,list):
        raise ValueError('invalid YOLO boxes')
    out=[]
    for box in rows:
        if not isinstance(box,list) or len(box)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in box):
            raise ValueError('invalid YOLO box')
        if not (0<=box[0]<box[2]<=size[0] and 0<=box[1]<box[3]<=size[1]):
            raise ValueError('YOLO box outside EXIF-corrected page')
        out.append([math.floor(box[0]),math.floor(box[1]),math.ceil(box[2]),math.ceil(box[3])])
    return sorted(set(map(tuple,out)),key=lambda b:(b[1],b[0],b[3],b[2]))


def collect(address,workspace,images,workers=4,timeout=12,*,input_image_indices=None,source=None,card_mode=False):
    """按原图页序采集检测候选，card_mode 开启时额外读取或补采答题卡填涂选项组。"""
    by_page=dict(enumerate(images.values(),1))
    selected=by_page if input_image_indices is None else {index:by_page[index] for index in input_image_indices}
    started=monotonic()
    try:
        if not 1<=workers<=8 or not 1<=timeout<=60: raise ValueError('YOLO workers 1..8, timeout 1..60 seconds')
    except (ValueError,TypeError) as exc:
        return {'status':'unavailable','error':str(exc),'fallback':'visual'}
    manifest=json.loads((workspace/'inputs.json').read_text(encoding='utf-8-sig'))
    directory=workspace/'yolo'; directory.mkdir(exist_ok=True)
    def one(job):
        page,image,category=job; kind,prefix=KINDS[category]; t=monotonic()
        row={'input_image_index':page,'category':category,'kind':kind}
        attempted=False
        try:
            original=manifest[page-1]
            identity={'schema':1,'image_sha256':original['sha256'],'size':list(image.size),'category':category}
            cached=False
            local_error=None
            if source is not None:
                local=source/f'{Path(original["name"]).stem}-{category}.json'
                try:
                    record=input_images.read_evidence(local)
                    if any(record['key'][name]!=value for name,value in identity.items()):
                        raise ValueError('原图 SHA-256、尺寸、类别或格式版本不符')
                    boxes=validate_boxes(record['boxes'],image.size)
                except FileNotFoundError:
                    pass
                except (OSError,ValueError,KeyError,TypeError) as exc:
                    local_error=f'本地 YOLO 证据无效（{local.name}）：{exc}'
                else:
                    cache_key=sha256(evidence_registry.canonical({'key':identity,'boxes':boxes})).hexdigest()
                    cached=True
            if not cached:
                if not address:
                    raise ValueError(local_error or '没有本地 YOLO 证据且未配置接口')
                endpoint=endpoint_url(address)
                key={**identity,'endpoint':endpoint,'rgb_sha256':sha256(image.tobytes()).hexdigest(),'meta':metadata(image)}
                cache_key=sha256(evidence_registry.canonical(key)).hexdigest()
                cache=directory/(cache_key+'.json')
                if cache.is_file():
                    try:
                        record=json.loads(cache.read_text(encoding='utf-8'))
                        if record['key']==key:
                            boxes=validate_boxes(record['boxes'],image.size);cached=True
                    except (OSError,ValueError,KeyError,TypeError): pass
                if not cached:
                    attempted=True
                    boxes=validate_boxes(fetch(endpoint,image,category,timeout),image.size)
                    mineru_evidence.save_evidence(cache,{'key':key,'boxes':boxes})
            candidates=[{'id':f'{prefix}{page}-{i}','kind':kind,'category':category,'bbox':list(box),
                         'input_image_index':page,'bbox_role':'region_candidate'} for i,box in enumerate(boxes,1)]
            region={'input_image_index':page,'region':[0,0,*image.size],'mode':'yolo','category':category,
                    'source':'yolo_page_detector','cache_key':cache_key,'candidates':candidates}
            eid=evidence_registry.register(workspace,region)
            return {**row,'status':'available' if boxes else 'no_candidates','count':len(boxes),'evidence_id':eid,
                    'cache_hit':cached,'requests':int(attempted),'seconds':round(monotonic()-t,3)}
        except Exception as exc:
            return {**row,'status':'unavailable','error':str(exc)[:500],'fallback':'visual','requests':int(attempted),'seconds':round(monotonic()-t,3)}
    jobs = []
    for page, image in selected.items():
        jobs.extend((page, image, category) for category in (0, 5))
        # 旧版答题卡只提供括号和横线。未配置补采接口时，缺少第 6 类不影响已有证据状态。
        if card_mode:
            stem = Path(manifest[page - 1]['name']).stem
            if address or (source is not None and (source / f'{stem}-6.json').is_file()):
                jobs.append((page, image, 6))
    with ThreadPoolExecutor(max_workers=min(workers,len(jobs) or 1)) as pool:
        rows=list(pool.map(one,jobs))
    failed=sum(r['status']=='unavailable' for r in rows)
    # A page-level E index combines only successful categories, for one overlay/read.
    registry=evidence_registry.load(workspace)
    image_evidence=[]
    for page,image in selected.items():
        entries=[r for r in rows if r['input_image_index']==page]
        ids=[r['evidence_id'] for r in entries if 'evidence_id' in r]
        if not ids: continue
        candidates=[c for ident in ids for c in registry[ident]['candidates']]
        region={'input_image_index':page,'region':[0,0,*image.size],'mode':'yolo',
                'source':'yolo_page_detector','source_evidence_ids':ids,'candidates':candidates}
        image_evidence.append({'input_image_index':page,'evidence_id':evidence_registry.register(workspace,region),
                             'count':len(candidates),'categories':[r['category'] for r in entries if 'evidence_id' in r]})
    return {'status':'available' if not failed else 'partial' if failed<len(rows) else 'unavailable',
            'input_images':rows,'image_evidence':image_evidence,'requests':sum(r['requests'] for r in rows),'seconds':round(monotonic()-started,3),
            'note':'候选仅为印刷几何证据，编号不代表阅读顺序；归属、拆合、边界由原图确认。'}
