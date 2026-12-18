"""Local document library, IIIF resources, cross-volume index, gallery, search and review endpoints."""
from __future__ import annotations

import io
import json
import re
import threading
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select, or_, func
from sqlalchemy.exc import OperationalError
from src.db.models import (
    AltoBlock,
    AltoLine,
    AltoPage,
    Artifact,
    ArtifactOccurrence,
    Canvas,
    IiifRange,
    ImageAsset,
    ImageOccurrence,
    Manifest,
    PlateFigure,
    ReviewTask,
    Work,
)
from src.db.session import get_session, init_db
from src.iiif.generator import IiifBuilder
from src.artifact_attributes import normalize_code
from src.artifact_identity import identity_state
from src.source_types import SOURCE_LABELS, source_type


_COLON_RE = re.compile(r"[∶︰：:]")
_SPACE_RE = re.compile(r"[\u3000\s]+")
_NUM_CAPTION_RE = re.compile(r"^(\d+)[\.．、\s]\s*(.+)$")
_SPECIMEN_EXTRACT_RE = re.compile(
    r"([A-Za-z0-9\u4e00-\u9fa5①-⑳Ⅰ-Ⅻ]+[∶︰：:][A-Za-z0-9\-～~—\.]+)"
)


class LibraryHTTPServer(ThreadingHTTPServer):
    agent_runs = None
    ocr_review_jobs = None
    document_review = None

    def server_close(self):
        if self.agent_runs is not None:
            self.agent_runs.close()
        if self.ocr_review_jobs is not None:
            self.ocr_review_jobs.close()
        if self.document_review is not None:
            self.document_review.close()
        super().server_close()


def _norm_text(text: str | None) -> str:
    if not text:
        return ""
    s = _COLON_RE.sub(":", text)
    s = _SPACE_RE.sub(" ", s).strip().lower()
    return s


def _structure_toc_items(doc: dict, view: dict) -> list[dict]:
    """Decorate a parent-first core view without re-filtering model decisions."""
    raw = view["items"]
    by_id = {item["id"]: item for item in raw}
    accepted = []
    for item in raw:
        rule_item = item.get("source_method", "auto_heading") == "auto_heading"
        if rule_item and not validate_heading_title(item["title"], item["level"])[0]:
            continue
        title = re.sub(r"\u3000+", " ", (item["title"] or "").strip())
        accepted.append({
            **item, "manifest_id": doc["id"], "work_title": doc["title"],
            "short_title": doc["short_title"], "title": title,
            "source_method": item.get("source_method", "auto_heading"),
            "review_status": item.get("review_status", "baseline"),
            "_norm": _norm_text(f"{doc['title']} {title}"),
        })
    included = {item["id"] for item in accepted}
    for item in accepted:
        parent, seen = item.get("parent_id"), set()
        while parent is not None and parent not in included:
            if parent in seen or parent not in by_id:
                parent = None
                break
            seen.add(parent)
            parent = by_id[parent].get("parent_id")
        item["parent_id"] = parent
    return accepted


def _norm_tokens(query: str) -> list[str]:
    q = _norm_text(query)
    return [t for t in q.split(" ") if t]


def _matches(norm_haystack: str, tokens: list[str]) -> bool:
    if not tokens:
        return True
    return all(t in norm_haystack for t in tokens)


def _short_vol_title(title: str) -> str:
    m = re.search(r"(第[一二三四五六七八九十\d]+卷)", title)
    if m:
        return m.group(1)
    return title.replace("-已复", "")


def _extract_vessel_name(snippet: str) -> str:
    if not snippet:
        return ""
    s = snippet.strip().splitlines()[0]
    if s.startswith("标本"):
        return ""
    m = _NUM_CAPTION_RE.match(s)
    if m:
        s = m.group(2).strip()
    if re.search(r"\s+\d+[\.．、]", s):
        return ""
    s = re.sub(r"[（\(][^）\)]*[）\)]", "", s).strip()
    s = re.sub(r"(正面|背面|侧面|底面|内底|外底|俯视|仰视)$", "", s).strip()
    if len(s) > 24 or len(s) < 2:
        return ""
    return s


def _classify_figure_group(category: str, fnum: str, text: str) -> str:
    if category == "line_drawing":
        if fnum.startswith(("图1.1", "图1.2")):
            return "第一章 · 历史沿革与工作概况图"
        if fnum.startswith("图1.3"):
            return "第三章 · 探方分布与地层剖面图"
        if fnum.startswith("图2.1"):
            return "宋元遗迹 · 房址/窑炉/灰坑平剖面图"
        if fnum.startswith("图3.1"):
            return "明清遗迹 · 窑炉/作坊/遗迹平剖面图"
        if "青白釉" in text:
            return "器物线图 · 青白釉瓷器"
        if "卵白釉" in text:
            return "器物线图 · 卵白釉瓷器"
        if "青花" in text:
            return "器物线图 · 青花瓷器"
        if any(k in text for k in ("红绿彩", "铁彩", "蓝釉", "五彩")):
            return "器物线图 · 彩绘与颜色釉瓷"
        if any(k in text for k in ("黑釉", "酱釉", "青釉", "白釉")):
            return "器物线图 · 白釉/青釉/黑釉/酱釉"
        if any(k in text for k in ("匣钵", "垫钵", "垫饼")):
            return "器物线图 · 匣钵与窑具"
        return "器物线图 · 综合出土遗物与标本"
    else:
        if fnum.startswith("图版2.1") or "遗迹" in text:
            return "遗迹图版 · 探方地层与遗迹现场"
        if "青白釉" in text:
            if "碗" in text:
                return "青白釉图版 · 碗类标本"
            if any(k in text for k in ("盘", "碟", "杯", "高足杯")):
                return "青白釉图版 · 盘/碟/杯/高足杯"
            return "青白釉图版 · 壶/瓶/罐/盒/器盖等"
        if "卵白釉" in text:
            return "卵白釉图版 · 碗/盘/杯/壶/瓶等"
        if "青花" in text:
            if "碗" in text:
                return "青花瓷图版 · 碗类标本"
            if any(k in text for k in ("盘", "碟", "杯", "高足杯")):
                return "青花瓷图版 · 盘/碟/杯/高足杯"
            return "青花瓷图版 · 瓶/罐/壶/炉/杂器"
        if any(k in text for k in ("红绿彩", "铁彩", "蓝釉", "五彩")):
            return "彩瓷与颜色釉 · 红绿彩/蓝釉/铁彩"
        if any(k in text for k in ("黑釉", "酱釉", "青釉", "白釉")):
            return "单色釉图版 · 白釉/青釉/黑釉/酱釉"
        if any(k in text for k in ("匣钵", "垫钵", "垫饼")):
            return "窑具图版 · 匣钵/垫钵/垫饼"
        return "综合器物彩色图版"

def validate_heading_title(title: str, level: int = None) -> tuple[bool, str]:
    """Automatically validate candidate headings scanned from OCR/TOC ranges.
    Rejects footnotes, commentary annotations, dimension measurements, and narrative sentences.
    """
    if not title:
        return False, "empty"
    t = re.sub(r"\u3000+", " ", title).strip()
    if len(t) < 2:
        return False, "too_short"

    # 1. Author credits / editorial attribution (e.g. 第一部分：丁雨、翁彦俊...)
    if re.search(r"^(?:第[一二三四五六七八九十]+[部分章节]|附录)\s*[:：]", t):
        return False, "author_credit"

    # 2. Footnotes, commentary annotations, references, citations
    if re.search(
        r"^(?:\[?\s*(?:注|注释|脚注|附注|按|参见|见|考|同上|同前|译者注|编者注)\b|"
        r"[（(〔［【]\s*(?:注|按|附注|见|参见)\s*[\d一二三四五六七八九十]*\s*[)）〕］】])",
        t,
    ):
        return False, "annotation_marker"

    if re.search(
        r"(?:同上书|同上引|同前引|同上揭|见图版|详见|参见本报告|引自|选自|摘自|"
        r"未能拼成一件|为显示整体面貌|在解剖.*?时|详情参见|藏于|馆藏|详见地层描述|选采自)",
        t,
    ):
        return False, "citation_or_footnote"

    if re.search(r"^\d+[、.．]\s*(?:图版|参见|见|同上|据|经.*?分析|根据|标本\d+未能)", t):
        return False, "footnote_reference"

    # 3. Measurement / dimension sentences starting with numbers
    if re.search(
        r"^\d+(?:\.\d+)*\s*[、，,]\s*(?:残?高|残?长|残?宽|厚|深|底径|口径|足径|孔径|腹径|内径|外径|直径|通高|南北|东西|进风道|构件|方框|墙体|缸体|区域|硬面|土质|出土|器内|器外|白胎|灰胎|红胎|胎料堆|煤堆|颜料堆|方向)",
        t,
    ):
        return False, "measurement_lead"

    if re.search(r"^\d+(?:\.\d+)?\s*(?:米|厘米|毫米|cm|mm|m)\b", t):
        return False, "dimension_lead"

    if re.search(r"\d+(?:\.\d+)?\s*(?:米|厘米|毫米)\s*[，,。；;]", t):
        return False, "measurement_sentence"

    # 4. Punctuation: full stop or semicolon mid-text indicates full sentences or paragraph fragments
    if "。" in t or "；" in t or ";" in t:
        return False, "sentence_punctuation"

    # 5. Narrative paragraphs with multiple commas outside brackets
    clean_paren = re.sub(r"[（(].*?[)）]", "", t)
    if clean_paren.count("，") >= 2 or clean_paren.count(",") >= 2:
        return False, "multiple_commas_narrative"

    if len(t) > 65:
        return False, "too_long"

    return True, "valid"


def _parse_line_drawing_artifacts(fig_num: str, cap: str, title: str) -> list[str]:
    """Extract individual specimen / artifact names from line drawing caption or title."""
    items = []
    if cap:
        parts = re.findall(
            r"(?:^|\s)([\d～~、,，\s]+\s*[.．、]\s*[^（(\n]+[（(][^）)]+[)）])", cap
        )
        for p in parts:
            p_clean = re.sub(r"\s+", " ", p).strip()
            if len(p_clean) < 90 and not re.search(
                r"(?:米|厘米|未能拼成|厚|高|深|宽)", p_clean
            ):
                items.append(p_clean)
    if not items and title:
        clean = re.sub(r"^图\d+(?:\.\d+)*\s*", "", title).strip()
        if clean:
            items.append(clean)
    return items


