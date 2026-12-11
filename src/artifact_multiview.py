"""Conservative, read-only proposals for grouping separate views of one figure item."""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from httpx import HTTPError
from jsonschema.exceptions import ValidationError
from PIL import Image
from sqlalchemy import select

from src.artifact_crop_context import crop_context, crop_figure, panel_scope
from src.artifact_grounding import (
    frame_edges, grounding_endpoint, intersection_over_union, locate_window,
    text_lines_for_page, validate_scope,
)
from src.artifact_regions import image_path
from src.db.models import Canvas, ReviewTask
from src.db.session import get_session
from src.graphics.geometry import coverage
from src.ingest.page_pipeline import file_hash

# The model only proposes view-shaped crops of a local image. It receives no
# artifact IDs and cannot change numbering or save any region.
VIEW_PROMPT = (
    "coin rubbing. round coin impression. pottery profile drawing. "
    "pottery cross section drawing. ceramic vessel top view. round ceramic base. "
    "pottery figurine front view. pottery figurine side view. artifact drawing."
)
MAX_CANDIDATES = 120
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def model_status_and_detections(settings, source, size, scope):
    if not settings.get("GROUNDING_BASE_URL") or not settings.get("GROUNDING_MODEL"):
        return "unconfigured", []
    try:
        address = urlsplit(settings["GROUNDING_BASE_URL"])
        if address.hostname not in LOCAL_HOSTS:
            return "unconfigured", []
        timeout = min(float(settings.get("GROUNDING_TIMEOUT", "45")), 60)
        endpoint = grounding_endpoint({**settings, "GROUNDING_TIMEOUT": str(timeout)})
        endpoint.trust_env = False
        with Image.open(source) as original:
            image = original.convert("RGB").resize(size)
        return "used", locate_window(endpoint, image, scope, scope, VIEW_PROMPT, {"box_threshold": .19})
    except (HTTPError, TimeoutError, RuntimeError, ValueError, ValidationError, OSError, KeyError, TypeError):
        return "unavailable", []


def load_grounding(session, library, canvas_id, grounding_id):
    if not isinstance(grounding_id, str) or not re.fullmatch(r"[a-f0-9]{32}", grounding_id):
        raise ValueError("无效的定位结果，请先运行器物定位")
    path = Path(library) / "artifact-grounding" / (grounding_id + ".json")
    result = None
    if path.is_file() and path.stat().st_size <= 2_000_000:
        result = json.loads(path.read_text(encoding="utf8"))
    if result is None:
        task = session.scalar(select(ReviewTask).where(
            ReviewTask.canvas_id == canvas_id,
            ReviewTask.target_type == "artifact_grounding",
            ReviewTask.target_id == grounding_id,
        ).limit(1))
        if task and isinstance(task.candidates_snapshot, list) and task.candidates_snapshot:
            result = task.candidates_snapshot[0]
    if not isinstance(result, dict) or result.get("id") != grounding_id or result.get("canvas_id") != canvas_id:
        raise ValueError("没有这张原页的定位结果，请先运行器物定位")
    return result


def crop_role(candidate):
    if not candidate.get("visual"):
        return "unknown"
    text = str(candidate.get("label", "")).lower()
    if "cross section" in text or "cross-section" in text:
        return "section"
    if "side view" in text or "profile" in text:
        return "side"
    if "front view" in text:
        return "front"
    if "back view" in text or "reverse" in text:
        return "back"
    if "bottom view" in text or "base" in text:
        return "bottom"
    if "top view" in text:
        return "top"
    return "unknown"


def box_parts(batch, scope):
    result = []
    box_scope = frame_edges(scope)
    panel_area = scope[2] * scope[3]
    for candidate in batch[:MAX_CANDIDATES]:
        if not isinstance(candidate, dict):
            continue
        box = candidate.get("xywh")
        if (not isinstance(box, list) or len(box) != 4 or any(type(v) is not int for v in box)
                or min(box[2:]) < 3 or box[2] * box[3] < panel_area * .00055
                or box[2] * box[3] > panel_area * .68):
            continue
        if coverage(frame_edges(box), box_scope) < .86:
            continue
        # Clamp small rounding deviations to the trusted display bounds.
        x, y, r, b = frame_edges(box)
        sx, sy, sr, sb = box_scope
        x, y, r, b = max(x, sx), max(y, sy), min(r, sr), min(b, sb)
        result.append({**candidate, "xywh": [x, y, r - x, b - y]})
    return result


