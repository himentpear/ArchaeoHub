"""Numbered, source-grounded figure and plate proposals; never approve crops."""
from __future__ import annotations

from collections import defaultdict
import re

import cv2
import numpy as np
from PIL import Image

from src.caption_lines import ordinal_spans
from src.graphics.geometry import coverage

CODE = re.compile(r"(?<![A-Za-z0-9])(?:BY\d+\s*T?\d*|[THYMJGFCQ]\d+)(?:\s*[⓪①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳])?\s*[:：∶]\s*\d+(?:-\d+)?")
PLATE = re.compile(r"^\s*(彩版|图版)\s*([一二三四五六七八九十百〇○零0-9]+)")
TITLE = re.compile(r"^\s*图\s*[一二三四五六七八九十百〇○零0-9]+")
LOOSE_CODE = re.compile(r"(?<![A-Za-z0-9])[THYMJGFCQ]\d+(?:\s*[\u3400-\u9fff①-⑳@])?\s*[:：∶]\s*\d+(?:-\d+)?")
SIDE = re.compile(r"([左右])\s*[:：∶]")


def codes(text):
    return [re.sub(r"\s+", "", item.group()).replace("：", ":").replace("∶", ":")
            for item in CODE.finditer(text)]


def read_entries(text):
    entries = {}
    for marker, end in ordinal_spans(text):
        names = [int(n) for n in re.findall(r"\d+", marker[1])]
        if len(names) == 2 and re.search(r"[~～—–-]", marker[1]):
            if 0 < names[1] - names[0] <= 30:
                names = list(range(names[0], names[1] + 1))
            else:
                continue
        current = text[marker.end():end]
        found = codes(current)
        source_count = len(LOOSE_CODE.findall(current))
        for i, name in enumerate(names):
            normalized = found[i] if len(found) == len(names) else (
                found[0] if len(found) == 1 else None)
            entries[str(name)] = {
                "artifact_no": normalized, "caption": text[marker.start():end].strip(),
                "shared_id_evidence": len(names) > 1 and max(len(found),source_count) == 1,
            } if str(name) not in entries else {"artifact_no": None, "caption": "", "shared_id_evidence": False}
    return entries


def caption_after(title, lines):
    x0, _, x1, floor = title["bbox"]
    rows = []
    for line in sorted(lines, key=lambda line: (line["bbox"][1], line["bbox"][0])):
        x, top, right, bottom = line["bbox"]
        height = bottom - top
        if top < floor - .3 * height:
            continue
        if top - floor > max(24, .9 * height) or TITLE.match(line["text"]):
            break
        if rows and re.match(r"\s*(?:标本|本文|出土|花装饰)", line["text"]):
            break
        if not rows and not list(ordinal_spans(line["text"])):
            continue
        rows.append(line)
        floor = max(floor, bottom)
        if len(rows) >= 8:
            break
    return rows


def union(boxes):
    return [min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes)]


def proposal(label, artifact, views, caption, method, *, conflict=False):
    return {"slots": list(label), "artifact_no": artifact, "caption": caption,
            "views": [{"bbox_source": list(box)} for box in views],
            "requires_review": True, "method": method, "source_conflict": conflict}


def nearest_photo(line, figures, page_width):
    x, top, right, bottom = line["bbox"]
    middle = (x + right) / 2
    best = []
    for part in figures:
        a, b, c, d = part["bbox"]
        overlap = min(right, c) - max(x, a)
        if overlap < min(right - x, c - a) * .55 or not a <= middle <= c:
            continue
        if not -page_width * .015 <= top - d <= page_width * .085:
            continue
        best.append((abs(top - d) + .15 * abs(middle - (a + c) / 2), tuple(part["bbox"]), part))
    best.sort(key=lambda item: item[:2])
    return best[0][2] if best and (len(best) < 2 or best[1][0] - best[0][0] > 20) else None


