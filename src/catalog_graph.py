"""Read-only graph projection. Similarity links are not catalogue assertions."""
from collections import defaultdict

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from src.catalog import RELATIONS, identifier_key
from src.catalog_models import CatalogEvidence, CatalogIdentifier, CatalogRecord, CatalogRelation
from src.db.models import Artifact, ArtifactOccurrence, Canvas, Manifest, PlateFigure, Work


def _field(*values):
    return next((v.strip()[:160] for v in values if isinstance(v, str) and v.strip()), "")


def build_catalog_graph(session, *, limit=900, offset=0, report="", q=""):
    if not 1 <= limit <= 900 or offset < 0:
        raise ValueError("无效的图谱分页")
    works = {
        w.id: {"id": w.id, "title": w.title, "manifest_id": None,
               "site": w.site_name, "year": w.publish_year}
        for w in session.scalars(select(Work).order_by(Work.title, Work.id))
    }
    for wid, mid in session.execute(
        select(Manifest.work_id, Manifest.id).order_by(Manifest.work_id, Manifest.volume_number)
    ):
        if not works[wid]["manifest_id"]:
            works[wid]["manifest_id"] = mid

    if report not in {"", "__unassigned__"} and report not in works:
        raise ValueError("未知报告")
    if len(q) > 128:
        raise ValueError("图谱关键词过长")
    doc = aliased(CatalogRecord)
    evidence_work = (select(Manifest.work_id).select_from(CatalogEvidence)
                     .join(Canvas, Canvas.id == CatalogEvidence.canvas_id)
                     .join(Manifest, Manifest.id == Canvas.manifest_id)
                     .where(CatalogEvidence.record_id == CatalogRecord.id)
                     .order_by(Manifest.volume_number, Canvas.sequence_index, CatalogEvidence.id)
                     .limit(1).correlate(CatalogRecord).scalar_subquery())
    documented_work = (select(func.min(doc.source_work_id)).select_from(CatalogRelation)
                       .join(doc, doc.id == CatalogRelation.object_id)
                       .where(CatalogRelation.subject_id == CatalogRecord.id,
                              CatalogRelation.relation == "documented_in")
                       .correlate(CatalogRecord).scalar_subquery())
    scope = select(CatalogRecord.id.label("record_id"), CatalogRecord.label.label("record_label"),
                   func.coalesce(Artifact.work_id, evidence_work, documented_work).label("report_id")
                  ).outerjoin(Artifact, Artifact.id == CatalogRecord.legacy_artifact_id).where(
                      CatalogRecord.kind.in_(("object", "lot")))
    scope = scope.subquery()
    counts = dict(session.execute(select(scope.c.report_id, func.count()).group_by(scope.c.report_id)).all())
    for wid, work in works.items():
        work["node_count"] = counts.get(wid, 0)
    clauses = []
    if report:
        clauses.append(scope.c.report_id.is_(None) if report == "__unassigned__" else scope.c.report_id == report)
    q = q.strip()
    if q:
        key = identifier_key(q)
        def norm(value):
            for ch in "：∶︰":
                value = func.replace(value, ch, ":")
            return func.lower(func.replace(value, " ", ""))
        identifiers = select(CatalogIdentifier.record_id).where(
            CatalogIdentifier.key.contains(key, autoescape=True))
        matching = (select(CatalogRecord.id).outerjoin(Artifact, Artifact.id == CatalogRecord.legacy_artifact_id)
                    .where(or_(norm(CatalogRecord.label).contains(key, autoescape=True),
                               norm(Artifact.artifact_no).contains(key, autoescape=True),
                               CatalogRecord.id.in_(identifiers),
                               *(norm(CatalogRecord.fields[k].as_string()).contains(key, autoescape=True)
                                 for k in ("reported_number", "excavation_unit", "stratum", "artifact_type", "material")))))
        clauses.append(scope.c.record_id.in_(matching))
    total = session.scalar(select(func.count()).select_from(scope).where(*clauses))
    # Interleave each report's ordered nodes in the overview. A large first report
    # cannot crowd every other report off the graph.
    order = (scope.c.record_label, scope.c.record_id)
    if not report:
        order = (func.row_number().over(partition_by=scope.c.report_id, order_by=order), *order)
    ids_window = session.scalars(select(scope.c.record_id).where(*clauses)
                                 .order_by(*order).limit(limit).offset(offset)).all()
    items = session.scalars(select(CatalogRecord).where(CatalogRecord.id.in_(ids_window))
                            .order_by(CatalogRecord.label, CatalogRecord.id)).all()
    ids = [obj.id for obj in items]
    legacy = [obj.legacy_artifact_id for obj in items if obj.legacy_artifact_id]
    artifacts = {a.id: a for a in session.scalars(select(Artifact).where(Artifact.id.in_(legacy)))}
    numbers = defaultdict(list)
    for row in session.scalars(select(CatalogIdentifier).where(CatalogIdentifier.record_id.in_(ids))
                               .order_by(CatalogIdentifier.value, CatalogIdentifier.scheme)):
        numbers[row.record_id].append(row.value)

    pages = defaultdict(dict)
    def add_page(owner, canvas, manifest, work, printed, scan):
        pages[owner].setdefault(canvas, {"canvas_id": canvas, "manifest_id": manifest,
                                        "report_id": work, "printed": printed, "scan": scan})

    page_cols = (Canvas.id, Canvas.manifest_id, Manifest.work_id,
                 Canvas.printed_page_label, Canvas.scan_index)
    for owner, *page in session.execute(
        select(CatalogEvidence.record_id, *page_cols)
        .join(Canvas, Canvas.id == CatalogEvidence.canvas_id).join(Manifest, Manifest.id == Canvas.manifest_id)
        .where(CatalogEvidence.record_id.in_(ids))
        .order_by(Manifest.volume_number, Canvas.sequence_index, CatalogEvidence.id)
    ):
        add_page(owner, *page)

    figures = defaultdict(set)
    legacy_owner = {obj.legacy_artifact_id: obj.id for obj in items if obj.legacy_artifact_id}
    for legacy_id, figure_id, *page in session.execute(
        select(ArtifactOccurrence.artifact_id, ArtifactOccurrence.plate_figure_id, *page_cols)
        .join(Canvas, Canvas.id == ArtifactOccurrence.canvas_id).join(Manifest, Manifest.id == Canvas.manifest_id)
        .where(ArtifactOccurrence.artifact_id.in_(legacy))
        .order_by(ArtifactOccurrence.plate_figure_id.is_(None), Manifest.volume_number,
                  Canvas.sequence_index, ArtifactOccurrence.id)
    ):
        owner = legacy_owner[legacy_id]
        add_page(owner, *page)
        if figure_id:
            figures[figure_id].add(owner)

    memberships = defaultdict(set)
    contexts = defaultdict(set)
    edges = {}
    def edge(a, b, kind, label, basis, evidence, token="", directed=False):
        if a == b:
            return
        # The explicit relation keeps subject/object; co-occurrences are symmetric.
        source, target = (a, b) if directed else tuple(sorted((a, b)))
        key = (source, target, kind, token)
        edges[key] = {"source": source, "target": target, "kind": kind, "label": label,
                      "basis": basis, "evidence": evidence, "directed": directed}

    def connect(group, kind, label, basis, evidence, token):
        group = sorted(set(group))
        # Sparse topology: adjacent edges plus a closing edge; no quadratic cliques.
        for i in range(len(group) - 1):
            edge(group[i], group[i + 1], kind, label, basis, evidence, token)
        if len(group) > 3:
            edge(group[-1], group[0], kind, label, basis, evidence, token)

    linked = (select(CatalogRelation, CatalogRecord.source_work_id, CatalogRecord.label)
              .join(CatalogRecord, CatalogRecord.id == CatalogRelation.object_id)
              .where(CatalogRelation.subject_id.in_(ids))
              .order_by(CatalogRelation.id))
    chosen = set(ids)
    for link, work_id, target_label in session.execute(linked):
        if link.relation == "documented_in" and work_id in works:
            memberships[link.subject_id].add(work_id)
        elif link.relation == "from_context":
            contexts[(link.object_id, target_label)].add(link.subject_id)
        elif link.object_id in chosen:
            edge(link.subject_id, link.object_id, "recorded",
                 RELATIONS.get(link.relation, link.relation), "recorded",
                 link.evidence, link.relation, link.relation not in {"related", "same_as"})

    groups = defaultdict(set)
    page_groups = defaultdict(set)
    page_labels = {}
    nodes = []
    for obj in items:
        fields = obj.fields if isinstance(obj.fields, dict) else {}
        legacy_item = artifacts.get(obj.legacy_artifact_id)
        legacy_work = legacy_item.work_id if legacy_item else None
        source = list(pages[obj.id].values())
        report_ids = memberships[obj.id] | {p["report_id"] for p in source}
        if legacy_work:
            report_ids.add(legacy_work)
        primary = legacy_work or (source[0]["report_id"] if source else None) or min(report_ids, default=None)
        page = next((p for p in source if p["report_id"] == primary), {})
        material = _field(fields.get("material"), getattr(legacy_item, "material", None))
        category = _field(fields.get("artifact_type"), getattr(legacy_item, "artifact_type", None))
        unit = _field(fields.get("excavation_unit"), getattr(legacy_item, "excavation_unit", None))
        layer = _field(fields.get("stratum"), getattr(legacy_item, "stratum", None))
        identifier = _field(fields.get("reported_number"), getattr(legacy_item, "artifact_no", None),
                            *numbers[obj.id])
        nodes.append({"id": obj.id, "title": obj.label, "kind": obj.kind, "status": obj.status,
                      "report_id": primary, "report_ids": sorted(report_ids), "category": category,
                      "material": material, "identifier": identifier, "identifiers": numbers[obj.id],
                      "context": " / ".join(v for v in (unit, layer) if v),
                      "canvas_id": page.get("canvas_id"), "manifest_id": page.get("manifest_id"),
                      "page": page or None})
        for p in source:
            canvas = p["canvas_id"]
            page_groups[canvas].add(obj.id)
            page_labels[canvas] = f"原刊 {p['printed']} 页" if p["printed"] else f"扫描第 {p['scan']} 页"
        if primary and unit:
            groups[("context", primary, unit, layer)].add(obj.id)
        if material:
            groups[("material", material)].add(obj.id)
        if category:
            groups[("type", category)].add(obj.id)

    for (cid, title), group in sorted(contexts.items()):
        connect(group, "context", "同一出土语境", "recorded", f"档案均关联到「{title}」", cid)
    for fid, number, caption in session.execute(
        select(PlateFigure.id, PlateFigure.figure_number, PlateFigure.caption_text)
        .where(PlateFigure.id.in_(sorted(figures))).order_by(PlateFigure.id)
    ):
        connect(figures[fid], "figure", "同一图版", "source",
                f"报告图版：{_field(caption, number) or '原报告已索引图版'}", fid)
    for cid, group in sorted(page_groups.items()):
        connect(group, "page", "同页共引", "source",
                f"两件器物均有该原页的证据（{page_labels[cid]}）；不代表出土语境相同。", cid)
    for key, group in sorted(groups.items()):
        kind = key[0]
        if kind == "context":
            label = "同一报告出土单元"
            evidence = f"同一报告内的出土单元字段：{key[2]}" + (f"／{key[3]}" if key[3] else "")
        elif kind == "material":
            label, evidence = "同材质", f"档案材质字段均为「{key[1]}」"
        else:
            label, evidence = "同器类", f"档案器类字段均为「{key[1]}」"
        connect(group, kind, label, "similarity", evidence + "；不代表同一实物。", repr(key))
    return {"reports": list(works.values()), "nodes": nodes, "edges": list(edges.values()),
            "meta": {"truncated": offset + len(nodes) < total, "total_nodes": total,
                     "limit": limit, "offset": offset, "report": report, "q": q,
                     "unassigned_count": counts.get(None, 0)}}