def number_points(entries, anchors, scope):
    valid = {str(entry["number"]) for entry in entries}
    all_points = defaultdict(list)
    sx, sy, r, b = frame_edges(scope)
    for mark in anchors:
        number = str(mark.get("number", ""))
        point = mark.get("point", ())
        if (number not in valid or len(point) != 2 or not sx - 3 <= point[0] <= r + 3
                or not sy - 3 <= point[1] <= b + 14):
            continue
        all_points[number].append((*point, mark.get("method") == "inferred_first"))
    # Multiple widely separated marks for the same number are not a trustworthy anchor.
    trusted = {}
    for number, points in all_points.items():
        points.sort(key=lambda p: p[2])
        a = points[0]
        if all(abs(a[0] - p[0]) <= 14 and abs(a[1] - p[1]) <= 14 for p in points[1:]):
            trusted[number] = a
    return trusted


def association_score(box, point, scope):
    x, y, w, h = box
    px, py, inferred = point
    # Symbols sit beneath each *item*; allow offset side/profile views but do not
    # cross a more plausible number or absorb a view from the next row.
    tolerance = max(12, scope[3] * .025)
    if py < y + h * .4 or py < y + h - tolerance:
        return None
    horizontal = abs(px - (x + w / 2))
    vertical = max(0, py - (y + h))
    horizontal_scale = max(16, scope[2] * .13)
    vertical_scale = max(20, scope[3] * .17)
    if horizontal > max(w * .72, horizontal_scale) or vertical > vertical_scale:
        return None
    return horizontal / horizontal_scale + vertical / vertical_scale + (.25 if inferred else 0)


def winner(box, points, scope):
    scored = sorted((cost, number) for number, point in points.items()
                    if (cost := association_score(box, point, scope)) is not None)
    if not scored or scored[0][0] > 1.35:
        return None
    if len(scored) > 1 and scored[1][0] - scored[0][0] < .23:
        return None
    return scored[0][1]


def deduplicate(items):
    # Contained detector hits are normally details of the same view, not a
    # second view. Prefer outer boxes unless it would swallow different anchors
    # (that case is already held for human review by grouping).
    ordered = sorted(items, key=lambda v: (
        -v["xywh"][2] * v["xywh"][3], not v.get("visual"),
    ))
    kept = []
    for item in ordered:
        box = item["xywh"]
        duplicate = next((prior for prior in kept if (
            intersection_over_union(box, prior["xywh"]) >= .56
            or coverage(frame_edges(box), frame_edges(prior["xywh"])) >= .90
        )), None)
        if duplicate is None:
            kept.append(item)
        elif duplicate["role"] == "unknown" and item["role"] != "unknown":
            duplicate["role"] = item["role"]
    return kept


def union(boxes):
    edges = [frame_edges(box) for box in boxes]
    x = min(e[0] for e in edges)
    y = min(e[1] for e in edges)
    return [x, y, max(e[2] for e in edges) - x, max(e[3] for e in edges) - y]


def assemble(entries, anchors, base, visual, scope, text_boxes=()):
    points = number_points(entries, anchors, scope)
    entry_by_number = {str(entry["number"]): entry for entry in entries}
    pieces = box_parts(base, scope)
    additions = box_parts([{**v, "visual": True} for v in visual], scope)
    pieces = [*pieces, *[v for v in additions if not any(
        coverage(frame_edges(v["xywh"]), box) >= .57 for box in text_boxes
    )]]
    assigned = defaultdict(list)
    unassigned = []
    for item in pieces:
        box = item["xywh"]
        number = winner(box, points, scope)
        original = str(item.get("figure_label") or item.get("number") or "")
        # Explicit conflicting detector/printed number cannot be rewritten by
        # proximity or visual category; leave that crop as a review issue.
        if number is not None and original and original != number:
            unassigned.append({"xywh": box, "reason": "定位编号与原图锚点冲突", "number": original})
        elif number is None:
            unassigned.append({"xywh": box, "reason": "缺少可靠编号锚点或邻号难以区分"})
        else:
            assigned[number].append({"xywh": box, "role": crop_role(item),
                                     "visual": bool(item.get("visual"))})
    groups = []
    for number, views in sorted(assigned.items(), key=lambda pair: (len(pair[0]), pair[0])):
        cropped = deduplicate(views)
        # If a single broad detector envelope overlaps several known marks,
        # never recommend it as one artifact.
        bounds = union([view["xywh"] for view in cropped])
        x0, y0, x1, y1 = frame_edges(bounds)
        intrudes = [key for key, (x, y, _) in points.items()
                    if key != number and x0 < x < x1 and y0 < y < y1]
        if intrudes:
            unassigned.extend({"xywh": view["xywh"], "reason": "裁框覆盖多个器物编号"} for view in cropped)
            continue
        for view in cropped:
            view.pop("visual", None)
        groups.append({
            "number": number,
            "artifact_no": entry_by_number[number].get("artifact_no"),
            "union_xywh": bounds,
            "views": cropped,
            "reason": "候选共享同一原图编号锚点，视图分别保留" if len(cropped) > 1 else "候选对齐原图编号锚点",
        })
    return groups, unassigned, sorted(set(entry_by_number) - {g["number"] for g in groups}, key=lambda k: (len(k), k))