def explicit_photo_split(image, box):
    """Follow a clear low-foreground column, never insert pixels."""
    x, y, r, b = box
    chip = np.asarray(image.crop(box).convert("RGB"), dtype=np.float32)
    h, w = chip.shape[:2]
    if w < 90 or h < 60:
        return None
    edge = max(2, int(w * .045))
    left, right = np.median(chip[:, :edge], axis=1), np.median(chip[:, -edge:], axis=1)
    weights = np.linspace(0, 1, w)[None, :, None]
    background = left[:, None, :] * (1 - weights) + right[:, None, :] * weights
    contrast = np.linalg.norm(chip - background, axis=2)
    # Use occupancy, not merely edges: a cut through the center of a plain
    # bowl would otherwise look deceptively quiet.
    signal = (contrast[int(.10*h):int(.93*h)] > 41).mean(axis=0)
    smooth = cv2.blur(signal.astype(np.float32)[None,:], (max(7, round(.023*w)),1))[0]
    start, end = int(.26*w), int(.74*w)
    central_cost = smooth[start:end] + .13 * np.abs(np.arange(start, end) / w - .5)
    seam = int(np.argmin(central_cost)) + start
    before, after = smooth[int(.12*w):seam], smooth[seam:int(.88*w)]
    if not len(before) or not len(after):
        return None
    foreground=min(float(np.quantile(before,.78)), float(np.quantile(after,.78)))
    if foreground < .12 or smooth[seam] > foreground * .82:
        return None
    return [[x, y, x+seam, b], [x+seam, y, r, b]]


def slanted_photo_split(image, box):
    """Find a verified diagonal gap between explicitly captioned shards."""
    x, y, r, b = box
    chip = np.asarray(image.crop(box).convert("L"), dtype=np.float32)
    h, w = chip.shape
    if w < 150 or h < 100:
        return None
    top = np.median(chip[int(.10*h):int(.22*h)],axis=0)
    bottom = np.median(chip[int(.84*h):int(.95*h)],axis=0)
    ys = np.arange(int(.29*h),int(.74*h))
    background = top[None,:]*(1-ys[:,None]/h) + bottom[None,:]*ys[:,None]/h
    difference = np.abs(chip[ys] - background)
    results = []
    cols = np.arange(len(ys))
    for mid in range(int(w*.20),int(w*.68),max(3,round(w*.004))):
        for gradient in np.linspace(-.56,.56,25):
            xs = (mid+(ys-h*.5)*gradient).astype(int)
            if xs.min() < 5 or xs.max() >= w - 6:
                continue
            sampled = np.stack([difference[cols,xs+dx] for dx in range(-3,4)])
            cost = float((sampled>30).mean()) + .05*abs(mid/w-.44) + .035*abs(gradient)
            results.append((cost, mid, gradient))
    if not results:
        return None
    results.sort()
    cost, center, slope = results[0]
    distant = [other for other, mid, _ in results if abs(mid-center)>w*.04]
    vertical = [other for other, _, gradient in results if abs(gradient)<.03]
    if cost > .68 or not distant or not vertical or min(distant)-cost<.10 or min(vertical)-cost<.12:
        return None
    upper, lower = int(.27*h), int(.76*h)
    xu, xl = [x+round(center+(q-h*.5)*slope) for q in (upper,lower)]
    return [
        {"bbox_source":[x,y,max(xu,xl),b],"polygon_source":[[x,y],[xu,y],[xu,y+upper],[xl,y+lower],[xl,b],[x,b]]},
        {"bbox_source":[min(xu,xl),y,r,b],"polygon_source":[[xu,y],[r,y],[r,b],[xl,b],[xl,y+lower],[xu,y+upper]]},
    ]


