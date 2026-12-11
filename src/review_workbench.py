"""Unified queue, source context and atomic human resolutions for the review UI."""
from collections import defaultdict
from datetime import datetime, timezone
import re
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import case, func, or_, select, update

from src.db.models import Artifact, ArtifactOccurrence, AltoBlock, AltoLine, Canvas, Manifest, PlateFigure, ReviewTask, Revision
from src.region_models import ArtifactImageRegion
from src.graphics.models import GraphicCell, GraphicFragment, GraphicObject
from src.ocr_review import fingerprint
from src.review import resolve_review


RISK_LABELS = {
    'manual_ocr_review': '人工复审', 'ocr_model_review': 'AI OCR复审',
    'table_semantic_review': 'AI表格语义', 'table_automatic_checks': '表格规则核对',
    'figure_ocr_pending': '图内文字待复核', 'graphic_structure_candidate': '图表结构', 'table_structure_review': '表格结构',
    'low_mapping_confidence': '页码对应', 'missing_page_gap': '页码缺口',
    'footnote_ambiguous': '脚注歧义', 'footnote_unresolved': '脚注关联',
    'artifact_attribute_candidate': '器物属性', 'artifact_attribute_model_failure': '属性模型异常',
    'local_model_toc_review': 'AI目录复审', 'figure_crop_candidate': '器物裁片',
    'figure_crop_unresolved': '裁片定位',
    'artifact_grounding_candidate': 'AI器物定位',
    'local_document_review': '本地 LLM 文献复核', 'identifier_conflict': '器号冲突',
}
AI_RISKS = {'ocr_model_review', 'table_semantic_review', 'local_model_toc_review', 'artifact_attribute_model_failure',
            'artifact_grounding_candidate', 'local_document_review'}
SCOPES = {'all', 'ocr', 'attributes', 'footnotes', 'mapping', 'figures', 'tables', 'identifiers', 'toc'}
IDENTIFIER_TYPE = 'identifier_conflict'
IDENTIFIER_VERDICTS = {'same_object', 'different_object', 'insufficient'}


def seed_identifier_reviews(session):
    '''Project same-work spelling collisions into review tasks, without editing artifacts.'''
    from src.catalog import identifier_key

    groups = defaultdict(list)
    for art_id, work_id, number in session.execute(select(Artifact.id, Artifact.work_id, Artifact.artifact_no)):
        key = identifier_key(number)
        if key:
            groups[work_id, key].append((art_id, number))
    collisions = {key: sorted(members) for key, members in groups.items() if len(members) > 1}
    if not collisions:
        return 0
    candidate_ids = [art_id for members in collisions.values() for art_id, _ in members]
    works = {work_id for work_id, _ in collisions}
    manifests = defaultdict(list)
    for manifest_id, work_id, volume in session.execute(select(
            Manifest.id, Manifest.work_id, Manifest.volume_number).where(Manifest.work_id.in_(works)).order_by(
                Manifest.volume_number, Manifest.id)):
        manifests[work_id].append(manifest_id)
    # Scope by the manifest's actual work, not by a repeated excavation-number prefix.
    anchors = {}
    for i in range(0, len(candidate_ids), 500):
        for art_id, canvas_id, manifest_id, work_id, _, _ in session.execute(select(
                ArtifactOccurrence.artifact_id, Canvas.id, Manifest.id, Manifest.work_id,
                Manifest.volume_number, Canvas.scan_index).join(Canvas, Canvas.id == ArtifactOccurrence.canvas_id)
                .join(Manifest, Manifest.id == Canvas.manifest_id)
                .where(ArtifactOccurrence.artifact_id.in_(candidate_ids[i:i + 500]))
                .order_by(Manifest.volume_number, Canvas.scan_index, Canvas.id)):
            anchors.setdefault((art_id, work_id), (canvas_id, manifest_id))
    added = 0
    for (work_id, key), members in sorted(collisions.items()):
        choices = [{'artifact_id': art_id, 'number': number} for art_id, number in members]
        snapshot = {'work_id': work_id, 'normalized_number': key, 'members': choices}
        identity = '/'.join([work_id, key, *[art_id for art_id, _ in members]])
        task_id = str(uuid5(NAMESPACE_URL, 'archaeohub:identifier-conflict:' + identity))
        if session.get(ReviewTask, task_id):
            continue
        anchor = next((anchors[art_id, work_id] for art_id, _ in members if (art_id, work_id) in anchors), None)
        if anchor is None and not manifests.get(work_id):
            continue
        canvas_id, manifest_id = anchor or (None, manifests[work_id][0])
        numbers = '／'.join(number for _, number in members)
        session.add(ReviewTask(
            id=task_id, manifest_id=manifest_id, canvas_id=canvas_id, target_type=IDENTIFIER_TYPE,
            target_id=members[0][0], risk_type=IDENTIFIER_TYPE, priority_score=.74,
            description=f'同一报告内器号规范化后重合：{numbers}。请核对原页与出土语境，不会自动合并。',
            candidates_snapshot=[snapshot],
        ))
        added += 1
    session.flush()
    return added