def _compute_plate_subfigures(
    cw: int, ch: int, print_blocks: list[tuple[int, int, int, int, str]]
) -> tuple[str, list[dict]]:
    """Given print_space blocks (x, y, w, h, text) on a plate canvas,
    return (plate_summary_title, list_of_subfigure_dicts).
    """
    numbered = []
    summaries = []
    for bx, by, bw, bh, btxt in print_blocks:
        txt = btxt.strip()
        if not txt:
            continue
        m = _NUM_CAPTION_RE.match(txt)
        if m and len(txt) < 120:
            numbered.append((bx, by, bw, bh, txt, m.group(1)))
        elif by > ch * 0.72 and len(txt) < 80:
            summaries.append(txt)

    plate_title = " · ".join(dict.fromkeys(summaries))

    numbered.sort(key=lambda item: (item[1], item[0]))
    rows: list[list[tuple[int, int, int, int, str, str]]] = []
    for item in numbered:
        if not rows or abs(item[1] - rows[-1][0][1]) > 42:
            rows.append([item])
        else:
            rows[-1].append(item)

    sub_figs = []
    for r_idx, row in enumerate(rows):
        row.sort(key=lambda item: item[0])
        if r_idx == 0:
            row_top = int(ch * 0.11)
        else:
            prev_bottom = max(it[1] + it[3] for it in rows[r_idx - 1])
            row_top = prev_bottom + 14
        row_bottom = max(it[1] + it[3] for it in row) + 8
        photo_h = max(60, row_bottom - row_top)

        n_cols = len(row)
        for c_idx, (bx, by, bw, bh, txt, num_str) in enumerate(row):
            center_x = bx + bw / 2
            if n_cols == 1:
                if center_x < cw * 0.43:
                    x = int(cw * 0.12)
                    w = int(cw * 0.37)
                elif center_x > cw * 0.57:
                    x = int(cw * 0.51)
                    w = int(cw * 0.37)
                else:
                    x = int(cw * 0.12)
                    w = int(cw * 0.76)
            elif n_cols == 2:
                if c_idx == 0:
                    x = int(cw * 0.12)
                    w = int(cw * 0.37)
                else:
                    x = int(cw * 0.51)
                    w = int(cw * 0.37)
            else:
                usable_w = int(cw * 0.78)
                col_w = usable_w // n_cols
                x = int(cw * 0.11) + c_idx * col_w
                w = col_w - 8

            xywh = f"{x},{row_top},{w},{photo_h}"
            sub_figs.append(
                {
                    "sub_index": num_str,
                    "caption": txt,
                    "caption_xywh": f"{bx},{by},{bw},{bh}",
                    "xywh": xywh,
                }
            )

    return plate_title, sub_figs