def local_glyph_marks(image, scope, outlines, allowed, existing):
    """Reread small detached marks near source outlines, not ruler/caption text."""
    from src.artifact_crop_context import OCR_LOCK, number_reader
    from src.dense_rubbing import read_digit_patch
    x,y,r,b = scope
    gray = np.asarray(image.crop(scope).convert("L"))
    ink=(gray<198).astype("uint8")
    _, _, box_stats, _ = cv2.connectedComponentsWithStats(ink)
    chars=[]
    lo=max(5,round(gray.shape[1]*.0035))
    hi=max(28,round(gray.shape[1]*.020))
    for a,c,w,h,area in box_stats[1:]:
        if not lo<=h<=hi or not 2<=w<=hi or area<9 or w/h>1.45:
            continue
        chars.append([int(x+a),int(y+c),int(x+a+w),int(y+c+h)])
    proposals={}
    for a,c,d,e in chars:
        group=[a,c,d,e]
        for aa,cc,dd,ee in chars:
            if 0<=aa-group[2]<=hi*.36 and abs((c+e)-(cc+ee))<=hi*.49:
                group=union([group,[aa,cc,dd,ee]])
                break
        a,c,d,e=group
        if d-a>2*hi or a<4 or c<4 or d+4>=image.width or e+4>=image.height:
            continue
        px,py=round((a+d)/2),round((c+e)/2)
        if any(abs(px-p["point"][0])<=12 and abs(py-p["point"][1])<=12 for p in existing):
            continue
        if not any(u-8 <= px <= v+8 and -28 <= py-w <= 64
                   for u,_,v,w in outlines):
            continue
        proposals[(a,c,d,e)] = (px,py)
    output=[]
    with OCR_LOCK:
        reader=number_reader()
        # Larger, digit-sized ink wins the small CPU reread budget.
        for (a,c,d,e), point in sorted(proposals.items(),key=lambda it: -(it[0][3]-it[0][1]))[:70]:
            pad=max(7,round((e-c)*.45))
            patch=image.crop((a-pad,c-pad,d+pad,e+pad)).convert("L")
            value=read_digit_patch(patch,reader)
            if value and value[0] in allowed:
                output.append({"number":value[0],"point":[a-pad+round(value[1]),c-pad+round(value[2])],
                               "method":"local_glyph_reread"})
    return output



def photo_groups(image, lines, figures):
    groups, pending = [], []
    occupied = set()
    for line in sorted(lines, key=lambda row: (row["bbox"][1], row["bbox"][0])):
        num = re.match(r"\s*([1-9]\d*)[.．、]", line["text"])
        ids = codes(line["text"])
        if not num:
            continue
        part = nearest_photo(line, figures, image.width)
        if not part or tuple(part["bbox"]) in occupied:
            continue
        occupied.add(tuple(part["bbox"]))
        slot = num[1]
        side = list(SIDE.finditer(line["text"]))
        directional = [(m[1], codes(line["text"][m.end():side[i+1].start() if i+1 < len(side) else None]))
                       for i, m in enumerate(side)]
        if len(directional) == 2 and {label for label, _ in directional} == {"左","右"} and all(
                len(values) <= 1 for _, values in directional):
            subviews = explicit_photo_split(image, part["bbox"])
            polygons=slanted_photo_split(image,part["bbox"]) if not subviews else None
            if polygons is not None:
                subviews=[view["bbox_source"] for view in polygons]
            if subviews:
                by_side = {label: (values[0] if values else None) for label, values in directional}
                if by_side["左"] and by_side["左"] == by_side["右"]:
                    groups.append(proposal([slot+"左",slot+"右"], by_side["左"],
                                           subviews, line["text"], "explicit_sides_shared_code"))
                    if polygons: groups[-1]["views"]=polygons
                else:
                    for i, name in enumerate(("左","右")):
                        groups.append(proposal([slot+name], by_side[name], [subviews[i]],
                                               line["text"], "explicit_side_source_seam"))
                        if polygons: groups[-1]["views"]=[polygons[i]]
                continue
            pending.append({"slot": slot, "reason": "caption_has_two_sides_no_safe_seam"})
        elif len(ids) <= 1 and not side:
            groups.append(proposal([slot], ids[0] if ids else None, [part["bbox"]], line["text"], "local_panel_caption"))
    return groups, pending


def figure_outline_boxes(image, scope):
    x, y, r, b = scope
    gray = np.asarray(image.crop(scope).convert("L"))
    ink = (gray < 172).astype("uint8")
    kernel = np.ones((max(3, round(gray.shape[1] * .004)),
                      max(7, round(gray.shape[1] * .011))), dtype="uint8")
    joined = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, kernel)
    _, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    result = []
    for a, c, w, h, area in stats[1:]:
        if (.0011 <= w*h / gray.size <= .62 and
                w >= gray.shape[1] * .033 and h >= gray.shape[0] * .025 and area >= 100):
            result.append([int(x+a),int(y+c),int(x+a+w),int(y+c+h)])
    return [box for box in result if not any(
        box != outer and coverage(box, outer) > .85 and coverage(outer,box)<.88 for outer in result)]