def _identifier_detail(session, task, result):
    snapshot = task.candidates_snapshot[0]
    work_id = snapshot['work_id']
    pages = {}
    candidates = []
    current = True
    for member in snapshot['members']:
        artifact = session.get(Artifact, member['artifact_id'])
        candidate = {'number': member['number'], 'label': '', 'sources': []}
        candidates.append(candidate)
        if not artifact or artifact.work_id != work_id or artifact.artifact_no != member['number']:
            current = False
            continue
        candidate.update(label=artifact.name or artifact.artifact_type or artifact.artifact_no,
                         excavation_unit=artifact.excavation_unit, stratum=artifact.stratum)
        regions = defaultdict(list)
        for region, canvas in session.execute(select(ArtifactImageRegion, Canvas)
                .join(Canvas, ArtifactImageRegion.canvas_id == Canvas.id).join(Manifest, Manifest.id == Canvas.manifest_id)
                .where(ArtifactImageRegion.artifact_id == artifact.id, ArtifactImageRegion.status == 'approved',
                       Manifest.work_id == work_id).order_by(Canvas.scan_index, ArtifactImageRegion.id)):
            regions[canvas.id].append(region)
        def add_source(canvas, snippet=None, role=None, figure=None, region=None, xywh=None):
            pages.setdefault(canvas.id, page_data(canvas))
            item = {'canvas_id': canvas.id, 'scan_index': canvas.scan_index,
                    'printed_page': canvas.printed_page_label, 'snippet': snippet, 'role': role}
            if figure is not None and figure.canvas_id == canvas.id:
                item['caption'] = figure.caption_text
                item['figure_number'] = figure.figure_number
            if region is not None:
                item['crop_url'] = '/api/artifact_region_image?id=' + region.id
                item['region_revision'] = region.revision_no
                item['crop_kind'] = 'approved_region'
            elif isinstance(xywh, str) and re.fullmatch(r'[0-9]{1,8}(,[0-9]{1,8}){3}', xywh):
                x, y, w, h = map(int, xywh.split(','))
                if 0 < w <= canvas.width - x and 0 < h <= canvas.height - y:
                    item['crop_url'] = f'/iiif/image/{canvas.manifest_id}/{canvas.scan_index}/{x},{y},{w},{h}/max/0/default.jpg'
                    item['crop_kind'] = 'occurrence_location'
            candidate['sources'].append(item)
        for occurrence, canvas, figure in session.execute(select(ArtifactOccurrence, Canvas, PlateFigure)
                .join(Canvas, Canvas.id == ArtifactOccurrence.canvas_id).join(Manifest, Manifest.id == Canvas.manifest_id)
                .outerjoin(PlateFigure, PlateFigure.id == ArtifactOccurrence.plate_figure_id)
                .where(ArtifactOccurrence.artifact_id == artifact.id, Manifest.work_id == work_id)
                .order_by(Manifest.volume_number, Canvas.scan_index, ArtifactOccurrence.id)):
            add_source(canvas, occurrence.context_snippet, occurrence.role, figure,
                       regions.get(canvas.id, [None])[0], occurrence.target_xywh)
        seen = {source.get('crop_url') for source in candidate['sources']}
        for canvas_id, same_page in regions.items():
            for region in same_page:
                if '/api/artifact_region_image?id=' + region.id not in seen:
                    add_source(session.get(Canvas, canvas_id), role=region.media_type, region=region)
    result.update(identifier_candidates=candidates, pages=list(pages.values()),
                  source_available=current and all(candidate['sources'] for candidate in candidates))
    return result



