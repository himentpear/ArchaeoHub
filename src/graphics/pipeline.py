"""Incremental staging and gated promotion; never rebuild a reviewed document."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from sqlalchemy import select,delete,update
from src.db.models import Canvas,Manifest,AltoLine,AltoBlock,ReviewTask
from src.db.session import init_db,get_session
from src.graphics.models import GraphicRun,GraphicObject,GraphicFragment,GraphicCell
from src.graphics.geometry import transform_points,box_polygon,cell_source_polygon
from src.graphics.grouping import continuation_evidence,stitch_pair,table_label_key
from src.ingest.page_pipeline import atomic_json,file_hash,job_lock

ROOT=Path(__file__).resolve().parents[2]
DEFAULT_RUNTIME=ROOT/'data/processed/models/graphics-runtime/Scripts/python.exe'
DEFAULT_LAYOUT_MODEL='PP-DocLayoutV3'


def source_guard(db_path,manifest_id):
    connection=sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro',uri=True)
    h=hashlib.sha256()
    queries=[('select id,source_pdf_sha256 from manifests where id=?',),
        ('select id,scan_index,revision_no,image_storage_path from canvases where manifest_id=? order by id',),
        ('select l.id,l.raw_ocr,l.content_text,l.approved_text from alto_lines l join canvases c on c.id=l.canvas_id where c.manifest_id=? order by l.id',),
        ('select r.id,r.status,r.footnote_id,r.char_start,r.char_end from footnote_references r join canvases c on c.id=r.canvas_id where c.manifest_id=? order by r.id',)]
    for (query,) in queries:
        for row in connection.execute(query,(manifest_id,)):h.update(json.dumps(tuple(row),ensure_ascii=False).encode())
    connection.close();return h.hexdigest()


def clone_database(source,target):
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists():return
    a=sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True);b=sqlite3.connect(target)
    try:a.backup(b)
    finally:b.close();a.close()


def implementation_hash():
    h=hashlib.sha256()
    paths=[*(ROOT/'src/graphics').glob('*.py'),ROOT/'src/ocr_api.py',ROOT/'src/model_api.py']
    for path in sorted(paths):h.update(path.read_bytes().replace(b'\r\n',b'\n'))
    return h.hexdigest()


def model_fingerprint():
    """Bind page caches to downloaded weights, not only model names."""
    lock=ROOT/'data/processed/models/graphics-weights/weights-lock.json'
    return file_hash(lock) if lock.is_file() else 'unlocked'


def prepare_request(engine,manifest_id,pages,config):
    with get_session(engine) as session:
        manifest=session.get(Manifest,manifest_id)
        if manifest is None:raise LookupError('Manifest not found')
        selected=list(session.scalars(select(Canvas).where(Canvas.manifest_id==manifest_id,Canvas.scan_index.in_(pages)).order_by(Canvas.scan_index)))
        if len(selected)!=len(set(pages)):raise ValueError('Requested physical pages do not all exist')
        items=[]
        from PIL import Image
        for canvas in selected:
            with Image.open(canvas.image_storage_path) as image:w,h=image.size
            sx=w/canvas.width;sy=h/canvas.height
            lines = []
            for line, block in session.execute(select(AltoLine, AltoBlock)
                    .outerjoin(AltoBlock, AltoLine.block_id == AltoBlock.id).where(AltoLine.canvas_id == canvas.id)):
                labels = block.provenance_meta.get("ocr_layout_labels", []) if block and block.provenance_meta else []
                layout_label = labels[0] if len(labels) == 1 else None
                lines.append({'text': line.content_text,
                              'bbox': [line.x*sx, line.y*sy, (line.x+line.w)*sx, (line.y+line.h)*sy],
                              'layout_label': layout_label})
            items.append({'page':canvas.scan_index,'image_path':canvas.image_storage_path,'source_pdf':manifest.source_pdf_path,
                'pdf_page_index':canvas.pdf_page_index,'lines':lines})
        return {'config':config,'pages':items}



def stage_figure_item_groups(session, run, canvas, data, cache, scale, asset_root):
    """Store item-level visual proposals without creating or merging artifacts."""
    bundle = data.get('figure_parts') or {}
    groups = bundle.get('groups', [])
    if not groups:
        return
    from io import BytesIO
    from math import ceil, floor, isfinite
    from PIL import Image, ImageDraw
    expected = tuple(data['image_size'])
    parent_hash = data['signature']['source_hash']
    for index, group in enumerate(groups):
        views = group.get('views', [])
        slots = [str(slot) for slot in group.get('slots', [])]
        if not views or not slots or len(views) > 40:
            continue
        prepared = []
        for view in views:
            raw = view.get('bbox_source', [])
            if len(raw) != 4 or not all(isinstance(v, (int, float)) and isfinite(v) for v in raw):
                break
            x0, y0, x1, y1 = floor(raw[0]), floor(raw[1]), ceil(raw[2]), ceil(raw[3])
            if not (0 <= x0 < x1 <= expected[0] and 0 <= y0 < y1 <= expected[1]):
                break
            points = view.get('polygon_source')
            if points and (len(points) < 3 or not all(
                    len(point) == 2 and x0 <= point[0] <= x1 and y0 <= point[1] <= y1 for point in points)):
                break
            prepared.append(((x0, y0, x1, y1), points))
        if len(prepared) != len(views):
            continue
        from src.graphics.figure_parts import proven_artifact_code
        caption = str(group.get('caption') or '')
        proposed_code = group.get('artifact_no')
        code = proven_artifact_code(group)
        parent_title = str(bundle.get('title') or '')
        slot_label = '、'.join(slots)
        title = ' · '.join(part for part in (parent_title, slot_label, code) if part)
        evidence = {'kind': 'artifact_figure_candidate', 'source_page': canvas.scan_index,
                    'printed_artifact_no_candidate': code, 'rejected_artifact_no_proposal': proposed_code if not code else None,
                    'figure_slots': slots, 'source_canvas_id': canvas.id, 'source_image_hash': parent_hash,
                    'caption': caption, 'source_conflict': bool(group.get('source_conflict')),
                    'artifact_code_evidence': group.get('artifact_code_evidence'),
                    'body_reference_evidence': group.get('body_reference_evidence', []),
                    'caption_artifact_no': group.get('caption_artifact_no'),
                    'method': group.get('method'), 'requires_review': True}
        obj = GraphicObject(run_id=run.id, manifest_id=run.manifest_id, category='figure',
                            label=slot_label[:128], title=title, status='candidate', evidence=evidence)
        session.add(obj)
        session.flush()
        crop_dir = Path(cache)/'figure-item-crops'/f"{canvas.scan_index:05d}"
        crop_dir.mkdir(parents=True, exist_ok=True)
        with Image.open(canvas.image_storage_path) as full:
            if full.size != expected:
                raise ValueError('Figure item source dimensions changed')
            for part, (box, points) in enumerate(prepared):
                x0, y0, x1, y1 = box
                key = f'item-{index:03d}-{part:02d}'
                path = crop_dir/(key+'.png')
                tile = full.crop(box).convert('RGB')
                if points:
                    mask = Image.new('L', tile.size)
                    ImageDraw.Draw(mask).polygon([(x-x0, y-y0) for x, y in points], fill=255)
                    tile.putalpha(mask)
                stream = BytesIO()
                tile.save(stream, format='PNG')
                from src.io_utils import atomic_write
                atomic_write(path, stream.getvalue())
                page_polygon = points or box_polygon(box)
                polygon = transform_points(page_polygon, scale)
                xy0, yy0 = min(p[0] for p in polygon), min(p[1] for p in polygon)
                xy1, yy1 = max(p[0] for p in polygon), max(p[1] for p in polygon)
                session.add(GraphicFragment(object_id=obj.id, canvas_id=canvas.id, source_key=key, part_index=part,
                     bbox=[xy0, yy0, xy1-xy0, yy1-yy0], polygon=polygon, rotation=0,
                     transform={'crop_to_source': [[1,0,x0],[0,1,y0],[0,0,1]], 'source_to_canvas':scale},
                     source_hash=parent_hash, crop_path=publish_asset(path, Path(asset_root)/run.id) if asset_root else str(path.resolve()),
                     confidence=0, evidence={'figure_slots':slots, 'requires_review':True, 'crop_size':[x1-x0,y1-y0]}))
        session.add(ReviewTask(manifest_id=run.manifest_id, canvas_id=canvas.id, target_type='graphic_object', target_id=obj.id,
                      risk_type='graphic_structure_candidate', priority_score=.8 if not code or evidence['source_conflict'] else .65,
                      description='器物裁片候选：核对图位、器号及多视图归组；不自动合并档案。'))



def corroborate_figure_bundle(session, data, manifest_id, page):
    bundle = data.get('figure_parts') or {}
    title = bundle.get('title', '')
    if not bundle.get('groups') or not title.startswith('图') or title.startswith('图版'):
        return
    from src.graphics.figure_parts import TITLE, reconcile_body_figure_numbers
    match = TITLE.match(title)
    if not match:
        return
    rows = session.execute(select(Canvas.scan_index, AltoLine.id, AltoLine.content_text).join(
        AltoLine, AltoLine.canvas_id == Canvas.id).where(
        Canvas.manifest_id == manifest_id, Canvas.scan_index.between(max(1,page-12),page+12),
        Canvas.scan_index != page, AltoLine.content_text.contains('标本'),
        AltoLine.content_text.contains(match.group().strip())).order_by(Canvas.scan_index, AltoLine.id))
    reconcile_body_figure_numbers(bundle, [
        {'scan_index': n, 'line_id': identifier, 'text': text} for n, identifier, text in rows
    ])


def import_pages(engine,manifest_id,cache,pages,config,guard,*,incremental=False,published=False,asset_root=None):
    fingerprint=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()
    with get_session(engine) as session:
        manifest=session.get(Manifest,manifest_id)
        existing=session.scalar(select(GraphicRun).where(GraphicRun.manifest_id==manifest_id,GraphicRun.fingerprint==fingerprint))
        if existing:
            if existing.status!='complete':raise ValueError('Incomplete run exists; use another output directory to preserve it')
            if existing.config.get('source_guard')!=guard:raise ValueError('Graphic source revision changed')
            if not incremental:return existing.id
        run=existing or GraphicRun(manifest_id=manifest_id,fingerprint=fingerprint,
            config={**config,'source_guard':guard,'pages':[],'created_at':time.time()},published=published)
        session.add(run);session.flush()
        previous_pages=set(run.config.get('pages',[]))
        pending=sorted(set(pages)-previous_pages)
        if not pending:return run.id
        descriptors=[];new_fragments=set()
        classification_pending=run.metrics.get('classification_pending',0)
        illustration_grids=run.metrics.get('illustration_grids',0)
        figure_ocr_pending=run.metrics.get('figure_ocr_pending',0)
        namespace=manifest.work.metadata_json.get('source_namespace') or manifest.work_id
        for part,obj,canvas in session.execute(select(GraphicFragment,GraphicObject,Canvas).join(
                GraphicObject,GraphicFragment.object_id==GraphicObject.id).join(Canvas,GraphicFragment.canvas_id==Canvas.id).where(
                GraphicObject.run_id==run.id).order_by(Canvas.scan_index,GraphicFragment.source_key)):
            descriptors.append({'object_id':obj.id,'fragment_id':part.id,'manifest_id':manifest_id,'namespace':namespace,
                'page':canvas.scan_index,'label':obj.label,'category':obj.category,'signature':part.evidence.get('signature',{}),
                'appendix':part.evidence.get('appendix',False),'section_id':'appendix_tables' if part.evidence.get('appendix') else None,
                'continuation':part.evidence.get('continuation',False)})
        for n in pending:
            data=json.loads((cache/f'{n:05d}.json').read_text(encoding='utf8'))
            if config.get('implementation_hash') and data.get('signature',{}).get('config')!=config:
                raise ValueError('Worker cache configuration/model version mismatch; rerun the worker')
            canvas=session.scalar(select(Canvas).where(Canvas.manifest_id==manifest_id,Canvas.scan_index==n))
            for excluded in data.get('excluded_table_grids',[]):
                if excluded.get('reason')=='native_ocr_classification_pending':
                    classification_pending+=1
                    session.add(ReviewTask(manifest_id=manifest_id,canvas_id=canvas.id,target_type='canvas',target_id=canvas.id,
                        risk_type='table_classification_pending',priority_score=.8,
                        description=f'物理页 {n} 的数据表与图件分类存在模型分歧，原始裁片和版面判断已保留。'))
                else:illustration_grids+=1
            if data['signature']['source_hash']!=file_hash(Path(canvas.image_storage_path)):raise ValueError('Page image changed')
            sx=canvas.width/data['image_size'][0];sy=canvas.height/data['image_size'][1]
            scale=[[sx,0,0],[0,sy,0],[0,0,1]]
            corroborate_figure_bundle(session, data, manifest_id, n)
            stage_figure_item_groups(session, run, canvas, data, cache, scale, asset_root)
            for r in data['regions']:
                model_structure=r.get('structure',{})
                ocr_pending=model_structure.get('ocr_status')=='needs_review'
                if ocr_pending:figure_ocr_pending+=1
                obj=GraphicObject(run_id=run.id,manifest_id=manifest_id,category=r['category'],label=r.get('label',''),title=r.get('title',''),
                    evidence={'provider':config['layout_model'],'source_region':r['key'],'source_page':n,'model_structure':r.get('structure',{})})
                session.add(obj);session.flush()
                polygon=transform_points(box_polygon(r['bbox']),scale)
                fragment=GraphicFragment(object_id=obj.id,canvas_id=canvas.id,source_key=r['key'],bbox=[r['bbox'][0]*sx,r['bbox'][1]*sy,
                    (r['bbox'][2]-r['bbox'][0])*sx,(r['bbox'][3]-r['bbox'][1])*sy],polygon=polygon,rotation=r['rotation'],
                    transform={'crop_to_source':r['crop_to_source'],'source_to_canvas':scale},source_hash=r['source_hash'],
                    crop_path=publish_asset(r['crop_path'],Path(asset_root)/run.id) if asset_root else r['crop_path'],confidence=r['score'],
                    evidence={'header_rows':r.get('structure',{}).get('header_rows',0),'signature':r.get('structure',{}).get('signature',{}),
                        'continuation':r.get('continuation',False),'appendix':r.get('appendix',False),'method':r['method'],
                        'completeness':r.get('completeness',{}),'crop_size':r.get('crop_size'),
                        **({'ocr_status':'needs_review','ocr_issue':model_structure['ocr_issue']} if ocr_pending else {})})
                session.add(fragment);session.flush();new_fragments.add(fragment.id)
                for c in r.get('cells',[]):
                    visible_polygon=cell_source_polygon(c,r,data['image_size'])
                    poly=transform_points(visible_polygon,scale)
                    clipping=({'unclipped_source_polygon':c['polygon_source']}
                              if visible_polygon is not c['polygon_source'] else {})
                    session.add(GraphicCell(fragment_id=fragment.id,row_index=c['row'],column_index=c['column'],row_span=c['row_span'],column_span=c['column_span'],
                        raw_text=c.get('text',''),value_kind=c.get('value_kind','unreadable'),symbols=c.get('symbols',[]),header_path=c.get('header_path',[]),
                        anchors=[{'canvas_id':canvas.id,'scan_index':n,'polygon':poly,'source_hash':r['source_hash']}],
                        crop_path=publish_asset(c['crop_path'],Path(asset_root)/run.id) if asset_root and c.get('crop_path') else c.get('crop_path',''),
                        confidence=c.get('confidence',0),evidence={**clipping,'method':c.get('method'),'line_results':c.get('line_results',[]),
                            'ocr_engine':c.get('ocr_engine'),'confidence_available':c.get('confidence_available',True),
                            'geometry_level':c.get('geometry_level','cell'),'requires_review':bool(clipping) or c.get('requires_review',True),
                            'bbox':c.get('bbox'),'header':c.get('header',False),'header_section':c.get('header_section'),'scope':c.get('scope'),
                            'ocr_candidates':c.get('ocr_candidates',[]),'ocr_result':c.get('ocr_result'),'source_band':c.get('source_band'),
                            'source_matrix':c.get('source_matrix',False),'structure_repair':c.get('structure_repair')}))
                descriptors.append({'object_id':obj.id,'fragment_id':fragment.id,'manifest_id':manifest_id,'namespace':manifest.work.metadata_json.get('source_namespace') or manifest.work_id,
                    'page':n,'label':obj.label,'category':obj.category,'signature':fragment.evidence['signature'],'appendix':r.get('appendix',False),
                    'section_id':'appendix_tables' if r.get('appendix') else None,'continuation':r.get('continuation',False)})
                session.add(ReviewTask(manifest_id=manifest_id,canvas_id=canvas.id,target_type='graphic_object',target_id=obj.id,
                    risk_type='figure_ocr_pending' if ocr_pending else 'graphic_structure_candidate',
                    priority_score=.8 if ocr_pending else .65,
                    description='图件 OCR 未完成；原图裁片和页码已保留，请核对图内文字。' if ocr_pending
                    else '图表结构候选；请核对分类、单元格、符号和边界。'))
        session.flush()
        # Only explicit, structurally supported continuations are grouped. Raw
        # fragment rows remain unchanged, so header folding and undo are lossless.
        for i,b in enumerate(descriptors):
            if b['fragment_id'] not in new_fragments:continue
            conflicts=[]
            for a in reversed(descriptors[:i]):
                evidence=continuation_evidence(a,b)
                if not evidence['accepted']:
                    if a['label'] and table_label_key(a['label'])==table_label_key(b['label']):conflicts.append({'candidate_fragment':a['fragment_id'],**evidence})
                    continue
                source=session.get(GraphicObject,b['object_id']);target=session.get(GraphicObject,a['object_id'])
                while target.status=='superseded':target=session.get(GraphicObject,target.evidence['merged_into'])
                if target.status=='rejected':continue
                part=session.get(GraphicFragment,b['fragment_id']);part.object_id=target.id;part.part_index=b['page']
                part.evidence={**part.evidence,'fold_repeated_header':True}
                target.structure={**target.structure,'continuations':target.structure.get('continuations',[])+[{'fragment_id':part.id,**evidence}]}
                if incremental:target.revision_no+=1
                source.status='superseded';source.evidence={**source.evidence,'merged_into':target.id}
                b['object_id']=target.id
                break
            else:
                if b.get('continuation'):
                    obj=session.get(GraphicObject,b['object_id'])
                    obj.evidence={**obj.evidence,'unresolved_continuation':True,'grouping_candidates':conflicts,
                        'missing_content':'unknown; source fragments retained without synthesis'}
        # Physical assembly is a separate decision from logical continuation.
        # Repeated table headers cannot trigger this path.
        import cv2,numpy as np
        for i,b in enumerate(descriptors):
            if b['fragment_id'] not in new_fragments:continue
            for a in reversed(descriptors[:i]):
                if b['page']-a['page']!=1 or a['category']!=b['category']:continue
                if a['label'] and b['label'] and a['label']!=b['label']:continue
                target=session.get(GraphicObject,a['object_id']);source=session.get(GraphicObject,b['object_id'])
                if target.id==source.id or target.status in {'superseded','rejected'} or source.status in {'superseded','rejected'}:continue
                first=session.get(GraphicFragment,a['fragment_id']);second=session.get(GraphicFragment,b['fragment_id'])
                if any(p.evidence.get('ocr_status')=='needs_review' for p in (first,second)):continue
                first_path=target.structure.get('composite_path',first.crop_path)
                im1=cv2.imdecode(np.fromfile(first_path,np.uint8),cv2.IMREAD_COLOR)
                im2=cv2.imdecode(np.fromfile(second.crop_path,np.uint8),cv2.IMREAD_COLOR)
                image,evidence=stitch_pair(im1,im2,b['category'])
                if not evidence['accepted']:continue
                composite=cache/f'composite-{target.id}.png';cv2.imencode('.png',image)[1].tofile(composite)
                if asset_root:composite=Path(publish_asset(composite,Path(asset_root)/run.id))
                previous=target.structure.get('fragment_to_composite',{first.id:np.eye(3).tolist()})
                transforms={fid:(np.asarray(evidence['first_to_composite'])@np.asarray(matrix)).tolist() for fid,matrix in previous.items()}
                transforms[second.id]=evidence['second_to_composite']
                target.structure={**target.structure,'composite_path':str(composite.resolve()),'stitch':evidence,
                    'stitch_steps':target.structure.get('stitch_steps',[])+[evidence],'fragment_to_composite':transforms,
                    'table_structure_pending':b['category']=='table'}
                if incremental:target.revision_no+=1
                second.object_id=target.id;second.part_index=b['page'];source.status='superseded'
                source.evidence={**source.evidence,'merged_into':target.id};b['object_id']=target.id;break
        completed=sorted(previous_pages|set(pending))
        run.config={**run.config,'pages':completed}
        run.status='complete';run.metrics={'pages':len(completed),'regions':len(descriptors),
            'classification_pending':classification_pending,'illustration_grids':illustration_grids,
            'figure_ocr_pending':figure_ocr_pending};session.flush();return run.id



def attach_figure_item_candidates(data, item, cache):
    """Optional CPU pass in the application environment, never the model worker."""
    from PIL import Image
    from src.graphics.figure_parts import figure_groups
    source = Path(item['image_path'])
    digest = file_hash(source)
    if data['signature']['source_hash'] != digest:
        raise ValueError('Figure OCR source image changed')
    if not any(r.get('category') == 'figure' for r in data['regions']):
        return
    with Image.open(source) as page:
        output = figure_groups(page.convert('RGB'), item['lines'], data['regions'], source, digest)
    if output:
        data['figure_parts'] = output


def run_graphics(library,manifest_id,output,pages,*,runtime=DEFAULT_RUNTIME,layout_model=DEFAULT_LAYOUT_MODEL,complex_review=True,skip_worker=False,
                 with_vl=True,allow_api_review=False,settings_path=None,max_vl_regions=12,tables_only=False,layout_cache=None,deploy_to=None,with_figure_parts=False):
    if with_figure_parts and (deploy_to is not None or tables_only):
        raise ValueError("Figure item extraction is only supported in isolated figure staging")
    library,output=Path(library).resolve(),Path(output).resolve();output.mkdir(parents=True,exist_ok=True)
    if library==output:raise ValueError('A separate staging library is required until benchmark gates pass')
    with job_lock(output/'graphics.lock'):
        source=library/'library.db';guard=source_guard(source,manifest_id)
        clone_database(source,output/'library.db')
        if source_guard(output/'library.db',manifest_id)!=guard:
            raise ValueError('Staging source snapshot is stale; choose a new output directory before processing')
        engine=init_db('sqlite:///'+(output/'library.db').as_posix())
        try:
            from src.ocr_api import PaddleOcrClient
            from src.settings import load_settings
            config={'manifest_id':manifest_id,'layout_model':layout_model,'threads':4,'complex_review':complex_review,'implementation_hash':implementation_hash(),
                'source_revision':guard,
                'ocr':PaddleOcrClient(load_settings(settings_path)).identity,
                'weights_lock_sha256':model_fingerprint(),
                'selected_pages':sorted(set(pages)),'with_vl':with_vl,'allow_api_review':allow_api_review,'max_vl_regions':max_vl_regions}
            if tables_only:config['tables_only']=True
            if with_figure_parts:config['with_figure_parts']=True
            if layout_cache:config['layout_cache']=str(Path(layout_cache).resolve())
            request=prepare_request(engine,manifest_id,pages,config)
            atomic_json(output/'request.json',request)
            # Historical revisions must never point at overwritten crop files.
            cache_key=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()[:20]
            cache=output/'graphics-cache'/cache_key;cache.mkdir(parents=True,exist_ok=True)
            deployment_progress=None
            if deploy_to is not None:
                deploy_to=Path(deploy_to).resolve()
                deployment_progress={'workflow':'graphics','status':'recognizing','started_at':time.time(),
                    'current_manifest':manifest_id,'documents':[{'manifest_id':manifest_id,'scanned_pages':len(pages),
                        'table_pages':sorted(set(pages)),'table_regions':0}],'retry_count':0,
                    'runtime':str(Path(runtime).resolve()),'settings_path':str(Path(settings_path).resolve()) if settings_path else None}
                atomic_json(output/'progress.json',deployment_progress)
                job_id=hashlib.sha256(str(output).encode()).hexdigest()[:20]
                try:
                    with job_lock(deploy_to/'table-jobs'/f'{job_id}-worker.lock'):pass
                except OSError:pass
                else:
                    with (output/'deployment.log').open('ab') as deployment_log:
                        subprocess.Popen([sys.executable,'-u',str(ROOT/'scripts/deploy_table_batch.py'),
                            '--staging',str(output),'--library',str(deploy_to),'--watch'],cwd=ROOT,
                            stdout=deployment_log,stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            if not skip_worker:
                command=[str(runtime),str(ROOT/'src/graphics/worker.py'),'--request',str(output/'request.json'),'--output',str(cache)]
                if settings_path:command.extend(['--settings',str(settings_path)])
                with (output/'worker.log').open('w',encoding='utf8') as log:
                    for attempt in range(3 if deploy_to is not None else 1):
                        if deployment_progress is not None:
                            deployment_progress['retry_count']=attempt
                            atomic_json(output/'progress.json',deployment_progress)
                        result=subprocess.run(command,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT)
                        if result.returncode==0:break
                if result.returncode:
                    if deployment_progress is not None:
                        deployment_progress['status']='failed'
                        atomic_json(output/'progress.json',deployment_progress)
                    raise RuntimeError('Graphic worker failed; inspect staging worker.log')
            if source_guard(source,manifest_id)!=guard:raise ValueError('Source was edited during processing; keep staging and reconcile before import')
            refinements=[];router=None
            if allow_api_review:
                from src.settings import load_settings
                from src.model_router import ModelRouter
                settings=load_settings(settings_path)
                settings['DEEPSEEK_MODEL']='deepseek-flash'
                router=ModelRouter.from_settings(cache/'api-review',settings)
                router.max_calls=min(20,router.max_calls)
            request_by_page={item['page']:item for item in request['pages']}
            for n in pages:
                data=json.loads((cache/f'{n:05d}.json').read_text(encoding='utf8'))
                if with_figure_parts:attach_figure_item_candidates(data, request_by_page[n], cache)
                for region in data['regions']:
                    if region['category']!='table' or not region.get('structure',{}).get('needs_review'):continue
                    if len(refinements)>=max_vl_regions:break
                    from src.graphics.refinement import local_vl,grounded_structure_review
                    entry={'page':n,'region':region['key']}
                    if with_vl:
                        hard=sorted([c for c in region.get('cells',[]) if c.get('crop_path') and c['row']<2],key=lambda c:c.get('confidence',0))
                        crop=hard[0]['crop_path'] if hard else region['crop_path']
                        entry['local_vl_scope']='header_cell' if hard else 'table_region'
                        entry['local_vl']=local_vl(runtime,crop,cache/f'vl-{n:05d}-{region["key"]}.json')
                    if router and entry.get('local_vl',{}).get('status')!='candidate':
                        try:entry['api']=grounded_structure_review(router,region.get('cells',[]))
                        except (ValueError,RuntimeError):entry['api']={'status':'unavailable_or_unverified'}
                    refinements.append(entry)
                    region.setdefault('structure',{})['secondary_review']=entry
                atomic_json(cache/f'{n:05d}.json',data)
            atomic_json(output/'refinements.json',refinements)
            run_id=import_pages(engine,manifest_id,cache,pages,config,guard)
            with get_session(engine) as session:metrics=dict(session.get(GraphicRun,run_id).metrics)
            result={'run_id':run_id,'manifest_id':manifest_id,'library':str(output),'cache':str(cache),'status':'staged',
                    'published':False,'pages':pages,'metrics':metrics}
            if deployment_progress is not None:
                deployment_progress['status']='complete'
                deployment_progress['documents'][0]['table_regions']=sum(
                    region['category']=='table' for n in pages
                    for region in json.loads((cache/f'{n:05d}.json').read_text(encoding='utf8'))['regions'])
                atomic_json(output/'progress.json',deployment_progress)
                result['deployment']={'job_id':job_id,'status':'queued','library':str(deploy_to)}
            atomic_json(output/'graphics-job.json',result);return result
        finally:engine.dispose()


def promote(staging,production,run_id,evaluation_path):
    evaluation=json.loads(Path(evaluation_path).read_text(encoding='utf8'))
    if evaluation.get('run_id')!=run_id or not evaluation.get('passed') or not evaluation.get('annotations_complete'):
        raise ValueError('Complete, passing evaluation for this exact run is required')
    # Recompute rather than trust an edited passed flag in a report.
    from src.graphics.evaluation import evaluate
    verified=evaluate(Path(staging),run_id,Path(evaluation['annotation_path']))
    if not verified['passed']:raise ValueError('Recomputed acceptance gates failed')
    a=init_db('sqlite:///'+(Path(staging).resolve()/'library.db').as_posix())
    try:
        with get_session(a) as s:
            run=s.get(GraphicRun,run_id)
            if source_guard(Path(production)/'library.db',run.manifest_id)!=run.config['source_guard']:raise ValueError('Production source revision changed')
            from src.pipeline import _backup_database
            backup=_backup_database(Path(production).resolve())
            b=init_db('sqlite:///'+(Path(production).resolve()/'library.db').as_posix())
            try:
                with get_session(b) as target:
                    if target.get(GraphicRun,run_id):raise ValueError('Run already imported')
                    # Published partial runs coexist; page routing selects the
                    # newest published run covering that page, preserving others.
                    from sqlalchemy import inspect
                    for cls,stmt in [(GraphicRun,select(GraphicRun).where(GraphicRun.id==run_id)),
                        (GraphicObject,select(GraphicObject).where(GraphicObject.run_id==run_id)),
                        (GraphicFragment,select(GraphicFragment).join(GraphicObject).where(GraphicObject.run_id==run_id)),
                        (GraphicCell,select(GraphicCell).join(GraphicFragment).join(GraphicObject).where(GraphicObject.run_id==run_id))]:
                        for row in s.scalars(stmt):
                            values={c.key:getattr(row,c.key) for c in inspect(cls).columns}
                            if cls is GraphicRun:values['published']=True;values['metrics']=verified
                            if cls in {GraphicCell,GraphicFragment} and values.get('crop_path'):
                                values['crop_path']=publish_asset(values['crop_path'],Path(production)/'graphics'/run_id)
                            if cls is GraphicObject and values['structure'].get('composite_path'):
                                values['structure']={**values['structure'],'composite_path':publish_asset(values['structure']['composite_path'],Path(production)/'graphics'/run_id)}
                            target.add(cls(**values))
                        target.flush()
                    # Keep review provenance with the promoted records.
                    from src.db.models import Revision
                    ids=select(GraphicObject.id).where(GraphicObject.run_id==run_id)
                    for cls,stmt in [(Revision,select(Revision).where(Revision.entity_type=='graphic_object',Revision.entity_id.in_(ids))),
                        (ReviewTask,select(ReviewTask).where(ReviewTask.target_type=='graphic_object',ReviewTask.target_id.in_(ids)))]:
                        for row in s.scalars(stmt):target.add(cls(**{c.key:getattr(row,c.key) for c in inspect(cls).columns}))
            finally:b.dispose()
            return {'published':run_id,'backup':str(backup)}
    finally:a.dispose()


def publish_asset(source,directory):
    import shutil
    source=Path(source);directory=Path(directory).resolve();directory.mkdir(parents=True,exist_ok=True)
    sha=file_hash(source);destination=directory/(sha+source.suffix)
    if not destination.exists():shutil.copy2(source,destination)
    if file_hash(destination)!=sha:raise ValueError('Published asset checksum mismatch')
    return str(destination)


def unpublish(production,run_id):
    """Deactivate a graphic overlay; retain assets and all source/review records."""
    from src.pipeline import _backup_database
    production=Path(production).resolve();backup=_backup_database(production)
    engine=init_db('sqlite:///'+(production/'library.db').as_posix())
    try:
        with get_session(engine) as s:
            run=s.get(GraphicRun,run_id)
            if run is None:raise LookupError('Graphic run not found')
            run.published=False
        return {'unpublished':run_id,'backup':str(backup),'source_records_deleted':False}
    finally:engine.dispose()