def row_boxes(items, expected):
    """Complete-grid fallback only when the caption enumerates every slot."""
    rows = []
    for box in sorted(items,key=lambda b:(b[1]+b[3])/2):
        y = (box[1]+box[3])/2
        h = box[3]-box[1]
        row = next((row for row in rows if abs((row[0][1]+row[0][3])/2-y)
                    <= .46 * min(h, row[0][3]-row[0][1])), None)
        if row is None:
            rows.append([box])
        else:
            row.append(box)
    if len(items) != expected or not rows or any(len(row) < 2 for row in rows):
        return {}
    result = []
    for row in rows:
        row.sort(key=lambda b:b[0])
        if any(coverage(a,b)>.15 or a[2]>b[0]+.11*(a[2]-a[0]) for a,b in zip(row,row[1:])):
            return {}
        result.extend(row)
    return {str(i):b for i,b in enumerate(result,1)}


def attach_dash_companions(image, scope, outlines, selected):
    """Visible assembly dashes can connect unnumbered companion views only."""
    x0,y0,x1,y1=scope
    gray=np.asarray(image.crop(scope).convert("L"))
    _,_,stats,_=cv2.connectedComponentsWithStats((gray<177).astype("uint8"))
    short=min(gray.shape)
    dashes=[]
    for x,y,w,h,area in stats[1:]:
        major,minor=max(w,h),min(w,h)
        if (max(11,short*.008) <= major <= short*.063 and 2<=minor<=short*.009
                and major>=2.3*minor and area>=.32*w*h):
            dashes.append((x0+x+w/2,y0+y+h/2,w>=h,major,minor))
    outlines=[tuple(box) for box in outlines]
    owned={tuple(box):key for key,box in selected.items()}
    recovered=defaultdict(list)
    for _ in range(2):
        for px,py,horizontal,major,_minor in dashes:
            def score(box, side):
                if not horizontal:
                    box=(box[1],box[0],box[3],box[2])
                p,q=(px,py) if horizontal else (py,px)
                a,c,b,d=box
                span=b-a
                if not (c+.13*(d-c)<=q<=d-.12*(d-c)) or side*(p-(a+b)/2)<=0:
                    return None
                edge=b if side==1 else a
                distance=side*(p-edge)
                if not -min(span*.42,short*.060)<=distance<=short*.070:
                    return None
                return abs(distance)+abs((c+d)/2-q)*.04
            halves=[sorted((rank,box) for box in outlines if (rank:=score(box,side)) is not None)
                    for side in (1,-1)]
            if not all(halves) or any(len(half)>1 and half[1][0]-half[0][0]<short*.013 for half in halves):
                continue
            a,b=[half[0][1] for half in halves]
            if not horizontal and (not a[3] < py < b[1]
                                   or not 0 < b[1]-a[3] <= max(short*.072,major*2.8)):
                continue
            if coverage(a,b)>.12 or coverage(b,a)>.12 or (a in owned)==(b in owned):
                continue
            known,extra=(a,b) if a in owned else (b,a)
            slot=owned[known]
            if len(recovered[slot])<2:
                recovered[slot].append(list(extra))
                owned[extra]=slot
    return dict(recovered)