def origin_for(risk):
    if risk in AI_RISKS:
        return 'ai'
    return 'manual' if risk.startswith('manual') else 'system'


def task_token(task):
    return fingerprint({
        'id': task.id, 'status': task.status, 'description': task.description,
        'target_type': task.target_type, 'target_id': task.target_id,
        'candidates': task.candidates_snapshot,
    })


def timestamp(value):
    if value is None:
        return None
    return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()


def summary(task, page, manifest):
    return {
        'id': task.id, 'manifest_id': task.manifest_id, 'document': manifest.work.title,
        'canvas_id': task.canvas_id, 'scan_index': page.scan_index if page else None,
        'printed_page': page.printed_page_label if page else None,
        'risk': task.risk_type, 'risk_label': RISK_LABELS.get(task.risk_type, task.risk_type),
        'origin': origin_for(task.risk_type), 'status': task.status,
        'description': task.description, 'target_type': task.target_type, 'target_id': task.target_id,
        'priority': task.priority_score, 'reviewer': task.reviewer,
        'created_at': timestamp(task.created_at), 'resolved_at': timestamp(task.resolved_at),
    }


def review_queue(session, *, manifest='all', status='pending', origin='all', scope='ocr', q='', offset=0, limit=40):
    if scope not in SCOPES or origin not in {'all', 'ai', 'system', 'manual'}:
        raise ValueError('Invalid review queue filter')
    if status not in {'all', 'pending', 'in_review', 'approved', 'rejected'}:
        raise ValueError('Invalid review status')
    if offset < 0 or not 1 <= limit <= 100 or len(q) > 200:
        raise ValueError('Invalid review queue page or search')
    filters = []
    if manifest != 'all':
        filters.append(ReviewTask.manifest_id == manifest)
    if scope == 'ocr':
        filters.append(or_(ReviewTask.target_type.in_(['alto_line', 'graphic_cell', 'graphic_object', 'ocr', 'line', 'table']),
                           ReviewTask.risk_type == 'manual_ocr_review'))
    elif scope == 'tables':
        filters.append(or_(ReviewTask.target_type == 'table',
                           ReviewTask.risk_type.in_(['table_semantic_review', 'table_automatic_checks', 'table_structure_review']),
                           (ReviewTask.target_type == 'graphic_object') & ReviewTask.target_id.in_(
                               select(GraphicObject.id).where(GraphicObject.category == 'table')),
                           (ReviewTask.target_type == 'graphic_cell') & ReviewTask.target_id.in_(select(GraphicCell.id)
                               .join(GraphicFragment, GraphicCell.fragment_id == GraphicFragment.id)
                               .join(GraphicObject, GraphicFragment.object_id == GraphicObject.id)
                               .where(GraphicObject.category == 'table'))))
    elif scope == 'figures':
        filters.append(or_(ReviewTask.target_type.in_(['figure', 'artifact_grounding']),
                           ReviewTask.risk_type.in_(['figure_ocr_pending', 'figure_crop_candidate', 'figure_crop_unresolved']),
                           (ReviewTask.target_type == 'graphic_object') & ReviewTask.target_id.in_(
                               select(GraphicObject.id).where(GraphicObject.category != 'table'))))
    elif scope != 'all':
        scope_types = {
            'attributes': ['artifact_attribute', 'artifact'], 'footnotes': ['footnote', 'footnote_reference', 'footnote_page'],
            'mapping': ['page_mapping', 'missing_page_gap'], 'identifiers': [IDENTIFIER_TYPE], 'toc': ['toc_structure'],
        }
        filters.append(ReviewTask.target_type.in_(scope_types[scope]))
    origin_expression = case(
        (ReviewTask.risk_type.in_(AI_RISKS), 'ai'),
        (ReviewTask.risk_type.startswith('manual'), 'manual'), else_='system',
    )
    if origin != 'all':
        filters.append(origin_expression == origin)
    if q:
        filters.append(or_(ReviewTask.description.contains(q, autoescape=True),
                           ReviewTask.id.contains(q, autoescape=True), ReviewTask.target_id.contains(q, autoescape=True)))
    counts = dict(session.execute(select(ReviewTask.status, func.count()).where(*filters).group_by(ReviewTask.status)).all())
    selected = filters + ([] if status == 'all' else [ReviewTask.status == status])
    total = session.scalar(select(func.count()).select_from(ReviewTask).where(*selected))
    rows = session.execute(select(ReviewTask, Canvas, Manifest).outerjoin(
        Canvas, ReviewTask.canvas_id == Canvas.id).join(Manifest, ReviewTask.manifest_id == Manifest.id).where(
        *selected).order_by(ReviewTask.priority_score.desc(), ReviewTask.created_at.desc(), ReviewTask.id).offset(offset).limit(limit))
    return {'items': [summary(*row) for row in rows], 'total': total, 'offset': offset, 'limit': limit, 'counts': counts}