def reread_rubbing_anchors(entries, anchors, scope, source, size, source_hash):
    from src.dense_rubbing import recover_window_numbers

    # An ambiguous existing reading is not absent. Never overwrite it with a
    # more convenient reading from the local window.
    seen={str(a.get('number','')) for a in anchors}
    allowed=tuple(str(e['number']) for e in entries if str(e['number']) not in seen)
    locations=tuple(sorted({tuple(a['point']) for a in anchors if len(a.get('point',()))==2}))
    if not allowed:
        return anchors, 0
    recovered=recover_window_numbers(source,source_hash,tuple(size),tuple(scope),allowed,locations)
    additions=[{'number':n,'point':[x,y],'method':'ocr_rubbing_window'} for n,x,y in recovered]
    return [*anchors,*additions],len(additions)


def refine_rubbing_groups(entries, anchors, scope, source, size, groups, unassigned):
    """Refine only numbered, source-supported pairs without crossing neighbors."""
    import numpy as np
    from src.dense_rubbing import pair_outlines

    points = number_points(entries, anchors, scope)
    if len(points)<4:
        return groups, unassigned, 0
    x,y,r,b = frame_edges(scope)
    with Image.open(source) as image:
        gray = np.asarray(image.convert('L').resize(size).crop((x,y,r,b)))
    additions={str(a['number']) for a in anchors if a.get('method')=='ocr_rubbing_window'}
    pairs = pair_outlines(gray,scope,points,do_not_calibrate=additions)
    if len(pairs)<max(4,len(points)*.45):
        return groups, unassigned, 0

    def overlaps(a,b):
        aa,bb=frame_edges(a),frame_edges(b)
        return max(coverage(aa,bb),coverage(bb,aa))

    draft = {str(group['number']):group for group in groups}
    accepted = []
    for entry in entries:
        number=str(entry['number'])
        views=pairs.get(number)
        if not views:
            continue
        bounds=union(views)
        x0,y0,x1,y1=frame_edges(bounds)
        if any(other!=number and x0<px<x1 and y0<py<y1
               for other,(px,py,_) in points.items()):
            continue
        if any(overlaps(a,b)>=.35 for other,neighbor in pairs.items()
               if other!=number for a in views for b in neighbor):
            continue
        if any(overlaps(a,old['xywh'])>=.25 for other,group in draft.items()
               if other!=number and other not in pairs for old in group['views'] for a in views):
            continue
        old=draft.get(number)
        if old is not None:
            matched = [[i for i,prior in enumerate(old['views'])
                        if coverage(frame_edges(view),frame_edges(prior['xywh']))>=.70] for view in views]
            if (len(old['views'])==2 and any(i!=j for i in matched[0] for j in matched[1])
                    and intersection_over_union(bounds,old['union_xywh'])>=.70):
                accepted.append(bounds)
                continue
            if max(overlaps(a,prior['xywh']) for a in views for prior in old['views'])<.62:
                continue
        draft[number]={'number':number,'artifact_no':entry.get('artifact_no'),
            'union_xywh':bounds,'views':[{'xywh':box,'role':'unknown'} for box in views],
            'reason':'原页编号与上下两枚独立拓印轮廓吻合，分别保留裁框'}
        accepted.append(bounds)
    result = sorted(draft.values(),key=lambda g:(len(g['number']),g['number']))
    remaining = [v for v in unassigned if v.get('number') or not any(
        coverage(frame_edges(v['xywh']),frame_edges(bounds))>=.80 for bounds in accepted)]
    return result, remaining, len(accepted)


def merge_visual_proposals(entries, anchors, base, visual, scope, text_boxes, groups, unassigned, missing):
    """Keep accepted rule geometry; visual evidence may fill a genuine gap only."""
    proposed_groups, _, _ = assemble(entries, anchors, base, visual, scope, text_boxes)
    points = number_points(entries, anchors, scope)
    evidence = box_parts([{**item, "visual": True} for item in visual], scope)
    for group in groups:
        for view in group["views"]:
            if view["role"] != "unknown":
                continue
            matching_roles = {
                crop_role(item) for item in evidence
                if intersection_over_union(item["xywh"], view["xywh"]) >= .65
                and winner(item["xywh"], points, scope) == group["number"]
            } - {"unknown"}
            if len(matching_roles) == 1:
                view["role"] = matching_roles.pop()
    retained_boxes = [view["xywh"] for group in groups for view in group["views"]]
    filled = set()
    new_boxes = []
    for proposed in proposed_groups:
        if proposed["number"] not in missing:
            continue
        views = [view["xywh"] for view in proposed["views"]]
        if any(intersection_over_union(view, previous) >= .32
               or coverage(frame_edges(view), frame_edges(previous)) >= .82
               or coverage(frame_edges(previous), frame_edges(view)) >= .82
               for view in views for previous in retained_boxes):
            continue
        groups.append(proposed)
        retained_boxes.extend(views)
        new_boxes.extend(views)
        filled.add(proposed["number"])
    # Preserve conflicting identities as review issues, even when a genuinely
    # independent proposal now exists for the correct number.
    remaining_unassigned = [
        item for item in unassigned
        if item.get("number") or not any(
            intersection_over_union(item["xywh"], box) >= .8 for box in new_boxes
        )
    ]
    groups.sort(key=lambda group: (len(group["number"]), group["number"]))
    return groups, remaining_unassigned, [number for number in missing if number not in filled]