def line_number_boxes(image, scope, entries, source_path, digest):
    from src.artifact_crop_context import ocr_numbers, recover_isolated_numbers, recover_numbers
    x,y,r,b=scope
    xywh=(x,y,r-x,b-y)
    allowed=tuple(entries)
    outlines=figure_outline_boxes(image,scope)
    marks=ocr_numbers(source_path,digest,image.size,xywh,allowed)
    needed=tuple(n for n in allowed if n not in {a["number"] for a in marks})
    if needed:
        marks=[*marks,*recover_isolated_numbers(source_path,digest,image.size,xywh,needed,
                                               tuple(tuple(a["point"]) for a in marks))]
    needed=tuple(n for n in allowed if n not in {a["number"] for a in marks})
    if needed:
        marks=[*marks,*recover_numbers(source_path,digest,image.size,xywh,needed)]
    marks=[*marks,*local_glyph_marks(image,scope,outlines,allowed,marks)]
    ranked=defaultdict(list)
    for mark in marks:
        px,py=mark["point"]
        for box in outlines:
            a,c,d,e=box
            gap=py-e
            if not a-8<=px<=d+8 or not -28<=gap<=max(34,min(95,(e-c)*.43)):
                continue
            rank=abs(gap)/max(55,e-c) + abs(px-(a+d)/2)/max(30,d-a)
            ranked[mark["number"]].append((rank,tuple(box)))
    selected={}
    for slot, choices in ranked.items():
        choices=sorted(set(choices))
        if len(choices)==1 or choices[1][0]-choices[0][0]>.18:
            selected[slot]=list(choices[0][1])
    selected={name:box for name,box in selected.items() if list(selected.values()).count(box)==1}
    inferred=set()
    missing=set(allowed)-set(selected)
    if len(allowed)==3 and set(allowed)=={"1","2","3"} and len(missing)==1:
        area=min((box[2]-box[0])*(box[3]-box[1]) for box in selected.values())
        residual=[box for box in outlines if (box[2]-box[0])*(box[3]-box[1])>.38*area
                  and not any(coverage(box,prior)>.24 or coverage(prior,box)>.24 for prior in selected.values())]
        if len(residual)==1:
            slot=next(iter(missing))
            selected[slot]=residual[0]
            inferred.add(slot)
    return selected,inferred,attach_dash_companions(image,scope,outlines,selected)


def independent_caption_codes(image, rows):
    """A separate CPU reader flags questionable circled glyphs without rewriting them."""
    from src.artifact_crop_context import OCR_LOCK, number_reader
    votes = defaultdict(set)
    with OCR_LOCK:
        reader = number_reader()
        for raw in rows[:8]:
            x,y,r,b=(round(v) for v in raw["bbox"])
            chip=image.crop((max(0,x-4),max(0,y-3),min(image.width,r+4),min(image.height,b+3))).convert("RGB")
            if chip.width < 40 or chip.height < 12:
                continue
            result=reader(np.asarray(chip),use_det=False,use_cls=False)
            if not result.txts or not result.scores or result.scores[0]<.80:
                continue
            for m in LOOSE_CODE.finditer(result.txts[0]):
                key=code_skeleton(m.group())
                if key:
                    votes[key].add(re.sub(r"\s+","",m.group()).replace("：",":").replace("∶",":"))
    return votes


def code_skeleton(value):
    match=re.fullmatch(r"([A-Za-z]+\d+)\s*(?:[\u3400-\u9fff①-⑳@⓪])?\s*[:：∶]\s*(\d+(?:-\d+)?)",value.strip())
    return (match[1].upper(),match[2]) if match else None


def mark_code_conflicts(entries, audit):
    for entry in entries.values():
        expected=entry["artifact_no"]
        if not expected:
            continue
        candidates=audit.get(code_skeleton(expected),set())
        if candidates and candidates != {expected}:
            entry["source_conflict"]=True
            entry["artifact_code_evidence"]={"page_ocr":expected,"independent_crop_ocr":sorted(candidates)}
            entry["artifact_no"]=None