def page_data(page):
    return {
        'id': page.id, 'scan_index': page.scan_index, 'printed_page': page.printed_page_label,
        'width': page.width, 'height': page.height, 'revision': page.revision_no,
        'image_url': f'/iiif/image/{page.manifest_id}/{page.scan_index}/full/max/0/default.jpg',
    }


def review_detail(session, identifier):
    task = session.get(ReviewTask, identifier)
    if task is None:
        raise LookupError('Review task not found')
    page = session.get(Canvas, task.canvas_id) if task.canvas_id else None
    manifest = session.get(Manifest, task.manifest_id)
    result = {**summary(task, page, manifest), 'token': task_token(task), 'units': [], 'pages': [],
              'suggestions': [], 'editor_kind': None, 'object_id': None, 'object_revision': None, 'object_category': None,
              'source_available': True, 'snapshot': task.candidates_snapshot,
              'resolution_note': task.resolution_note, 'special_action': None}
    if task.target_type == IDENTIFIER_TYPE:
        _identifier_detail(session, task, result)
    cell = session.get(GraphicCell, task.target_id) if task.target_type == 'graphic_cell' else None
    fragment = session.get(GraphicFragment, cell.fragment_id) if cell else None
    obj = session.get(GraphicObject, fragment.object_id if fragment else task.target_id) if (
        fragment or task.target_type == 'graphic_object') else None
    if (task.target_type == 'graphic_cell' and cell is None) or (task.target_type == 'graphic_object' and obj is None):
        result['source_available'] = False
    if obj:
        result.update(object_id=obj.id, object_revision=obj.revision_no, object_status=obj.status, object_category=obj.category)
        result['source_available'] = obj.status not in {'rejected', 'superseded'}
        rows = session.execute(select(GraphicCell, GraphicFragment, Canvas).join(
            GraphicFragment, GraphicCell.fragment_id == GraphicFragment.id).join(
            Canvas, GraphicFragment.canvas_id == Canvas.id).where(GraphicFragment.object_id == obj.id).order_by(
            GraphicFragment.part_index, GraphicCell.row_index, GraphicCell.column_index))
        pages = {source_page.id: page_data(source_page) for source_page in session.scalars(
            select(Canvas).join(GraphicFragment, GraphicFragment.canvas_id == Canvas.id)
            .where(GraphicFragment.object_id == obj.id).order_by(GraphicFragment.part_index))}
        if not pages and page:
            pages[page.id] = page_data(page)
        for source, part, source_page in rows:
            pages[source_page.id] = page_data(source_page)
            if cell and source.id != cell.id:
                continue
            points = [point for anchor in source.anchors for point in anchor.get('polygon', [])] or part.polygon
            bbox = [min(point[0] for point in points), min(point[1] for point in points),
                    max(point[0] for point in points), max(point[1] for point in points)] if points else [
                        part.bbox[0], part.bbox[1], part.bbox[0] + part.bbox[2], part.bbox[1] + part.bbox[3]]
            result['units'].append({
                'id': source.id, 'kind': 'cell', 'canvas_id': source_page.id, 'bbox': bbox,
                'raw': source.raw_text, 'text': source.corrected_text if source.corrected_text is not None else source.raw_text,
                'row': source.row_index, 'column': source.column_index,
                'label': f'物理页 {source_page.scan_index} · 第{source.row_index + 1}行 第{source.column_index + 1}列',
                'geometry_level': source.evidence.get('geometry_level', 'cell'),
            })
        if obj.evidence.get('kind') == 'artifact_figure_candidate':
            slots = '、'.join(obj.evidence.get('figure_slots', []))
            code = obj.evidence.get('printed_artifact_no_candidate')
            caption = obj.evidence.get('caption') or ''
            result['figure_evidence'] = obj.evidence
            for view in session.scalars(select(GraphicFragment).where(
                    GraphicFragment.object_id == obj.id).order_by(GraphicFragment.part_index)):
                x, y, width, height = view.bbox
                result['units'].append({
                    'id': view.id, 'kind': 'figure_view', 'canvas_id': view.canvas_id,
                    'bbox': [x, y, x+width, y+height], 'polygon': view.polygon,
                    'raw': caption, 'text': code or '器号待核对',
                    'label': f'图位 {slots} · 裁片 {view.part_index + 1} · {code or "器号待核对"}',
                    'geometry_level': 'figure_view',
                    'crop_url': f'/api/graphic_asset?fragment={view.id}',
                })
        result['pages'] = list(pages.values())
        result['editor_kind'] = 'cell' if obj.category == 'table' else None
        from src.graphics.context import latest_page_run
        current_runs = [latest_page_run(session, page_id, False) for page_id in pages]
        if any(run_id and run_id != obj.run_id for run_id in current_runs):
            result['source_available'] = False
    elif page and task.target_type != IDENTIFIER_TYPE:
        result['pages'] = [page_data(page)]
        fixed_line = session.get(AltoLine, task.target_id) if task.target_id else None
        if task.target_type == 'alto_line' and fixed_line is None:
            result['source_available'] = False
        lines = select(AltoLine).join(AltoBlock, AltoLine.block_id == AltoBlock.id).where(
            AltoLine.canvas_id == page.id).order_by(AltoBlock.reading_order, AltoLine.line_index)
        if fixed_line and fixed_line.canvas_id == page.id:
            lines = lines.where(AltoLine.id == fixed_line.id)
        for line in session.scalars(lines):
            result['units'].append({
                'id': line.id, 'kind': 'line', 'canvas_id': page.id,
                'bbox': [line.x, line.y, line.x + line.w, line.y + line.h],
                'raw': line.raw_ocr, 'text': line.content_text,
                'label': line.content_text[:65] or '空白文字行',
                'geometry_level': (line.block.provenance_meta or {}).get('geometry_level', 'line'),
            })
        editable = task.target_type in {'alto_line', 'ocr', 'line', 'table', 'canvas', 'text'} or task.risk_type == 'manual_ocr_review'
        result['editor_kind'] = 'line' if editable else None
    elif task.target_type != IDENTIFIER_TYPE:
        result['source_available'] = False
    if task.target_type == 'artifact_attribute':
        result['special_action'] = {'type': 'attribute', 'id': task.target_id}
        result['editor_kind'] = None
    elif task.target_type in {'footnote', 'footnote_reference', 'footnote_page', 'toc_structure', 'figure'}:
        result['special_action'] = {'type': 'reader', 'id': task.canvas_id}
    elif task.target_type == 'artifact_grounding':
        result['special_action'] = {'type': 'grounding', 'id': task.canvas_id}
        result['units'] = []
        result['editor_kind'] = None
    if task.candidates_snapshot:
        candidate = task.candidates_snapshot[0]
        if isinstance(candidate, dict):
            result['suggestions'] = candidate.get('issues', [])
            result['suggestion_revision'] = candidate.get('revision')
            result['ai_job_id'] = candidate.get('job_id')
            if task.target_type == 'artifact_grounding' and page:
                from src.ingest.page_pipeline import file_hash
                from pathlib import Path
                path = Path(page.image_storage_path or '')
                result['source_available'] = (path.is_file() and file_hash(path) == candidate.get('image_hash')
                                              and [page.width, page.height] == [candidate.get('width'), candidate.get('height')])
            if task.target_type == 'local_document_review' and page:
                from pathlib import Path
                from src.ingest.page_pipeline import file_hash
                path = Path(page.image_storage_path or '')
                source = candidate.get('source', {})
                result['source_available'] = (page.revision_no == source.get('page_revision') and path.is_file()
                                              and file_hash(path) == source.get('image_sha256'))
    result['history'] = [{
        'id': item.id, 'revision': item.revision_no, 'actor': item.actor, 'note': item.reason,
        'created_at': timestamp(item.created_at), 'before': item.before_state, 'after': item.after_state,
    } for item in session.scalars(select(Revision).where(
        Revision.entity_type == 'review_task', Revision.entity_id == task.id).order_by(
            Revision.revision_no.desc()).limit(10))]
    if task.target_type == IDENTIFIER_TYPE:
        latest = result['history'][0] if result['history'] else None
        result['identifier_verdict'] = latest['after'].get('verdict') if latest else None
        result['token'] = fingerprint({'task': result['token'], 'history_revision': latest['revision'] if latest else 0,
                                       'pages': result['pages'], 'candidates': result['identifier_candidates']})
    result['page_revision'] = page.revision_no if page else None
    return result