def suggest_multiview(engine, library, roots, settings, *, canvas_id, expected_image_hash,
                      figure_id, grounding_id, model_assist=True):
    if (type(model_assist) is not bool or not isinstance(figure_id, str) or not figure_id
            or len(figure_id) > 128 or not isinstance(canvas_id, str) or len(canvas_id) > 128):
        raise ValueError("必须选择已索引的图版")
    with get_session(engine) as session:
        page = session.get(Canvas, canvas_id)
        if page is None:
            raise LookupError("未找到原页")
        source = image_path(page, roots)
        size = (page.width, page.height)
        if file_hash(source) != expected_image_hash:
            raise ValueError("原页图像已更新，请重新定位")
        result = load_grounding(session, library, canvas_id, grounding_id)
        if result.get("image_hash") != expected_image_hash:
            raise ValueError("定位结果与当前原页版本不同")
        figure = crop_figure(session, canvas_id, figure_id)
        hard_binding = result.get("number_guidance", {}).get("figure_id")
        if hard_binding and hard_binding != figure_id:
            raise ValueError("定位结果属于另一张图版")
        scope = validate_scope([round(v) for v in panel_scope(session, figure)], *size)
        original_scope = validate_scope(result.get("xywh"), *size)
        if coverage(frame_edges(scope), frame_edges(original_scope)) < .85:
            raise ValueError("定位范围与所选图版不一致，请按整张图版定位")
        context = crop_context(session, roots, canvas_id=canvas_id, figure_id=figure_id,
                               expected_image_hash=expected_image_hash, read_numbers=True)
        text_boxes = [box for box, _ in text_lines_for_page(session, canvas_id)]

    entries, anchors = context.get("entries", []), context.get("anchors", [])
    base = result.get("candidates", [])
    if not isinstance(base, list):
        raise ValueError("无效的定位结果")
    warnings = [context["number_warning"]] if context.get("number_warning") else []
    if not entries:
        return {"status": "needs_review", "model_status": "skipped", "groups": [],
                "unassigned": [{"xywh": item["xywh"], "reason": "图注没有可验证编号"} for item in box_parts(base, scope)],
                "warnings": [*warnings, "图注没有可验证编号，不推测器物号。"], "missing_numbers": []}
    dense_pairs = 0
    recovered_numbers = 0
    from src.dense_rubbing import applies_to
    is_rubbing = applies_to(figure,entries)
    if is_rubbing:
        try:
            anchors,recovered_numbers = reread_rubbing_anchors(entries,anchors,scope,source,size,expected_image_hash)
        except (ImportError,OSError,RuntimeError,ValueError):
            warnings.append('编号小窗复读暂不可用，保留原有编号结果。')
    groups, unassigned, missing = assemble(entries, anchors, base, [], scope)
    if is_rubbing:
        groups, unassigned, dense_pairs = refine_rubbing_groups(
            entries,anchors,scope,source,size,groups,unassigned)
        assigned = {g['number'] for g in groups}
        missing = [item['number'] for item in entries if item['number'] not in assigned]
    ambiguous = bool(unassigned or missing or any(len(g["views"]) > 1 for g in groups))
    model_status = "skipped"
    if model_assist and ambiguous and not (dense_pairs and not missing):
        model_status, visual = model_status_and_detections(settings, source, size, scope)
        if model_status == "used":
            groups, unassigned, missing = merge_visual_proposals(
                entries, anchors, base, visual, scope, text_boxes, groups, unassigned, missing)
        elif model_status == "unconfigured":
            warnings.append("本机视觉模型未配置，已显示编号与几何建议。")
        else:
            warnings.append("本机视觉模型暂不可用，已显示编号与几何建议。")
    if file_hash(source) != expected_image_hash:
        raise ValueError("分析期间原页图像已更新，请重新定位")
    status = "no_ambiguity" if not ambiguous else "needs_review" if unassigned or missing else "ready"
    return {"status": status, "model_status": model_status, "groups": groups, "unassigned": unassigned,
            "warnings": warnings, "missing_numbers": missing, "dense_pairs": dense_pairs,
            "recovered_numbers": recovered_numbers}