def figure_groups(image, lines, regions, source_path, digest):
    figures = [region for region in regions if region.get("category") == "figure"]
    if not figures:
        return {}
    plate_titles = [line for line in lines if PLATE.match(line["text"])]
    if len(plate_titles)==1:
        match=PLATE.match(plate_titles[0]["text"])
        groups,pending=photo_groups(image, lines, figures)
        return {"title":match[0], "kind":"color_plate" if match[1]=="彩版" else "monochrome_plate",
                "groups":groups, "pending":pending}
    titles=[line for line in lines if TITLE.match(line["text"]) and
            line.get("layout_label") not in {"header","number"}]
    if len(titles)!=1:
        return {}
    title=titles[0]
    caption=caption_after(title,lines)
    entries=read_entries(" ".join(line["text"] for line in caption))
    if len(entries)<2 or len(entries)>40:
        return {}
    boxes=[part["bbox"] for part in figures if 0 <= title["bbox"][1]-part["bbox"][3] or
            abs(title["bbox"][1]-part["bbox"][3]) <= image.height*.015]
    if not boxes:
        return {}
    scope=union(boxes)
    is_coin=bool(re.search(r"铜[币钱].*拓片|钱币.*拓片",title["text"]))
    by_slot=row_boxes(boxes,len(entries)) if is_coin and set(entries)=={
        str(i) for i in range(1,len(entries)+1)} else {}
    method="numbered_complete_panel" if by_slot else "printed_number_contour"
    inferred=set()
    companions={}
    if not by_slot:
        by_slot,inferred,companions=line_number_boxes(image,scope,entries,source_path,digest)
        mark_code_conflicts(entries, independent_caption_codes(image,caption))
    grouped=defaultdict(list)
    for slot,box in by_slot.items():
        entry=entries[slot]
        key="shared:"+entry["caption"] if entry["shared_id_evidence"] else "slot:"+slot
        grouped[key].append((slot,box))
    groups=[]
    for _, members in grouped.items():
        members.sort(key=lambda row:int(row[0]))
        slots=[slot for slot,_ in members]
        views=[view for slot,box in members for view in [box,*companions.get(slot,[])]]
        entry=entries[slots[0]]
        groups.append(proposal(slots, entry["artifact_no"], views, entry["caption"],
                               "complete_panel_residual" if any(slot in inferred for slot in slots)
                               else "source_dash_companion" if any(slot in companions for slot in slots) else method,
                               conflict=bool(entry.get("source_conflict"))))
        if entry.get("artifact_code_evidence"):
            groups[-1]["artifact_code_evidence"]=entry["artifact_code_evidence"]
    return {"title":title["text"],"kind":"rubbing" if "拓片" in title["text"] else "line_drawing",
            "groups":groups, "pending":[{"slot":slot,"reason":"missing_number_or_source_outline"}
                                       for slot in entries if slot not in by_slot]}




def reconcile_body_figure_numbers(bundle, source_lines):
    """Prefer a unique specimen line that explicitly cites this figure and slot.

    A matching numeric suffix alone is not evidence: different layers may reuse
    the same unit and serial. Only replace the circled glyph after an exact
    figure-slot citation, and retain both readings as review evidence.
    """
    title = TITLE.match(bundle.get("title", ""))
    if not title:
        return
    label = re.sub(r"\s+", "", title.group())
    for group in bundle.get("groups", []):
        slots = group.get("slots", [])
        prior = group.get("artifact_no")
        if not prior or len(slots) != 1 or not str(slots[0]).isdigit():
            continue
        target = re.compile(r"(?<![零一二三四五六七八九十〇0-9])"+re.escape(label)+
                            r"[,，、.．]\s*"+re.escape(str(slots[0]))+r"(?![\d、~～\-])")
        support = []
        cleaned_prior = code_skeleton(prior)
        for row in source_lines:
            text = row["text"]
            if "标本" not in text or not target.search(re.sub(r"\s+", "", text)):
                continue
            found = codes(text)
            if len(found) != 1 or code_skeleton(found[0]) != cleaned_prior:
                continue
            support.append({**row, "artifact_no": found[0]})
        if not support or len({row["artifact_no"] for row in support}) != 1:
            continue
        value = support[0]["artifact_no"]
        group["body_reference_evidence"] = support
        if value != prior:
            group["artifact_no"] = value
            group["source_conflict"] = True
            group["caption_artifact_no"] = prior

def proven_artifact_code(group):
    """Accept only source-backed suggestions; never return an archive identity."""
    value = group.get("artifact_no")
    if not isinstance(value, str) or codes(value) != [value]:
        return None
    caption = group.get("caption") or ""
    method = group.get("method")
    slots = [str(slot) for slot in group.get("slots", [])]
    body = group.get("body_reference_evidence") or []
    if group.get("source_conflict"):
        if body and all(row.get("line_id") and row.get("scan_index") and
                        row.get("artifact_no") == value and codes(row.get("text", "")) == [value]
                        for row in body):
            return value
        return None
    if method in {"explicit_side_source_seam", "explicit_sides_shared_code"}:
        marks = list(SIDE.finditer(caption))
        if len(marks) != 2 or not slots:
            return None
        side_codes = {mark[1]: codes(caption[mark.end():marks[i+1].start() if i+1<len(marks) else None])
                      for i, mark in enumerate(marks)}
        return value if all(side_codes.get(slot[-1]) == [value] for slot in slots) else None
    if method == "local_panel_caption":
        return value if codes(caption) == [value] else None
    entries = read_entries(caption)
    return value if slots and all(entries.get(slot, {}).get("artifact_no") == value for slot in slots) else None