def create_manual_task(session, target_type, target_id):
    if target_type == 'canvas':
        page = session.get(Canvas, target_id)
        if page is None:
            raise LookupError('Page not found')
    elif target_type == 'graphic_object':
        obj = session.get(GraphicObject, target_id)
        if obj is None or obj.category != 'table' or obj.status in {'superseded', 'rejected'}:
            raise ValueError('Select an active table')
        part = session.scalar(select(GraphicFragment).where(GraphicFragment.object_id == obj.id).order_by(GraphicFragment.part_index))
        page = session.get(Canvas, part.canvas_id) if part else None
        if page is None:
            raise ValueError('Table has no source page')
    else:
        raise ValueError('Manual review target must be canvas or graphic_object')
    claimed = session.execute(update(Canvas).where(Canvas.id == page.id).values(revision_no=Canvas.revision_no))
    if claimed.rowcount != 1:
        raise ValueError('Page changed during review creation')
    task = session.scalar(select(ReviewTask).where(
        ReviewTask.target_type == target_type, ReviewTask.target_id == target_id,
        ReviewTask.risk_type == 'manual_ocr_review', ReviewTask.status == 'pending'))
    if task is None:
        task = ReviewTask(
            manifest_id=page.manifest_id, canvas_id=page.id, target_type=target_type,
            target_id=target_id, risk_type='manual_ocr_review', priority_score=.8,
            description=f'人工发起复审 · 物理页 {page.scan_index}',
        )
        session.add(task)
        session.flush()
    return {'id': task.id}


