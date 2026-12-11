"""Physical/printed page navigation over source-verified IIIF chapter spans."""
from __future__ import annotations

from sqlalchemy import select
from src.db.models import Canvas, IiifRange, RangeItem


VERIFIED_SPANS = {'verified_chapter', 'verified_appendix_tables', 'verified_appendix'}
EXCLUDED_TYPE = 'suppressed_running_header'


def page_target(page, fragment=None):
    canvas_url = f'/iiif/manifest/{page.manifest_id}/canvas/{page.id}'
    return {'manifest_id': page.manifest_id, 'canvas_id': page.id, 'scan_index': page.scan_index,
            'printed_page': page.printed_page_label, 'xywh': fragment,
            'original_url': f'/iiif/image/{page.manifest_id}/{page.scan_index}/full/max/0/default.jpg',
            'evidence_url': canvas_url + '/annotations/ocr.json'}


def chapter_for_page(session, manifest_id, scan_index):
    """Return title/true start and exact source page as separate identities."""
    if not manifest_id or manifest_id == 'all' or type(scan_index) is not int or scan_index < 1:
        raise ValueError('Choose a report and a positive physical page')
    page = session.scalar(select(Canvas).where(Canvas.manifest_id == manifest_id, Canvas.scan_index == scan_index))
    if page is None:
        raise LookupError('Source page not found')
    selected = []
    for span, item in session.execute(select(IiifRange, RangeItem).join(
            RangeItem, RangeItem.range_id == IiifRange.id).where(
            IiifRange.manifest_id == manifest_id, IiifRange.range_type.in_(VERIFIED_SPANS),
            RangeItem.canvas_id == page.id)):
        start = session.get(Canvas, span.start_canvas_id)
        end = session.get(Canvas, span.end_canvas_id)
        if start is None or end is None or start.manifest_id != manifest_id or end.manifest_id != manifest_id:
            continue
        if start.scan_index <= scan_index <= end.scan_index:
            selected.append((span, item, start, end))
    result = {'source_page': page_target(page), 'chapter': None}
    if len(selected) == 1:
        span, item, start, end = selected[0]
        result['chapter'] = {'id': span.id, 'title': span.title, 'range_type': span.range_type,
                             'start': page_target(start,span.start_xywh),
                             'end_scan_index': end.scan_index, 'end_printed_page': end.printed_page_label,
                             'range_url': f'/iiif/manifest/{manifest_id}/range/{span.id}'}
        result['source_page'] = page_target(page, item.fragment_xywh)
    return result