def _build_index_cache(engine, toc_source: str = "auto", region_roots=None) -> dict:
    """Build an in-memory multi-volume index of documents, TOC, figures, gallery tree, and cross-volume artifacts."""
    with get_session(engine) as session:
        doc_rows = session.execute(
            select(Manifest, Work)
            .join(Work, Manifest.work_id == Work.id)
            .order_by(Work.title)
        ).all()

        documents = []
        manifest_meta = {}
        for m, w in doc_rows:
            short = _short_vol_title(w.title)
            meta = {
                "id": m.id,
                "work_id": w.id,
                "namespace": w.metadata_json.get("source_namespace") or w.site_name or "legacy-corpus",
                "slug": w.slug,
                "title": w.title,
                "short_title": short,
                "pages": m.total_pages,
            }
            documents.append(meta)
            manifest_meta[m.id] = meta

        canvases_by_id = {}
        for c in session.scalars(select(Canvas)):
            canvases_by_id[c.id] = {
                "id": c.id,
                "manifest_id": c.manifest_id,
                "scan_index": c.scan_index,
                "printed_page": c.printed_page_label,
                "domain": c.page_domain,
                "width": c.width,
                "height": c.height,
                "revision": c.revision_no,
            }

        blocks_by_canvas: dict[str, list[tuple[int, int, int, int, str, str, str]]] = (
            defaultdict(list)
        )
        for cid, btype, zone, x, y, w, h, txt in session.execute(
            select(
                AltoBlock.canvas_id,
                AltoBlock.block_type,
                AltoBlock.page_zone,
                AltoBlock.x,
                AltoBlock.y,
                AltoBlock.w,
                AltoBlock.h,
                AltoBlock.content_text,
            ).order_by(AltoBlock.y, AltoBlock.x)
        ).all():
            if txt:
                blocks_by_canvas[cid].append(
                    (x, y, w, h, txt.strip(), btype or "", zone or "")
                )

        cropped_fig_ids = set(
            session.scalars(
                select(ImageOccurrence.plate_figure_id).where(
                    ImageOccurrence.plate_figure_id.is_not(None)
                )
            ).all()
        )

        raw_figures = session.execute(
            select(PlateFigure).order_by(PlateFigure.canvas_id, PlateFigure.figure_number)
        ).all()
        caption_block_ids = {pf.caption_block_id for (pf,) in raw_figures if pf.caption_block_id}

        figures = []
        sub_figures_flat = []
        figures_by_canvas = defaultdict(list)
        plate_toc_by_manifest = defaultdict(list)
        specimen_fig_map = defaultdict(list)

        for (pf,) in raw_figures:
            c_info = canvases_by_id.get(pf.canvas_id)
            m_info = manifest_meta.get(pf.manifest_id)
            if not c_info or not m_info:
                continue

            cw, ch = c_info["width"], c_info["height"]
            c_blocks = blocks_by_canvas.get(pf.canvas_id, [])
            print_blocks = [
                (bx, by, bw, bh, btxt)
                for bx, by, bw, bh, btxt, btype, bzone in c_blocks
                if bzone == "print_space"
            ]

            fig_num = (pf.figure_number or "").strip()
            raw_cap = (pf.caption_text or "").strip()
            is_plate = fig_num.startswith(("图版", "彩版")) or (
                pf.crop_h is not None and pf.crop_h <= 80 and ("图版" in raw_cap or raw_cap.startswith("彩版"))
            )

            is_photo = pf.figure_category == "photo" and fig_num.startswith("照片")
            sub_figs = []
            if is_photo:
                display_title = full_caption = raw_cap or fig_num
                xywh = f"{pf.crop_x},{pf.crop_y},{pf.crop_w},{pf.crop_h}"
                for code_match in _SPECIMEN_EXTRACT_RE.findall(raw_cap):
                    specimen_fig_map[(m_info["namespace"], normalize_code(code_match))].append({
                        "manifest_id": pf.manifest_id, "work_title": m_info["title"],
                        "short_title": m_info["short_title"], "canvas_id": pf.canvas_id,
                        "scan_index": c_info["scan_index"], "printed_page": c_info["printed_page"],
                        "role": "plate", "source_type": "caption", "media_type": "photo",
                        "figure_number": fig_num, "snippet": raw_cap, "xywh": xywh,
                        "thumb_url": f"/api/figure_image?id={pf.id}",
                    })
            elif is_plate:
                plate_title, sub_figs_raw = _compute_plate_subfigures(
                    cw, ch, print_blocks
                )
                display_title = (
                    f"{fig_num} · {plate_title}" if plate_title else fig_num or raw_cap
                )
                sub_captions = [sf["caption"] for sf in sub_figs_raw]
                full_caption = (
                    f"{plate_title} — " + " | ".join(sub_captions)
                    if plate_title and sub_captions
                    else (" | ".join(sub_captions) if sub_captions else display_title)
                )
                if pf.crop_h is None or pf.crop_h <= 80:
                    xywh = f"{int(cw * 0.10)},{int(ch * 0.09)},{int(cw * 0.80)},{int(ch * 0.83)}"
                else:
                    xywh = f"{pf.crop_x},{pf.crop_y},{pf.crop_w},{pf.crop_h}"

                for sf in sub_figs_raw:
                    sf_url = f"/api/figure_image?id={pf.id}&xywh={sf['xywh']}"
                    sf_entry = {
                        "id": f"{pf.id}_sub_{sf['sub_index']}",
                        "parent_figure_id": pf.id,
                        "manifest_id": pf.manifest_id,
                        "work_title": m_info["title"],
                        "short_title": m_info["short_title"],
                        "canvas_id": pf.canvas_id,
                        "scan_index": c_info["scan_index"],
                        "printed_page": c_info["printed_page"],
                        "figure_number": f"{fig_num}-{sf['sub_index']}",
                        "category": "sub_plate",
                        "title": f"{fig_num}（{sf['sub_index']}）{plate_title}",
                        "caption": sf["caption"],
                        "xywh": sf["xywh"],
                        "image_url": sf_url,
                        "_norm": _norm_text(
                            f"{m_info['title']} {fig_num} {plate_title} {sf['caption']}"
                        ),
                    }
                    sub_figs.append(sf_entry)
                    sub_figures_flat.append(sf_entry)

                    for code_match in _SPECIMEN_EXTRACT_RE.findall(sf["caption"]):
                        norm_c = normalize_code(code_match)
                        specimen_fig_map[(m_info["namespace"],norm_c)].append(
                            {
                                "manifest_id": pf.manifest_id,
                                "work_title": m_info["title"],
                                "short_title": m_info["short_title"],
                                "canvas_id": pf.canvas_id,
                                "scan_index": c_info["scan_index"],
                                "printed_page": c_info["printed_page"],
                                "role": "plate",
                                "source_type": "caption",
                                "media_type": "photo",
                                "figure_number": f"{fig_num}（{sf['sub_index']}）",
                                "snippet": sf["caption"],
                                "xywh": sf["xywh"],
                                "thumb_url": sf_url,
                            }
                        )
            else:
                extra_lines = []
                for bx, by, bw, bh, btxt in print_blocks:
                    if btxt != raw_cap and (
                        _NUM_CAPTION_RE.match(btxt)
                        or ("∶" in btxt or "︰" in btxt)
                        and len(btxt) < 160
                    ):
                        extra_lines.append(btxt)
                display_title = raw_cap.splitlines()[0] if raw_cap else fig_num
                full_caption = raw_cap
                if extra_lines:
                    extra_joined = " ".join(extra_lines)
                    if extra_joined not in full_caption:
                        full_caption = f"{full_caption}\n{extra_joined}".strip()
                xywh = f"{pf.crop_x},{pf.crop_y},{pf.crop_w},{pf.crop_h}"

                for code_match in _SPECIMEN_EXTRACT_RE.findall(full_caption):
                    norm_c = normalize_code(code_match)
                    specimen_fig_map[(m_info["namespace"],norm_c)].append(
                        {
                            "manifest_id": pf.manifest_id,
                            "work_title": m_info["title"],
                            "short_title": m_info["short_title"],
                            "canvas_id": pf.canvas_id,
                            "scan_index": c_info["scan_index"],
                            "printed_page": c_info["printed_page"],
                            "role": "drawing",
                            "source_type": "caption",
                            "media_type": "line_drawing",
                            "figure_number": fig_num or "插图",
                            "snippet": display_title,
                            "xywh": xywh,
                            "thumb_url": f"/api/figure_image?id={pf.id}",
                        }
                    )

            fig_cat = "plate" if is_plate or is_photo else "line_drawing"
            group_name = _classify_figure_group(
                fig_cat, fig_num, f"{display_title} {full_caption}"
            )
            for sf in sub_figs:
                sf["group_name"] = group_name
                sf["_norm"] = f"{sf['_norm']} {_norm_text(group_name)}"

            fig_obj = {
                "id": pf.id,
                "manifest_id": pf.manifest_id,
                "work_title": m_info["title"],
                "short_title": m_info["short_title"],
                "canvas_id": pf.canvas_id,
                "scan_index": c_info["scan_index"],
                "printed_page": c_info["printed_page"],
                "figure_number": fig_num or "图版",
                "category": fig_cat,
                "group_name": group_name,
                "title": display_title,
                "caption": full_caption,
                "xywh": xywh,
                "has_crop": pf.id in cropped_fig_ids or is_plate or is_photo,
                "image_url": f"/api/figure_image?id={pf.id}",
                "sub_figures": sub_figs,
                "_norm": _norm_text(
                    f"{m_info['title']} {group_name} {fig_num} {display_title} {full_caption}"
                ),
            }
            figures.append(fig_obj)
            figures_by_canvas[pf.canvas_id].append(fig_obj)

            if is_plate:
                plate_toc_by_manifest[pf.manifest_id].append((fig_obj, sub_figs))

        figures.sort(key=lambda f: (f["work_title"], f["scan_index"], f["figure_number"]))
        sub_figures_flat.sort(
            key=lambda f: (f["work_title"], f["scan_index"], f["figure_number"])
        )

        # Build Gallery Left Sidebar Navigation Tree & Glaze/Shape Facets (down to artifact items)
        gallery_volumes_tree = []
        for doc in documents:
            mid = doc["id"]
            vol_figs = [f for f in figures if f["manifest_id"] == mid]
            groups_map = defaultdict(list)
            for f in vol_figs:
                groups_map[f["group_name"]].append(f)
            group_list = []
            for gname, gitems in groups_map.items():
                items_with_artifacts = []
                for x in gitems:
                    if x["sub_figures"]:
                        fig_artifacts = [
                            {
                                "id": sf["id"],
                                "figure_number": sf["figure_number"],
                                "title": sf["title"],
                                "caption": sf["caption"],
                                "xywh": sf["xywh"],
                                "image_url": sf["image_url"],
                                "scan_index": sf["scan_index"],
                                "printed_page": sf["printed_page"],
                                "canvas_id": sf["canvas_id"],
                                "manifest_id": sf["manifest_id"],
                                "short_title": sf.get("short_title", x["short_title"]),
                            }
                            for sf in x["sub_figures"]
                        ]
                    else:
                        parsed_arts = _parse_line_drawing_artifacts(
                            x["figure_number"], x["caption"], x["title"]
                        )
                        fig_artifacts = [
                            {
                                "id": f"{x['id']}_art_{idx}",
                                "figure_number": x["figure_number"],
                                "title": f"[{x['figure_number']}] {p_txt}",
                                "caption": p_txt,
                                "xywh": x["xywh"],
                                "image_url": x["image_url"],
                                "scan_index": x["scan_index"],
                                "printed_page": x["printed_page"],
                                "canvas_id": x["canvas_id"],
                                "manifest_id": x["manifest_id"],
                                "short_title": x["short_title"],
                            }
                            for idx, p_txt in enumerate(parsed_arts)
                        ]
                    items_with_artifacts.append(
                        {
                            "id": x["id"],
                            "manifest_id": x["manifest_id"],
                            "short_title": x["short_title"],
                            "canvas_id": x["canvas_id"],
                            "scan_index": x["scan_index"],
                            "printed_page": x["printed_page"],
                            "figure_number": x["figure_number"],
                            "category": x["category"],
                            "title": x["title"],
                            "caption": x["caption"],
                            "xywh": x["xywh"],
                            "image_url": x["image_url"],
                            "artifacts": fig_artifacts,
                            "sub_figures": fig_artifacts,
                        }
                    )
                group_list.append(
                    {
                        "group": gname,
                        "count": len(gitems),
                        "sub_count": sum(len(it["artifacts"]) for it in items_with_artifacts),
                        "items": items_with_artifacts,
                    }
                )
            gallery_volumes_tree.append(
                {
                    "manifest_id": mid,
                    "title": doc["title"],
                    "short_title": doc["short_title"],
                    "total_figures": len(vol_figs),
                    "total_sub_figures": sum(
                        sum(len(it["artifacts"]) for it in g["items"]) for g in group_list
                    ),
                    "groups": group_list,
                }
            )

        glaze_keywords = [
            "青花",
            "青白釉",
            "白釉",
            "卵白釉",
            "青釉",
            "酱釉",
            "黑釉",
            "蓝釉",
            "红绿彩",
            "铁彩",
            "匣钵",
            "垫钵",
            "垫饼",
            "剖面",
        ]
        shape_keywords = [
            "碗",
            "杯",
            "盘",
            "罐",
            "高足杯",
            "器盖",
            "瓶",
            "壶",
            "盒",
            "炉",
            "碟",
            "匜",
            "匣钵",
            "器座",
        ]
        glaze_facets = []
        for kw in glaze_keywords:
            cnt = sum(1 for f in figures if kw in f["title"] or kw in f["caption"])
            sub_cnt = sum(
                1 for sf in sub_figures_flat if kw in sf["title"] or kw in sf["caption"]
            )
            if cnt > 0:
                glaze_facets.append({"name": kw, "count": cnt, "sub_count": sub_cnt})

        shape_facets = []
        for kw in shape_keywords:
            cnt = sum(1 for f in figures if kw in f["title"] or kw in f["caption"])
            if cnt > 0:
                shape_facets.append({"name": kw, "count": cnt})

        # 6. Build Complete Multi-Volume TOC (covering Vol 1-2 chapters AND Vol 3-5 plates)
        toc_all = []
        toc_runs = {}
        from src.toc_structure import toc_view

        for doc in documents:
            mid = doc["id"]
            structure = toc_view(session, mid, source=toc_source)
            toc_runs[mid] = structure.get("run")
            structure_items = _structure_toc_items(doc, structure)
            has_high_level_toc = any(
                (item["level"] if item.get("source_method", "").startswith("local_model")
                 else item.get("rule_level", item["level"])) <= 3
                for item in structure_items
            )

            if has_high_level_toc:
                toc_all.extend(structure_items)
            else:
                plate_items = plate_toc_by_manifest.get(mid, [])
                plate_items.sort(key=lambda pair: pair[0]["scan_index"])
                current_prefix = None
                for fig_obj, sub_figs in plate_items:
                    fnum = fig_obj["figure_number"]
                    m_pref = re.match(r"^(图版\d+\.\d+)", fnum)
                    prefix = m_pref.group(1) if m_pref else "图版目录"
                    if prefix != current_prefix:
                        current_prefix = prefix
                        sec_desc = (
                            "遗迹与地层图版"
                            if prefix.endswith(".1")
                            else "出土器物标本图版"
                        )
                        toc_all.append(
                            {
                                "id": f"plate_group_{mid}_{prefix}",
                                "parent_id": None,
                                "manifest_id": mid,
                                "work_title": doc["title"],
                                "short_title": doc["short_title"],
                                "level": 1,
                                "title": f"{prefix} 系列 · {sec_desc}",
                                "section_number": prefix,
                                "canvas_id": fig_obj["canvas_id"],
                                "scan_index": fig_obj["scan_index"],
                                "printed_page": fig_obj["printed_page"],
                                "xywh": fig_obj["xywh"],
                                "source_method": "figure_index",
                                "review_status": "baseline",
                                "_norm": _norm_text(
                                    f"{doc['title']} {prefix} {sec_desc}"
                                ),
                            }
                        )
                    sub_count = len(sub_figs)
                    suffix = f"（共 {sub_count} 帧）" if sub_count else ""
                    toc_all.append(
                        {
                            "id": f"plate_toc_{fig_obj['id']}",
                            "parent_id": f"plate_group_{mid}_{prefix}",
                            "manifest_id": mid,
                            "work_title": doc["title"],
                            "short_title": doc["short_title"],
                            "level": 2,
                            "title": f"{fig_obj['title']}{suffix}",
                            "section_number": fnum,
                            "canvas_id": fig_obj["canvas_id"],
                            "scan_index": fig_obj["scan_index"],
                            "printed_page": fig_obj["printed_page"],
                            "xywh": fig_obj["xywh"],
                            "source_method": "figure_index",
                            "review_status": "baseline",
                            "_norm": fig_obj["_norm"],
                        }
                    )
                    for sf in sub_figs:
                        toc_all.append(
                            {
                                "id": sf["id"],
                                "parent_id": f"plate_toc_{fig_obj['id']}",
                                "manifest_id": mid,
                                "work_title": doc["title"],
                                "short_title": doc["short_title"],
                                "level": 6,
                                "title": f"[{fnum}] {sf['caption']}",
                                "section_number": sf["figure_number"],
                                "canvas_id": sf["canvas_id"],
                                "scan_index": sf["scan_index"],
                                "printed_page": sf["printed_page"],
                                "xywh": sf["xywh"],
                                "source_method": "figure_index",
                                "review_status": "baseline",
                                "_norm": sf["_norm"],
                            }
                        )

        # 7. Build Cross-Volume Artifact & Excavation Unit Index
        attribute_records = {
            a.id: {
                "id": a.id, "work_id": a.work_id,
                **identity_state(a),
                "artifact_type": a.artifact_type, "typology": a.typology,
                "excavation_unit": a.excavation_unit, "stratum": a.stratum,
                "material": a.material, "period": a.period,
                "decoration": a.decoration, "measurements": a.measurements,
                "review_status": a.review_status,
                "field_status": {
                    name: state["status"] for name, state in
                    a.metadata_json.get("attribute_workflow", {}).get("fields", {}).items()
                },
            }
            for a in session.scalars(select(Artifact))
        }
        occ_rows = session.execute(
            select(
                Artifact.id,
                Artifact.artifact_no,
                Artifact.excavation_unit,
                ArtifactOccurrence.canvas_id,
                ArtifactOccurrence.context_snippet,
                ArtifactOccurrence.target_xywh,
                ArtifactOccurrence.role,
                ArtifactOccurrence.layout_block_id,
                AltoBlock.block_type,
                AltoBlock.content_text,
            ).join(Artifact, ArtifactOccurrence.artifact_id == Artifact.id)
            .outerjoin(AltoBlock, ArtifactOccurrence.layout_block_id == AltoBlock.id)
        ).all()

        artifacts_by_code = {}
        entries_by_artifact = {}
        entries_by_source_code = defaultdict(list)
        unit_counter = Counter()
        unit_cross_counter = Counter()

        for artifact_id, raw_no, exc_unit, cid, snippet, t_xywh, occurrence_role, block_id, block_type, block_text in occ_rows:
            c_info = canvases_by_id.get(cid)
            if not c_info:
                continue
            m_info = manifest_meta.get(c_info["manifest_id"])
            if not m_info:
                continue

            identity = attribute_records[artifact_id]
            art_no = identity["artifact_no"]
            norm_code = normalize_code(art_no)
            disp_code = _COLON_RE.sub("∶", re.sub(r"\s+", "", art_no))
            unit = (exc_unit or "").strip()
            if not unit and "∶" in disp_code:
                unit = disp_code.split("∶")[0]
            base_unit_m = re.match(r"^([A-Za-z]+\d+(?:扩)?(?:[A-Za-z]+\d+)?)", unit)
            base_unit = base_unit_m.group(1).upper() if base_unit_m else unit

            scope_key = (m_info["namespace"], norm_code, identity["disambiguation"])
            entry = artifacts_by_code.get(scope_key)
            if not entry:
                entry = {
                    "code": disp_code,
                    "norm_code": norm_code,
                    "source_namespace": m_info["namespace"],
                    "disambiguation": identity["disambiguation"],
                    "unit": base_unit,
                    "raw_unit": unit,
                    "vessel_name": "",
                    "attribute_records": [],
                    "occurrences": [],
                    "_seen_keys": set(),
                }
                artifacts_by_code[scope_key] = entry
            entries_by_artifact[artifact_id] = entry
            source_key = (m_info["namespace"], normalize_code(raw_no))
            if all(candidate is not entry for candidate in entries_by_source_code[source_key]):
                entries_by_source_code[source_key].append(entry)
            if not any(record["id"] == artifact_id for record in entry["attribute_records"]):
                entry["attribute_records"].append({
                    **attribute_records[artifact_id], "short_title": m_info["short_title"],
                })

            v_name = _extract_vessel_name(snippet or "")
            if v_name and (
                not entry["vessel_name"] or len(v_name) > len(entry["vessel_name"])
            ):
                entry["vessel_name"] = v_name

            evidence_type = source_type(block_type, occurrence_role, caption_link=block_id in caption_block_ids, text=block_text)
            dedup_key = (cid, snippet, evidence_type, t_xywh)
            if dedup_key not in entry["_seen_keys"]:
                entry["_seen_keys"].add(dedup_key)
                entry["occurrences"].append(
                    {
                        "manifest_id": c_info["manifest_id"],
                        "work_title": m_info["title"],
                        "short_title": m_info["short_title"],
                        "canvas_id": cid,
                        "scan_index": c_info["scan_index"],
                        "printed_page": c_info["printed_page"],
                        "role": "text",
                        "artifact_id": artifact_id,
                        "source_type": evidence_type,
                        "source_label": SOURCE_LABELS[evidence_type],
                        "media_type": None,
                        "snippet": (snippet or "").strip(),
                        "xywh": t_xywh,
                        "thumb_url": None,
                    }
                )

        for entry in artifacts_by_code.values():
            source_keys = {
                (entry["source_namespace"], normalize_code(record["original_artifact_no"]))
                for record in entry["attribute_records"]
            }
            fig_occs = []
            for key in source_keys:
                candidates = entries_by_source_code[key]
                for occurrence in specimen_fig_map.get(key, []):
                    supported = [candidate for candidate in candidates if any(
                        o["canvas_id"] == occurrence["canvas_id"] for o in candidate["occurrences"]
                    )]
                    if any(candidate is entry for candidate in supported) or len(candidates) == 1:
                        fig_occs.append(occurrence)
            for f_occ in fig_occs:
                v_name = _extract_vessel_name(f_occ.get("snippet") or "")
                if v_name and not entry["vessel_name"]:
                    entry["vessel_name"] = v_name
                matched_existing = False
                for occ in entry["occurrences"]:
                    if (occ["canvas_id"] == f_occ["canvas_id"] and occ["source_type"] == "caption"
                            and (f_occ["role"] != "plate" or
                                 occ["snippet"].strip() == f_occ["snippet"].strip())):
                        occ["thumb_url"] = f_occ["thumb_url"]
                        occ["figure_number"] = f_occ["figure_number"]
                        occ["image_xywh"] = f_occ["xywh"]
                        occ["role"] = f_occ["role"]
                        occ["media_type"] = f_occ["media_type"]
                        matched_existing = True
                        break
                if not matched_existing:
                    entry["occurrences"].append(
                        {
                            "manifest_id": f_occ["manifest_id"],
                            "work_title": f_occ["work_title"],
                            "short_title": f_occ["short_title"],
                            "canvas_id": f_occ["canvas_id"],
                            "scan_index": f_occ["scan_index"],
                            "printed_page": f_occ["printed_page"],
                            "role": f_occ["role"],
                            "source_type": "caption",
                            "source_label": SOURCE_LABELS["caption"],
                            "media_type": f_occ["media_type"],
                            "figure_number": f_occ["figure_number"],
                            "snippet": f_occ["snippet"],
                            "xywh": f_occ["xywh"],
                            "image_xywh": f_occ["xywh"],
                            "thumb_url": f_occ["thumb_url"],
                        }
                    )

        from src.region_models import ArtifactImageRegion
        from src.artifact_regions import region_current
        for region in session.scalars(select(ArtifactImageRegion).where(ArtifactImageRegion.status == "approved")):
            entry = entries_by_artifact.get(region.artifact_id)
            canvas = session.get(Canvas, region.canvas_id)
            if entry is None or canvas is None or not region_roots or not region_current(region, canvas, region_roots):
                continue
            meta = manifest_meta[canvas.manifest_id]
            xywh = ",".join(map(str, region.xywh))
            caption = region.caption.evidence if region.caption else None
            entry["occurrences"].append({
                "artifact_id": region.artifact_id, "manifest_id": canvas.manifest_id,
                "work_title": meta["title"], "short_title": meta["short_title"],
                "canvas_id": canvas.id, "scan_index": canvas.scan_index, "printed_page": canvas.printed_page_label,
                "role": "drawing" if region.media_type == "line_drawing" else "plate",
                "source_type": "image", "source_label": SOURCE_LABELS["image"],
                "media_type": region.media_type, "figure_number": region.view_label or "已校订切片",
                "snippet": caption["text"] if caption else region.view_label, "xywh": xywh, "image_xywh": xywh,
                "thumb_url": "/api/artifact_region_image?id=" + region.id,
                "is_precise_crop": True, "region_id": region.id, "caption_link": caption,
            })

        cross_artifacts = []
        for norm_code, entry in artifacts_by_code.items():
            del entry["_seen_keys"]
            for occurrence in entry["occurrences"]:
                occurrence["page_revision"] = canvases_by_id[occurrence["canvas_id"]]["revision"]
            entry["occurrences"].sort(
                key=lambda o: (o["work_title"], o["scan_index"])
            )
            vols = list(
                dict.fromkeys(o["short_title"] for o in entry["occurrences"])
            )
            mids = list(
                dict.fromkeys(o["manifest_id"] for o in entry["occurrences"])
            )
            entry["volumes"] = vols
            entry["manifest_ids"] = mids
            entry["volume_count"] = len(vols)
            entry["has_thumb"] = any(o.get("thumb_url") for o in entry["occurrences"])
            snippets_joined = " ".join(o["snippet"] for o in entry["occurrences"])
            attributes_joined = json.dumps(entry["attribute_records"], ensure_ascii=False)
            entry["_norm"] = _norm_text(
                f"{entry['code']} {entry['disambiguation']} {entry['unit']} {entry['vessel_name']} {' '.join(vols)} {snippets_joined} {attributes_joined}"
            )
            cross_artifacts.append(entry)

            if entry["unit"]:
                unit_counter[entry["unit"]] += 1
                if entry["volume_count"] > 1:
                    unit_cross_counter[entry["unit"]] += 1

        cross_artifacts.sort(
            key=lambda a: (
                -int(a["volume_count"] > 1 and a["has_thumb"]),
                -a["volume_count"],
                -len(a["occurrences"]),
                a["code"],
            )
        )

        top_units = [
            {
                "unit": u,
                "count": cnt,
                "cross_count": unit_cross_counter[u],
            }
            for u, cnt in unit_counter.most_common(60)
            if len(u) >= 2
        ]

        for doc in documents:
            mid = doc["id"]
            doc["figures_count"] = sum(
                1 for f in figures if f["manifest_id"] == mid
            )
            doc["toc_count"] = sum(
                1 for t in toc_all if t["manifest_id"] == mid and t["level"] <= 3
            )
            doc["artifacts_count"] = sum(
                1 for a in cross_artifacts if mid in a["manifest_ids"]
            )

        return {
            "documents": documents,
            "manifest_meta": manifest_meta,
            "canvases_by_id": canvases_by_id,
            "toc": toc_all,
            "toc_structure_runs": toc_runs,
            "figures": figures,
            "sub_figures_flat": sub_figures_flat,
            "figures_by_canvas": figures_by_canvas,
            "cross_artifacts": cross_artifacts,
            "top_units": top_units,
            "gallery_nav": {
                "volumes": gallery_volumes_tree,
                "glazes": glaze_facets,
                "shapes": shape_facets,
                "units": top_units[:40],
            },
        }