def resolve_workbench(session, *, task_id, token, actor, note, status=None, expected_revision=None,
                      expected_object_revision=None, source_id=None, text=None, verdict=None):
    if (not isinstance(actor, str) or not actor.strip() or len(actor) > 128
            or not isinstance(note, str) or not note.strip() or len(note) > 255):
        raise ValueError('请填写审校人和原图依据')
    task = session.get(ReviewTask, task_id)
    if task is None:
        raise LookupError('Review task not found')
    claimed = session.execute(update(ReviewTask).where(
        ReviewTask.id == task.id, ReviewTask.status == task.status).values(status=task.status))
    session.refresh(task)
    detail = review_detail(session, task_id)
    if claimed.rowcount != 1 or detail['token'] != token:
        raise ValueError('复审任务已有更新，请刷新后重试')
    if task.target_type == IDENTIFIER_TYPE:
        if not isinstance(verdict, str) or verdict not in IDENTIFIER_VERDICTS or text is not None or source_id is not None:
            raise ValueError('请选择器号冲突结论')
        if task.status not in {'pending', 'in_review'}:
            raise ValueError('该复审事项已办结')
        if verdict != 'insufficient' and not detail['source_available']:
            raise ValueError('来源证据不全，请标为证据不足')
        status = 'in_review' if verdict == 'insufficient' else 'approved'
        previous = detail['history'][0] if detail['history'] else None
        revision = (previous['revision'] if previous else 0) + 1
        before = {'status': task.status, 'verdict': detail['identifier_verdict']}
        after = {'status': status, 'verdict': verdict, 'evidence': detail['identifier_candidates']}
        task.status, task.reviewer, task.resolution_note = status, actor.strip(), note.strip()
        task.resolved_at = datetime.now(timezone.utc) if status == 'approved' else None
        session.add(Revision(entity_type='review_task', entity_id=task.id, revision_no=revision,
                             actor=actor.strip(), reason=note.strip(), before_state=before, after_state=after))
        session.flush()
        return {'task_id': task.id, 'status': status, 'revision': revision, 'verdict': verdict}
    if status not in {'approved', 'rejected'} or verdict is not None:
        raise ValueError('Invalid review resolution')
    if task.target_type == 'local_document_review' and status == 'approved' and not detail['source_available']:
        raise ValueError('本地复核的原页或证据版本已更新，请重新运行')
    source = next((unit for unit in detail['units'] if unit['id'] == source_id), None)
    graphic_result = None
    if text is not None:
        if status != 'approved' or source is None or detail['editor_kind'] is None:
            raise ValueError('Select an editable source for an approved correction')
        if not detail['source_available']:
            raise ValueError('来源版本已停用，请打开当前版本')
        if source['kind'] == 'cell':
            from src.graphics.service import review_graphic
            graphic_result = review_graphic(
                session, detail['object_id'], expected_revision=expected_object_revision,
                actor=actor, note=note, action='correct_cell', cell_id=source_id, text=text,
            )
    if task.canvas_id and task.target_type != 'local_document_review':
        result = resolve_review(
            session, task_id, actor=actor, note=note, status=status, expected_revision=expected_revision,
            line_id=source_id if source and source['kind'] == 'line' else None,
            text=text if source and source['kind'] == 'line' else None,
        )
    else:
        before = {'status': task.status}
        revision = session.scalar(select(func.max(Revision.revision_no)).where(
            Revision.entity_type == 'review_task', Revision.entity_id == task.id)) or 0
        task.status, task.reviewer, task.resolution_note = status, actor, note
        session.add(Revision(entity_type='review_task', entity_id=task.id, revision_no=revision + 1,
                             actor=actor, reason=note, before_state=before, after_state={'status': status}))
        result = {'task_id': task.id, 'status': status, 'revision': revision + 1}
    task.resolved_at = datetime.now(timezone.utc)
    if graphic_result:
        revision = session.scalar(select(Revision).where(
            Revision.entity_type == 'review_task', Revision.entity_id == task.id).order_by(Revision.created_at.desc()))
        revision.after_state = {**revision.after_state, 'graphic_correction': graphic_result,
                                'cell_id': source_id, 'text': text}
        result['graphic'] = graphic_result
    return result