def make_server(library: Path, host: str = "127.0.0.1", port: int = 8000, source_library: Path | None = None):
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Review service currently supports loopback only")
    library = library.resolve()
    engine = init_db("sqlite:///" + (library / "library.db").as_posix())
    with engine.connect() as connection:
        integrity = connection.exec_driver_sql('PRAGMA quick_check(1)').scalar()
    if integrity != 'ok':
        engine.dispose()
        raise ValueError('Library database integrity check failed')
    base_url = f"http://127.0.0.1:{port}/iiif"
    cache_lock = threading.Lock()
    index_cache: dict[str, dict] = {}
    index_cache_token = None

    def get_index(toc_source: str = "auto") -> dict:
        nonlocal index_cache_token
        from src.toc_models import TocStructureRun
        with get_session(engine) as session:
            token = tuple(session.execute(select(
                TocStructureRun.id, TocStructureRun.status
            ).order_by(TocStructureRun.id)).all())
            from src.graphics.models import GraphicRun
            token += tuple((run.id,run.published,run.metrics.get('pages'),run.metrics.get('regions'))
                for run in session.scalars(select(GraphicRun).order_by(GraphicRun.id)))
        with cache_lock:
            if token != index_cache_token:
                index_cache.clear()
                index_cache_token = token
            if toc_source not in index_cache:
                region_roots = [library] + ([source_library] if source_library else [])
                index_cache[toc_source] = _build_index_cache(engine, toc_source=toc_source, region_roots=region_roots)
            return index_cache[toc_source]

    def invalidate_index():
        with cache_lock:
            index_cache.clear()

    def export_artifact_work(artifact_id):
        from src.artifact_attributes import export_attributes
        with get_session(engine) as session:
            artifact = session.get(Artifact, artifact_id)
            exports = [(m.id, m.work.slug) for m in session.scalars(
                select(Manifest).where(Manifest.work_id == artifact.work_id)
            )]
        errors = []
        for manifest_id, slug in exports:
            try:
                with get_session(engine) as session:
                    export_attributes(session, manifest_id, library / slug)
            except (OSError, ValueError):
                errors.append(manifest_id)
        return errors

    from src.agent_service import AgentRuns
    agent_runs = AgentRuns(library / "agent_runs")
    from src.ocr_review_service import OCRReviewJobs
    from src.document_review_service import DocumentReviewService

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, data, status=200, mime="application/json; charset=utf-8"):
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if self.path.startswith(("/api/review_provider", "/api/document_review")):
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            try:
                self.handle_get()
            except (ValueError, KeyError) as error:
                self.send({"error": str(error)}, 400)
            except LookupError:
                self.send({"error": "Not found"}, 404)
            except Exception as error:
                self.send({"error": f"Internal error: {type(error).__name__}"}, 500)

        def handle_get(self):
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path == "/api/toc" and "scan" in query:
                from src.toc_navigation import chapter_for_page
                with get_session(engine) as session:
                    return self.send(chapter_for_page(session, query.get("manifest", [""])[0], int(query["scan"][0])))
            if path == "/api/report_scan":
                job_id = query.get("id", [""])[0]
                return self.send(scan_jobs.get(job_id) if job_id else {"active": scan_jobs.active()})
            if path == "/api/catalog_graph":
                from src.catalog_graph import build_catalog_graph
                with get_session(engine) as session:
                    return self.send(build_catalog_graph(session,
                        limit=int(query.get("limit", ["900"])[0]),
                        offset=int(query.get("offset", ["0"])[0]),
                        report=query.get("report", [""])[0], q=query.get("q", [""])[0]))
            if path == "/api/catalog":
                from src.catalog import get_detail, list_records
                with get_session(engine) as session:
                    id=query.get("id",[""])[0]
                    if id:
                        return self.send(get_detail(session,id))
                    return self.send(list_records(session,kind=query.get("kind",[""])[0],
                        q=query.get("q",[""])[0],status=query.get("status",[""])[0],
                        limit=int(query.get("limit",["30"])[0]),offset=int(query.get("offset",["0"])[0])))
            if path in {"/", "/catalog"}:
                web = Path(__file__).parent / "web"
                shell = (web / "library.html").read_bytes()
                catalog = (web / "catalog.html").read_bytes()
                return self.send(shell.replace(b"<!-- CATALOG_WORKBENCH -->", catalog, 1),
                                 mime="text/html; charset=utf-8")
            if path in {
                '/static/theme.css',
                '/static/review.css', '/static/review.js',
                '/static/comparison.css', '/static/comparison.js',
                '/static/catalog.js', '/static/catalog-desktop.css',
                '/static/report-scan.js', '/static/report-scan.css',
                '/static/artifact-crop.css', '/static/artifact-crop.js',
            }:
                asset = Path(__file__).parent / 'web' / path.rsplit('/', 1)[1]
                mime = 'text/css; charset=utf-8' if asset.suffix == '.css' else 'text/javascript; charset=utf-8'
                return self.send(asset.read_bytes(), mime=mime)
            if path in {
                '/favicon.ico', '/static/favicon.svg', '/static/logo-mark.svg',
                '/static/logo-horizontal-compact-dark.svg',
                '/static/logo-horizontal-light.svg',
                '/static/logo-vertical-dark.svg', '/static/logo-wordmark-dark.svg',
                '/static/archaeohub-light.svg', '/static/archaeohub-dark.svg',
            }:
                asset_name = 'favicon.ico' if path == '/favicon.ico' else path.rsplit('/', 1)[1]
                asset = Path(__file__).parent.parent / 'assets' / asset_name
                if asset.exists():
                    mime = 'image/x-icon' if asset.suffix == '.ico' else 'image/svg+xml; charset=utf-8'
                    return self.send(asset.read_bytes(), mime=mime)
            if path == "/health":
                return self.send({"status": "ok", "database": engine.dialect.name, 'startup_integrity': 'ok'})
            if path == "/api/agent_run":
                return self.send(agent_runs.get(query.get("id", [""])[0]))
            if path == "/api/ocr_review":
                identifier = query.get('id', [''])[0]
                if not identifier and 'target_id' in query:
                    return self.send(ocr_review_jobs.list_jobs(query.get('target_type', [None])[0], query['target_id'][0]))
                return self.send(ocr_review_jobs.get(identifier) if identifier else ocr_review_jobs.configuration())
            if path == "/api/review_provider":
                return self.send(document_review.configuration())
            if path == "/api/settings":
                from src.settings import public_settings
                return self.send(public_settings())
            if path == "/api/document_review":
                if "manifest_id" in query:
                    return self.send(document_review.recent(query["manifest_id"][0]))
                return self.send(document_review.get(query.get("id", [""])[0]))
            if path == '/api/artifact_grounding':
                from src.artifact_grounding import grounding_configuration
                from src.settings import load_settings
                return self.send(grounding_configuration(load_settings()))
            if path == '/api/review_workbench':
                from src.review_workbench import review_detail, review_queue
                with get_session(engine) as session:
                    if query.get('id', [''])[0]:
                        return self.send(review_detail(session, query['id'][0]))
                    return self.send(review_queue(
                        session, manifest=query.get('manifest', ['all'])[0],
                        status=query.get('status', ['pending'])[0], origin=query.get('origin', ['all'])[0],
                        scope=query.get('scope', ['ocr'])[0], q=query.get('q', [''])[0],
                        offset=int(query.get('offset', ['0'])[0]), limit=int(query.get('limit', ['40'])[0]),
                    ))
            if path == "/api/table_jobs":
                from src.table_jobs import list_table_jobs
                return self.send(list_table_jobs(library,query.get('manifest',[None])[0]))
            if path == "/api/table_inventory":
                job_id=query.get('job',[''])[0]
                if not re.fullmatch(r'[a-f0-9]{20}',job_id):raise ValueError('Invalid table job identifier')
                inventory=library/'table-jobs'/f'{job_id}-inventory.json'
                if not inventory.is_file():raise LookupError('Table inventory not found')
                return self.send(inventory.read_bytes())
            if path == "/api/table_semantic_result":
                from src.graphics.service import object_detail
                with get_session(engine) as session:detail=object_detail(session,query.get('id',[''])[0])
                result=library/'table-semantic-results'/detail['id']/f"{detail['revision']}.json"
                if not result.is_file():return self.send({'status':'pending','revision':detail['revision']})
                return self.send(result.read_bytes())
            if path in {"/api/artifact_regions", "/api/artifact_region_image"}:
                from src.artifact_regions import list_regions, render_region, image_path
                roots = [library] + ([source_library] if source_library else [])
                with get_session(engine) as session:
                    if path == "/api/artifact_region_image":
                        return self.send(render_region(session, query.get("id", [""])[0], roots), mime="image/jpeg")
                    canvas_id = query.get("canvas", [""])[0]
                    artifact_id = query.get("artifact", [""])[0]
                    if not canvas_id and not artifact_id:
                        raise ValueError("Select a page or artifact")
                    data = {"regions": list_regions(session, artifact_id=artifact_id, canvas_id=canvas_id), "artifacts": []}
                    if canvas_id:
                        canvas = session.get(Canvas, canvas_id)
                        if canvas is None:
                            raise LookupError()
                        data["canvas"] = {"id": canvas.id, "manifest_id": canvas.manifest_id,
                            "width": canvas.width, "height": canvas.height, "scan_index": canvas.scan_index,
                            "image_url": f"/iiif/image/{canvas.manifest_id}/{canvas.scan_index}/full/max/0/default.jpg"}
                        from src.ingest.page_pipeline import file_hash
                        data["canvas"]["image_hash"] = file_hash(image_path(canvas, roots))
                        on_page = select(ArtifactOccurrence.artifact_id).where(ArtifactOccurrence.canvas_id == canvas_id)
                        existing = [region["artifact_id"] for region in data["regions"]]
                        data["artifacts"] = [{"id": a.id, **identity_state(a)} for a in session.scalars(
                            select(Artifact).where(or_(Artifact.id.in_(on_page), Artifact.id.in_(existing)))
                        )]
                    return self.send(data)
            if path == "/api/toc_structure":
                from src.toc_structure import toc_view
                source = query.get("source", ["auto"])[0]
                if source not in {"auto", "rules", "local_model"}:
                    raise ValueError("Supported TOC sources: auto, rules, local_model")
                manifest_id = query.get("manifest", [""])[0]
                if not manifest_id or manifest_id == "all":
                    raise ValueError("Select one manifest for structure review")
                with get_session(engine) as session:
                    if session.get(Manifest, manifest_id) is None:
                        raise LookupError("Manifest not found")
                    return self.send(toc_view(session, manifest_id, source=source))
            if path == "/api/artifact":
                from src.artifact_attributes import artifact_detail
                with get_session(engine) as session:
                    artifact_id = query.get("id", [""])[0]
                    if query.get("candidate"):
                        from src.db.models import ArtifactAttributeCandidate
                        candidate = session.get(ArtifactAttributeCandidate, query["candidate"][0])
                        if candidate is None:
                            raise LookupError()
                        artifact_id = candidate.artifact_id
                    return self.send(artifact_detail(session, artifact_id))

            if path == "/api/artifact_identity":
                from src.artifact_identity import identity_detail
                with get_session(engine) as session:
                    return self.send(identity_detail(session, query.get("id", [""])[0]))
            if path == "/api/table_alignment":
                from src.table_alignment import align_table
                with get_session(engine) as session:
                    return self.send(align_table(session, query.get("id", [""])[0],
                                                limit=int(query.get("limit", ["200"])[0]),
                                                offset=int(query.get("offset", ["0"])[0])))
            if path == "/api/artifact_issues":
                from src.artifact_identity import find_identity_issues
                return self.send(find_identity_issues(
                    get_index(), _norm_text(query.get("q", [""])[0]),
                    query.get("manifest", ["all"])[0],
                    page=int(query.get("page", ["1"])[0]), limit=int(query.get("limit", ["50"])[0]),
                ))

            if path in {"/api/graphics","/api/graphic_asset","/api/graphic_export"}:
                from src.graphics.service import object_detail,asset_path,render_html,render_xlsx,render_csv
                with get_session(engine) as session:
                    if path=='/api/graphics' and query.get('manifest'):
                        from src.graphics.models import GraphicObject
                        mid=query['manifest'][0]
                        return self.send([{'id':o.id,'run_id':o.run_id,'label':o.label,'title':o.title,'category':o.category,'status':o.status}
                            for o in session.scalars(select(GraphicObject).where(GraphicObject.manifest_id==mid,GraphicObject.status!='superseded'))])
                    if path=="/api/graphic_asset":
                        asset=asset_path(session,fragment=query.get('fragment',[None])[0],cell=query.get('cell',[None])[0],object=query.get('object',[None])[0])
                        return self.send(asset.read_bytes(),mime='image/png' if asset.suffix.lower()=='.png' else 'image/jpeg')
                    detail=object_detail(session,query.get('id',[''])[0])
                    if path=="/api/graphics":return self.send(detail)
                    format=query.get('format',['json'])[0]
                    if format=='json':return self.send(detail)
                    if format=='records':return self.send(detail.get('table',{}))
                    if format=='csv':return self.send(render_csv(detail),mime='text/csv; charset=utf-8')
                    if format=='html':return self.send(render_html(detail),mime='text/html; charset=utf-8')
                    if format=='xlsx':return self.send(render_xlsx(detail),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                    raise ValueError('Supported graphic exports: json, records, csv, html, xlsx')

            toc_source = query.get("source", ["auto"])[0] if path == "/api/toc" else "auto"
            if toc_source not in {"auto", "rules", "local_model"}:
                raise ValueError("Supported TOC sources: auto, rules, local_model")
            if path == "/api/toc" and query.get("refresh", ["0"])[0] in {"1", "true"}:
                invalidate_index()
            idx = get_index(toc_source)

            with get_session(engine) as session:
                builder = IiifBuilder(session, base_url)

                if path == "/api/documents":
                    from src.review_workbench import AI_RISKS
                    from src.table_jobs import list_table_jobs
                    from src.toc_models import TocStructureRun

                    def build_pipeline_progress(doc_entry: dict) -> dict:
                        mid = doc_entry["id"]
                        scanned_pages = int(
                            session.scalar(select(func.count(Canvas.id)).where(Canvas.manifest_id == mid)) or 0
                        )
                        ocr_pages = int(
                            session.scalar(
                                select(func.count(AltoPage.id))
                                .join(Canvas, AltoPage.canvas_id == Canvas.id)
                                .where(Canvas.manifest_id == mid)
                            )
                            or 0
                        )
                        expected_pages = max(int(doc_entry.get("pages") or 0), scanned_pages)
                        scan_done = min(scanned_pages, ocr_pages) if ocr_pages > 0 else scanned_pages
                        scan_pct = round(100 * scan_done / expected_pages) if expected_pages > 0 else 0
                        if expected_pages > 0 and ocr_pages >= expected_pages:
                            scan_status = "completed"
                            scan_detail = f"{ocr_pages} / {expected_pages} 页 · 已入库"
                        elif scanned_pages > 0:
                            scan_status = "in_progress"
                            scan_detail = f"已扫描 {scanned_pages} / {expected_pages} 页"
                        else:
                            scan_status = "pending"
                            scan_detail = "尚未开始本地扫描"

                        # Stage 2: AI Review (document review runs + TOC model runs + table semantic review + AI tasks)
                        recent_doc = document_review.recent(mid) if document_review is not None else None
                        doc_runs = [recent_doc] if isinstance(recent_doc, dict) else (recent_doc if isinstance(recent_doc, list) else [])
                        toc_runs = list(
                            session.scalars(
                                select(TocStructureRun)
                                .where(TocStructureRun.manifest_id == mid)
                                .order_by(TocStructureRun.created_at.desc())
                            )
                        )
                        ai_task_count = int(
                            session.scalar(
                                select(func.count(ReviewTask.id)).where(
                                    ReviewTask.manifest_id == mid,
                                    ReviewTask.risk_type.in_(AI_RISKS),
                                )
                            )
                            or 0
                        )
                        table_jobs = list_table_jobs(library, mid)
                        sem_done, sem_total = 0, 0
                        for tj in table_jobs:
                            sr = tj.get("semantic_review") or {}
                            sem_done += int(sr.get("completed") or 0)
                            sem_total += int(sr.get("total") or 0)

                        ai_running = any(r.get("status") == "running" for r in doc_runs) or any(
                            r.status == "running" for r in toc_runs
                        )
                        latest_doc_run = doc_runs[0] if doc_runs else None
                        latest_toc_run = toc_runs[0] if toc_runs else None
                        ai_done, ai_total = 0, 0
                        if latest_doc_run:
                            items = latest_doc_run.get("items") or []
                            ai_total += len(items)
                            ai_done += sum(1 for it in items if it.get("suggestion") or it.get("local") or it.get("provider"))
                        if sem_total > 0:
                            ai_total += sem_total
                            ai_done += sem_done
                        if latest_toc_run and latest_toc_run.summary_json:
                            ai_total += int(latest_toc_run.summary_json.get("total") or 0)
                            ai_done += int(latest_toc_run.summary_json.get("processed") or 0)

                        if ai_running:
                            ai_status = "in_progress"
                            ai_pct = max(10, min(95, round(100 * ai_done / ai_total))) if ai_total > 0 else 35
                            ai_detail = f"AI 复审运行中（已完成 {ai_done} 项）" if ai_done else "AI 复审运行中…"
                        elif latest_doc_run and latest_doc_run.get("status") == "completed":
                            ai_status = "completed"
                            ai_pct = 100
                            ai_detail = f"已完成 AI 复核 · 共 {max(ai_done, ai_task_count)} 项建议"
                        elif latest_doc_run or latest_toc_run or sem_done > 0 or ai_task_count > 0:
                            ai_status = "in_progress"
                            ai_pct = max(15, min(95, round(100 * ai_done / ai_total))) if ai_total > 0 else 50
                            ai_detail = f"已完成部分 AI 复核 · {max(ai_done, ai_task_count)} 项建议"
                        else:
                            ai_status = "pending"
                            ai_pct = 0
                            ai_detail = "尚未发起 AI 复审"

                        # Stage 3: Human Review (ReviewTask resolution progress)
                        task_rows = session.execute(
                            select(ReviewTask.status, func.count(ReviewTask.id))
                            .where(ReviewTask.manifest_id == mid)
                            .group_by(ReviewTask.status)
                        ).all()
                        t_counts = {st: int(cnt) for st, cnt in task_rows}
                        resolved = t_counts.get("approved", 0) + t_counts.get("rejected", 0)
                        in_review = t_counts.get("in_review", 0)
                        pending = t_counts.get("pending", 0)
                        total_tasks = resolved + in_review + pending

                        if total_tasks == 0 and scan_status == "completed":
                            human_status = "completed"
                            human_pct = 100
                            human_detail = "无待审事项"
                        elif total_tasks > 0 and resolved >= total_tasks:
                            human_status = "completed"
                            human_pct = 100
                            human_detail = f"已全部审结 · {resolved:,} / {total_tasks:,} 项"
                        elif resolved > 0 or in_review > 0:
                            human_status = "in_progress"
                            human_pct = round(100 * resolved / total_tasks)
                            human_detail = f"已审 {resolved:,} / {total_tasks:,} 项 · 待审 {pending + in_review:,}"
                        else:
                            human_status = "pending"
                            human_pct = 0
                            human_detail = f"待复审 {total_tasks:,} 项"

                        overall_pct = round((scan_pct + ai_pct + human_pct) / 3)
                        if scan_status != "completed":
                            cur_stage, cur_label = "scan", "本地扫描中"
                        elif ai_status == "in_progress":
                            cur_stage, cur_label = "ai_review", "AI 复审中"
                        elif ai_status == "pending" and human_status == "pending":
                            cur_stage, cur_label = "ai_review", "待 AI 复审"
                        elif human_status != "completed":
                            cur_stage = "human_review"
                            cur_label = "人工复审中" if resolved > 0 or in_review > 0 else "待人工复审"
                        else:
                            cur_stage, cur_label = "done", "全链路已完成"

                        return {
                            "overall_percent": overall_pct,
                            "current_stage": cur_stage,
                            "current_stage_label": cur_label,
                            "stages": [
                                {
                                    "key": "scan",
                                    "label": "本地扫描",
                                    "status": scan_status,
                                    "percent": scan_pct,
                                    "done": scan_done,
                                    "total": expected_pages,
                                    "detail": scan_detail,
                                },
                                {
                                    "key": "ai_review",
                                    "label": "AI 复审",
                                    "status": ai_status,
                                    "percent": ai_pct,
                                    "done": ai_done,
                                    "total": ai_total,
                                    "detail": ai_detail,
                                },
                                {
                                    "key": "human_review",
                                    "label": "人工复审",
                                    "status": human_status,
                                    "percent": human_pct,
                                    "done": resolved,
                                    "total": total_tasks,
                                    "detail": human_detail,
                                },
                            ],
                        }

                    return self.send(
                        [
                            {
                                **doc,
                                "manifest": f"{base_url}/manifest/{doc['id']}/manifest.json",
                                "pipeline_progress": build_pipeline_progress(doc),
                            }
                            for doc in idx["documents"]
                        ]
                    )

                if path == "/api/pages":
                    mid = query.get("manifest", [""])[0]
                    return self.send(
                        [
                            {
                                "id": c.id,
                                "scan_index": c.scan_index,
                                "label": c.printed_page_label,
                                "domain": c.page_domain,
                                "revision": c.revision_no,
                            }
                            for c in session.scalars(
                                select(Canvas)
                                .where(Canvas.manifest_id == mid)
                                .order_by(Canvas.scan_index)
                            )
                        ]
                    )

                if path == "/api/page":
                    cid = query.get("id", [""])[0]
                    canvas = session.get(Canvas, cid)
                    if canvas is None:
                        raise LookupError()
                    result = builder.build_page_bundle(cid)
                    from src.graphics.context import page_regions,covered
                    graphic_regions=page_regions(session,cid,False)
                    # A library may be served on a port different from ingestion.
                    service = f"{base_url}/image/{canvas.manifest_id}/{canvas.scan_index}"
                    result["scan_image"] = {"iiif_service_id": service,
                        "full_image_url": f"{service}/full/max/0/default.jpg"}
                    result["lines"] = [
                        {
                            "id": l.id,
                            "text": l.content_text,
                            "raw": l.raw_ocr,
                            "xywh": l.xywh,
                            "status": l.review_status,
                            "graphic_role": covered([l.x,l.y,l.w,l.h],graphic_regions),
                        }
                        for l in session.scalars(
                            select(AltoLine).join(AltoBlock, AltoBlock.id == AltoLine.block_id)
                            .where(AltoLine.canvas_id == cid)
                            .order_by(AltoBlock.reading_order, AltoLine.line_index)
                        )
                    ]
                    canvas_figs = idx["figures_by_canvas"].get(cid, [])
                    result["figures"] = [
                        {
                            k: v
                            for k, v in f.items()
                            if not k.startswith("_")
                        }
                        for f in canvas_figs
                    ]
                    return self.send(result)

                if path == "/api/toc":
                    mid = query.get("manifest", ["all"])[0]
                    max_level = int(query.get("max_level", ["3"])[0])
                    q_str = query.get("q", [""])[0].strip()
                    tokens = _norm_tokens(q_str)

                    items = []
                    for item in idx["toc"]:
                        if mid and mid != "all" and item["manifest_id"] != mid:
                            continue
                        if not tokens and max_level > 0 and item["level"] > max_level:
                            continue
                        if tokens and not _matches(item["_norm"], tokens):
                            continue
                        items.append(
                            {k: v for k, v in item.items() if not k.startswith("_")}
                        )
                    return self.send(items)

                if path == "/api/gallery_nav":
                    return self.send(idx["gallery_nav"])

                if path == "/api/figures":
                    mid = query.get("manifest", ["all"])[0]
                    q_fig = query.get("q", [""])[0].strip()
                    fig_type = query.get("type", ["all"])[0]
                    group_filter = query.get("group", [""])[0].strip()
                    fig_id = query.get("id", [""])[0].strip()
                    page = max(1, int(query.get("page", ["1"])[0]))
                    limit = max(1, min(120, int(query.get("limit", ["48"])[0])))
                    offset = (page - 1) * limit
                    tokens = _norm_tokens(q_fig)

                    source_list = (
                        idx["sub_figures_flat"]
                        if fig_type == "sub_plate"
                        else idx["figures"]
                    )
                    filtered = []
                    vol_counts = Counter()

                    for f in source_list:
                        if fig_id and f["id"] != fig_id and f.get("parent_figure_id") != fig_id:
                            continue
                        if group_filter and f.get("group_name") != group_filter:
                            continue
                        if fig_type == "line_drawing" and f["category"] != "line_drawing":
                            continue
                        if fig_type == "plate" and f["category"] != "plate":
                            continue
                        if tokens and not _matches(f["_norm"], tokens):
                            continue
                        vol_counts[f["manifest_id"]] += 1
                        if mid and mid != "all" and f["manifest_id"] != mid:
                            continue
                        filtered.append(f)

                    total = len(filtered)
                    page_items = [
                        {
                            k: (
                                [
                                    {sk: sv for sk, sv in sf.items() if not sk.startswith("_")}
                                    for sf in v
                                ]
                                if k == "sub_figures"
                                else v
                            )
                            for k, v in f.items()
                            if not k.startswith("_")
                        }
                        for f in filtered[offset : offset + limit]
                    ]
                    return self.send(
                        {
                            "total": total,
                            "page": page,
                            "limit": limit,
                            "volume_counts": dict(vol_counts),
                            "items": page_items,
                        }
                    )

                if path == "/api/cross_index":
                    mid = query.get("manifest", ["all"])[0]
                    unit_filter = query.get("unit", [""])[0].strip().upper()
                    q_str = query.get("q", [""])[0].strip()
                    cross_only = query.get("cross_only", ["0"])[0] in {"1", "true"}
                    page = max(1, int(query.get("page", ["1"])[0]))
                    limit = max(1, min(100, int(query.get("limit", ["40"])[0])))
                    offset = (page - 1) * limit
                    tokens = _norm_tokens(q_str)

                    matched_artifacts = []
                    exact_code = query.get("exact_code", ["0"])[0] in {"1", "true"}
                    requested_code = normalize_code(q_str) if exact_code else None
                    namespace = query.get("namespace", [""])[0]
                    artifact_id = query.get("artifact", [""])[0]
                    vol_art_counts = Counter()
                    for art in idx["cross_artifacts"]:
                        if namespace and art["source_namespace"] != namespace:
                            continue
                        if artifact_id and not any(record["id"] == artifact_id for record in art["attribute_records"]):
                            continue
                        if exact_code and art["norm_code"] != requested_code:
                            continue
                        if cross_only and art["volume_count"] < 2:
                            continue
                        if unit_filter and art["unit"] != unit_filter:
                            continue
                        if not exact_code and tokens and not _matches(art["_norm"], tokens):
                            continue
                        for m_id in art["manifest_ids"]:
                            vol_art_counts[m_id] += 1
                        if mid and mid != "all" and mid not in art["manifest_ids"]:
                            continue
                        matched_artifacts.append(art)

                    total_artifacts = len(matched_artifacts)
                    art_slice = [
                        {k: v for k, v in a.items() if not k.startswith("_")}
                        for a in matched_artifacts[offset : offset + limit]
                    ]

                    search_tokens = tokens or (
                        [_norm_text(unit_filter)] if unit_filter else []
                    )
                    matched_toc = []
                    matched_figs = []
                    if search_tokens:
                        for t_item in idx["toc"]:
                            if mid and mid != "all" and t_item["manifest_id"] != mid:
                                continue
                            if _matches(t_item["_norm"], search_tokens):
                                matched_toc.append(
                                    {
                                        k: v
                                        for k, v in t_item.items()
                                        if not k.startswith("_")
                                    }
                                )
                                if len(matched_toc) >= 60:
                                    break
                        for f_item in idx["figures"]:
                            if mid and mid != "all" and f_item["manifest_id"] != mid:
                                continue
                            if _matches(f_item["_norm"], search_tokens):
                                matched_figs.append(
                                    {
                                        k: v
                                        for k, v in f_item.items()
                                        if not k.startswith("_") and k != "sub_figures"
                                    }
                                )
                                if len(matched_figs) >= 40:
                                    break

                    return self.send(
                        {
                            "total_artifacts": total_artifacts,
                            "cross_linked_total": sum(
                                1 for a in idx["cross_artifacts"] if a["volume_count"] > 1
                            ),
                            "page": page,
                            "limit": limit,
                            "volume_counts": dict(vol_art_counts),
                            "top_units": idx["top_units"],
                            "artifacts": art_slice,
                            "toc_hits": matched_toc,
                            "figure_hits": matched_figs,
                        }
                    )

                if path == "/api/search":
                    term = query.get("q", [""])[0].strip()
                    if not term or len(term) > 200:
                        raise ValueError("Enter a query of 1-200 characters")
                    mid = query.get("manifest", [""])[0]
                    tokens = _norm_tokens(term)

                    norm_col = func.lower(
                        func.replace(
                            func.replace(
                                func.replace(AltoLine.content_text, "∶", ":"),
                                "︰",
                                ":",
                            ),
                            "：",
                            ":",
                        )
                    )
                    stmt = (
                        select(AltoLine, Canvas, Manifest, Work, AltoBlock.block_type, AltoBlock.content_text)
                        .join(Canvas, AltoLine.canvas_id == Canvas.id)
                        .join(Manifest, Canvas.manifest_id == Manifest.id)
                        .join(Work, Manifest.work_id == Work.id)
                        .outerjoin(AltoBlock, AltoLine.block_id == AltoBlock.id)
                        .where(Canvas.page_domain != "source_note")
                    )
                    for tok in tokens:
                        stmt = stmt.where(norm_col.contains(tok))
                    if mid and mid != "all":
                        stmt = stmt.where(Manifest.id == mid)
                    stmt = stmt.order_by(
                        Work.title, Canvas.scan_index, AltoLine.line_index
                    )

                    all_rows = session.execute(stmt).all()
                    caption_blocks = set(session.scalars(select(PlateFigure.caption_block_id).where(
                        PlateFigure.caption_block_id.is_not(None)
                    )))
                    vol_counts = Counter()
                    hits = []
                    for line, canvas, manifest, work, block_type, block_text in all_rows:
                        evidence_type = source_type(block_type, caption_link=line.block_id in caption_blocks, text=block_text)
                        vol_counts[manifest.id] += 1
                        if len(hits) < 400:
                            c_uri = f"{base_url}/manifest/{manifest.id}/canvas/{canvas.id}"
                            hits.append(
                                {
                                    "id": f"{c_uri}/search-hit/{line.id}",
                                    "type": "Annotation",
                                    "motivation": "supplementing",
                                    "manifest_id": manifest.id,
                                    "work_title": work.title,
                                    "short_title": _short_vol_title(work.title),
                                    "canvas_id": canvas.id,
                                    "scan_index": canvas.scan_index,
                                    "printed_page": canvas.printed_page_label,
                                    "page_domain": canvas.page_domain,
                                    "source_type": evidence_type,
                                    "source_label": SOURCE_LABELS[evidence_type],
                                    "target": f"{c_uri}#xywh={line.xywh}",
                                    "xywh": line.xywh,
                                    "body": {
                                        "type": "TextualBody",
                                        "value": line.content_text,
                                        "format": "text/plain",
                                    },
                                    "confidence": line.line_confidence,
                                }
                            )

                    toc_hits = [
                        {k: v for k, v in t.items() if not k.startswith("_")}
                        for t in idx["toc"]
                        if (not mid or mid == "all" or t["manifest_id"] == mid)
                        and _matches(t["_norm"], tokens)
                    ][:40]
                    from src.graphics.grouping import LABEL, table_label_key
                    figure_query = LABEL.fullmatch(term)
                    figure_key = table_label_key(term) if figure_query and "表" not in figure_query[2] else None
                    fig_hits = [
                        {
                            k: v
                            for k, v in f.items()
                            if not k.startswith("_") and k != "sub_figures"
                        }
                        for f in idx["figures"]
                        if (not mid or mid == "all" or f["manifest_id"] == mid)
                        and (_matches(f["_norm"], tokens)
                             or (figure_key and table_label_key(f["figure_number"]) == figure_key))
                    ][:30]
                    art_hits = [
                        {k: v for k, v in a.items() if not k.startswith("_")}
                        for a in idx["cross_artifacts"]
                        if (not mid or mid == "all" or mid in a["manifest_ids"])
                        and _matches(a["_norm"], tokens)
                    ][:30]

                    return self.send(
                        {
                            "@context": "http://iiif.io/api/presentation/3/context.json",
                            "id": f"{base_url}/manifest/{mid or 'all'}/search?q={term}",
                            "type": "AnnotationPage",
                            "query": term,
                            "total": len(all_rows),
                            "volume_counts": dict(vol_counts),
                            "items": hits,
                            "toc_hits": toc_hits,
                            "figure_hits": fig_hits,
                            "artifact_hits": art_hits,
                        }
                    )

                if path == "/api/figure_image":
                    fid = query.get("id", [""])[0]
                    custom_xywh = query.get("xywh", [""])[0].strip()
                    pf = session.get(PlateFigure, fid)
                    if not pf:
                        raise LookupError()
                    canvas = session.get(Canvas, pf.canvas_id)
                    if not canvas or not canvas.image_storage_path:
                        raise LookupError()

                    if not custom_xywh:
                        occ = session.scalar(
                            select(ImageOccurrence).where(
                                ImageOccurrence.plate_figure_id == fid
                            )
                        )
                        if occ and occ.image_asset and occ.image_asset.uri:
                            p_asset = Path(occ.image_asset.uri)
                            if p_asset.exists() and p_asset.is_file():
                                return self.send(
                                    p_asset.read_bytes(), mime="image/jpeg"
                                )

                    img_path = Path(canvas.image_storage_path).resolve()
                    allowed_roots = [library] + ([Path(source_library).resolve()] if source_library else [])
                    if not any(img_path.is_relative_to(root) for root in allowed_roots) or not img_path.is_file():
                        raise LookupError()
                    from PIL import Image

                    with Image.open(img_path) as source:
                        img = source.convert("RGB")
                        cw, ch = canvas.width, canvas.height
                        if img.width != cw or img.height != ch:
                            img = img.resize((cw, ch))

                        if custom_xywh and re.fullmatch(
                            r"\d+,\d+,\d+,\d+", custom_xywh
                        ):
                            x, y, w, h = map(int, custom_xywh.split(","))
                        elif pf.crop_w and pf.crop_h and (
                            (pf.figure_number or "").startswith("照片") and pf.figure_category == "photo"
                            or pf.crop_w > 100 and pf.crop_h > 80
                        ):
                            x, y, w, h = pf.crop_x, pf.crop_y, pf.crop_w, pf.crop_h
                        else:
                            x = int(cw * 0.10)
                            y = int(ch * 0.09)
                            w = int(cw * 0.80)
                            h = int(ch * 0.83)

                        x = max(0, min(x, cw - 1))
                        y = max(0, min(y, ch - 1))
                        w = max(1, min(w, cw - x))
                        h = max(1, min(h, ch - y))
                        img = img.crop((x, y, x + w, y + h))
                        buf = io.BytesIO()
                        img.save(buf, "JPEG", quality=88)
                        return self.send(buf.getvalue(), mime="image/jpeg")

                if path == "/api/reviews":
                    mid = query.get("manifest", [""])[0]
                    return self.send(
                        [
                            {
                                "id": r.id,
                                "canvas_id": r.canvas_id,
                                "risk": r.risk_type,
                                "status": r.status,
                                "description": r.description,
                                "target_type": r.target_type,
                                "target_id": r.target_id,
                            }
                            for r in session.scalars(
                                select(ReviewTask).where(ReviewTask.manifest_id == mid)
                            )
                        ]
                    )

                match = re.fullmatch(r"/iiif/manifest/([^/]+)/manifest.json", path)
                if match:
                    return self.send(builder.build_manifest(match[1]))
                range_match = re.fullmatch(r"/iiif/manifest/([^/]+)/range/([^/]+)", path)
                if range_match:
                    from src.toc_navigation import EXCLUDED_TYPE
                    from src.db.models import IiifRange
                    range_node = session.get(IiifRange, range_match[2])
                    if not range_node or range_node.manifest_id != range_match[1] or range_node.range_type == EXCLUDED_TYPE:
                        raise LookupError()
                    return self.send(builder._build_range_dict(range_match[1], range_node))
                match = re.fullmatch(
                    r"/iiif/manifest/([^/]+)/canvas/([^/]+)(/annotations/ocr.json)?",
                    path,
                )
                if match:
                    canvas = session.get(Canvas, match[2])
                    if not canvas or canvas.manifest_id != match[1]:
                        raise LookupError()
                    return self.send(
                        builder.build_canvas_ocr_annotation_page(canvas.id)
                        if match[3]
                        else builder.build_page_bundle(canvas.id)
                    )
                match = re.fullmatch(
                    r"/iiif/image/([^/]+)/(\d+)/(info.json|[^/]+/[^/]+/0/default.jpg)",
                    path,
                )
                if match:
                    canvas = session.scalar(
                        select(Canvas).where(
                            Canvas.manifest_id == match[1],
                            Canvas.scan_index == int(match[2]),
                        )
                    )
                    if not canvas or not canvas.image_storage_path:
                        raise LookupError()
                    service = f"{base_url}/image/{canvas.manifest_id}/{canvas.scan_index}"
                    if match[3] == "info.json":
                        return self.send(
                            {
                                "@context": "http://iiif.io/api/image/3/context.json",
                                "id": service,
                                "type": "ImageService3",
                                "protocol": "http://iiif.io/api/image",
                                "profile": "level0",
                                "width": canvas.width,
                                "height": canvas.height,
                                "extraFeatures": ["regionByPx"],
                                "sizes": [
                                    {"width": canvas.width, "height": canvas.height}
                                ],
                            }
                        )
                    image_path = Path(canvas.image_storage_path).resolve()
                    allowed_roots=[library]
                    if source_library is not None:allowed_roots.append(Path(source_library).resolve())
                    if not any(image_path.is_relative_to(root) for root in allowed_roots):
                        raise LookupError()
                    from PIL import Image

                    with Image.open(image_path) as source:
                        image = source.convert("RGB").resize(
                            (canvas.width, canvas.height)
                        )
                    region, size, _, _ = match[3].split("/")
                    if size != "max":
                        raise ValueError("Only max size is supported")
                    if region != "full":
                        if not re.fullmatch(r"\d+,\d+,\d+,\d+", region):
                            raise ValueError("Invalid region")
                        x, y, w, h = map(int, region.split(","))
                        if (
                            w < 1
                            or h < 1
                            or x + w > canvas.width
                            or y + h > canvas.height
                        ):
                            raise ValueError("Region outside page")
                        image = image.crop((x, y, x + w, y + h))
                    stream = io.BytesIO()
                    image.save(stream, "JPEG", quality=90)
                    return self.send(stream.getvalue(), mime="image/jpeg")
                match = re.fullmatch(
                    r"/api/export/([^/]+)/(manifest.json|quality.json|alto/\d{5}.xml|tables/\d{5}.json)",
                    path,
                )
                if match:
                    manifest = session.get(Manifest, match[1])
                    if not manifest:
                        raise LookupError()
                    export = library / manifest.work.slug / match[2]
                    if not export.exists():
                        raise LookupError()
                    return self.send(
                        export.read_bytes(),
                        mime="application/xml"
                        if export.suffix == ".xml"
                        else "application/json",
                    )
            raise LookupError()

        def do_POST(self):
            post_path=urlparse(self.path).path
            if post_path == "/api/report_scan":
                from src.report_scan import MAX_BYTES, UploadBusy
                self.close_connection = True
                expected = base_url.removesuffix("/iiif")
                if self.headers.get("Origin") not in {expected, expected.replace("127.0.0.1", "localhost")}:
                    return self.send({"error": "仅可从本机工作台提交 PDF。"}, 403)
                if self.headers.get("Content-Type") != "application/pdf":
                    return self.send({"error": "请选择 PDF 文件。"}, 415)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_BYTES:
                        return self.send({"error": "请选择不超过 128 MB 的 PDF。"}, 413)
                    self.connection.settimeout(25)
                    result = scan_jobs.start(self.rfile, length, self.headers.get("X-Report-Name", ""))
                    return self.send(result, 202)
                except UploadBusy as error:
                    return self.send({"error": str(error)}, 409)
                except ValueError as error:
                    return self.send({"error": str(error)}, 400)
                except OSError:
                    return self.send({"error": "传输中断或本机存储不足，请重试。"}, 400)
            if post_path not in {"/api/catalog", "/api/review", "/api/graphic_review", "/api/table_semantic_review", "/api/artifact_identity", "/api/artifact_regions", "/api/artifact_crop_context", "/api/agent_check", "/api/ocr_review", '/api/artifact_grounding', '/api/artifact_multiview', '/api/review_workbench/create', '/api/review_workbench/resolve',
                                 "/api/review_provider", "/api/review_provider/test", "/api/document_review", "/api/settings"}:
                return self.send({"error": "Not found"}, 404)
            origin = self.headers.get("Origin")
            if origin and origin != base_url.removesuffix("/iiif"):
                return self.send({"error":"Origin rejected"}, 403)
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.send({"error": "JSON required"}, 415)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 100000:
                    raise ValueError("Invalid body length")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("JSON object required")
                if post_path == "/api/catalog":
                    from sqlalchemy.exc import IntegrityError
                    from src import catalog
                    action=body.pop("action",None)
                    if not isinstance(action,str):
                        raise ValueError("请选择总库操作")
                    actions={"record":catalog.edit_record,"identifier":catalog.add_identifier,
                             "relation":catalog.add_relation,"evidence":catalog.add_evidence,
                             "import":catalog.import_legacy}
                    if action not in actions:
                        raise ValueError("不支持的总库操作")
                    try:
                        with get_session(engine) as session:
                            result=actions[action](session,**body)
                            if action == 'import':
                                from src.review_workbench import seed_identifier_reviews
                                seed_identifier_reviews(session)
                    except (TypeError,RecursionError):
                        raise ValueError("总库表单字段不符") from None
                    except IntegrityError:
                        return self.send({"error":"记录已存在或被其他操作更新，请刷新核对"},409)
                    return self.send(result)
                if post_path == "/api/review_provider":
                    return self.send(document_review.save(body))
                if post_path == "/api/settings":
                    from src.settings import save_settings
                    return self.send(save_settings(
                        updates=body.get("values"),
                        clear_keys=body.get("clear_keys"),
                        heading_rules_yaml=body.get("heading_rules_yaml"),
                    ))
                if post_path == "/api/review_provider/test":
                    return self.send(document_review.test(completion=body.get("completion") is True))
                if post_path == "/api/document_review":
                    return self.send(document_review.start(body.get("manifest_id"), body.get("allow_provider")), 202)
                if post_path == '/api/ocr_review':
                    result = ocr_review_jobs.start(
                        body.get('target_type'), body.get('target_id'), body.get('expected_revision'))
                    return self.send(result, status=202 if result['status'] in {'queued', 'running'} else 200)
                if post_path == '/api/artifact_crop_context':
                    from src.artifact_crop_context import crop_context
                    roots = [library] + ([source_library] if source_library else [])
                    with get_session(engine) as session:
                        return self.send(crop_context(session, roots, **body))
                if post_path == '/api/artifact_multiview':
                    from src.artifact_multiview import suggest_multiview
                    from src.settings import load_settings
                    roots = [library] + ([source_library] if source_library else [])
                    return self.send(suggest_multiview(engine, library, roots, load_settings(), **body))
                if post_path == '/api/artifact_grounding':
                    from src.artifact_grounding import ground_artifacts
                    from src.settings import load_settings
                    roots = [library] + ([source_library] if source_library else [])
                    result = ground_artifacts(engine, library, roots, load_settings(), **body)
                    return self.send(result)
                if post_path == '/api/review_workbench/create':
                    from src.review_workbench import create_manual_task
                    with get_session(engine) as session:
                        result = create_manual_task(session, body.get('target_type'), body.get('target_id'))
                    return self.send(result)
                if post_path == '/api/review_workbench/resolve':
                    from src.review_workbench import resolve_workbench
                    with get_session(engine) as session:
                        result = resolve_workbench(session, **body)
                        if 'verdict' not in result:
                            task = session.get(ReviewTask, body['task_id'])
                            manifest = session.get(Manifest, task.manifest_id)
                            export_id, export_slug = manifest.id, manifest.work.slug
                    if 'verdict' in result:
                        return self.send(result)
                    from src.pipeline import _export
                    try:
                        with get_session(engine) as session:
                            _export(session, export_id, library / export_slug, base_url)
                    except Exception as error:
                        result['export_errors'] = [{'manifest_id':export_id, 'error_type':type(error).__name__}]
                    invalidate_index()
                    return self.send(result)
                if post_path=='/api/table_semantic_review':
                    from src.graphics.service import object_detail
                    from src.graphics.refinement import review_table_semantics_all
                    from src.model_router import ModelRouter
                    from src.settings import load_settings
                    with get_session(engine) as session:
                        detail=object_detail(session,body.get('object_id'))
                    if detail['category']!='table':raise ValueError('A table object is required')
                    if body.get('expected_revision')!=detail['revision']:raise ValueError('Graphic revision conflict')
                    router=ModelRouter.from_settings(library/'table-semantic-cache',load_settings())
                    if router.local_endpoint is None:raise ValueError('Configure LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL')
                    try:
                        result=review_table_semantics_all(detail,router.local_endpoint,library/'table-semantic-cache')
                    except TimeoutError:
                        return self.send({'error':'本地 LLM 语义复核超时，可稍后重试。'},504)
                    except RuntimeError:
                        return self.send({'error':'本地 LLM 服务暂时不可用，请检查模型服务。'},503)
                    with get_session(engine) as session:
                        current=object_detail(session,detail['id'])
                    if current['revision']!=detail['revision']:raise ValueError('Graphic changed during semantic review')
                    return self.send(result)
                if post_path == "/api/agent_check":
                    return self.send(agent_runs.start(body.get("query"), base_url.removesuffix("/iiif"),
                                                      body.get("namespace", ""), body.get("artifact_id", "")), status=202)
                if post_path == "/api/artifact_regions":
                    from src.artifact_regions import save_region
                    roots = [library] + ([source_library] if source_library else [])
                    with cache_lock:
                        with get_session(engine) as session:
                            result = save_region(session, roots, **body)
                        index_cache.clear()
                        result["export_errors"] = export_artifact_work(body["artifact_id"])
                    return self.send(result)
                if post_path == "/api/artifact_identity":
                    from src.artifact_identity import edit_identity
                    with cache_lock:
                        with get_session(engine) as session:
                            result = edit_identity(session, **body)
                        index_cache.clear()
                        result["export_errors"] = export_artifact_work(body["artifact_id"])
                    return self.send(result)
                if post_path=="/api/graphic_review":
                    from src.graphics.service import review_graphic,undo_review
                    with get_session(engine) as session:
                        if body.pop('undo',False):result=undo_review(session,**body)
                        else:result=review_graphic(session,**body)
                    invalidate_index()
                    return self.send(result)
                from src.review import resolve_review

                with get_session(engine) as session:
                    task = session.get(ReviewTask, body.get("task_id")) if body.get("task_id") else None
                    if task is not None and task.target_type == 'identifier_conflict':
                        raise ValueError('器号冲突请在复审工作台记录明确结论')
                    result = resolve_review(session, **body)
                    task = session.get(ReviewTask, body["task_id"])
                    manifest = session.get(Manifest, task.manifest_id)
                    export_id, export_slug = manifest.id, manifest.work.slug
                from src.pipeline import _export

                with get_session(engine) as session:
                    _export(session, export_id, library / export_slug, base_url)
                invalidate_index()
                self.send(result)
            except (ValueError, TypeError) as error:
                self.send({"error": str(error)}, 409)
            except LookupError:
                self.send({"error": "Not found"}, 404)
            except OperationalError:
                self.send({"error": "Concurrent edit; reload and retry"}, 409)
            except Exception:
                self.send({"error": "Review failed"}, 500)

    server = LibraryHTTPServer((host, port), Handler)
    try:
        from src.review_workbench import seed_identifier_reviews
        with get_session(engine) as session:
            seed_identifier_reviews(session)
    except Exception:
        server.server_close()
        engine.dispose()
        raise
    ocr_review_jobs = OCRReviewJobs(engine, library, [library] + ([source_library] if source_library else []))
    document_review = DocumentReviewService(engine, library)
    base_url = f"http://127.0.0.1:{server.server_address[1]}/iiif"
    from src.report_scan import ReportScanJobs
    scan_jobs = ReportScanJobs(engine, library, base_url, invalidate_index)
    server.engine = engine
    server.agent_runs = agent_runs
    server.ocr_review_jobs = ocr_review_jobs
    server.document_review = document_review
    return server
