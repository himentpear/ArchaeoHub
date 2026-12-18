"""Shared, page-local source units for specimen identity and attributes.

Physical row order is independent of the OCR engine's display order.
A continuation is derived evidence, not a rewrite of any OCR text.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import re

from src.alto.parser import AltoIngestor
from src.specimen_identity import normalize_specimen_typography, specimen_identity_key


@dataclass(frozen=True)
class Piece:
    line: object
    start: int
    end: int

    @property
    def quote(self):
        return self.line.content_text[self.start:self.end]

    @property
    def block_start(self):
        return self.line.char_start_in_block + self.start

    @property
    def block_end(self):
        return self.line.char_start_in_block + self.end


@dataclass(frozen=True)
class SpecimenEvidence:
    code: str
    pieces: tuple[Piece, ...]
    kind: str
    alternatives: tuple[str, ...] = ()

    @property
    def key(self):
        return specimen_identity_key(self.code)

    @property
    def context(self):
        return "\n".join(p.line.content_text[:240] for p in self.pieces)

    @property
    def xywh(self):
        lines = [p.line for p in self.pieces]
        x, y = min(l.x for l in lines), min(l.y for l in lines)
        right, bottom = max(l.x + l.w for l in lines), max(l.y + l.h for l in lines)
        return f"{x},{y},{right-x},{bottom-y}"


def identity_spans(text):
    return [span for span in AltoIngestor.extract_protected_spans(text)
            if span["type"] == "ARTIFACT_ID"]


_UNIT_AT_END = re.compile(r"(?<![A-Za-z0-9])[A-Z]{1,5}[0-9]{1,9}(?:[①-⑳][A-Z]{1,5})?[①-⑳]?$")
# Must start with a continuation fragment, not with another complete identifier.
_TAIL_AT_START = re.compile(
    r"^(?:[①-⑳][ \t]*[A-Z]{0,5}[ \t]*:[ \t]*[0-9]+(?:-[0-9]+)?|"
    r"[A-Z]{1,5}[ \t]*:[ \t]*[0-9]+(?:-[0-9]+)?)(?![A-Za-z0-9①-⑳-])"
)
_EXPLICIT_AT_END = re.compile(r"(?:标本号?|器物编号)\s*[：:]?\s*$")
_UNPARSED_EXPLICIT = re.compile(
    r"(?:标本号?|器物编号)\s*[:：]?\s*(?P<raw>[A-Za-zＡ-Ｚａ-ｚ][A-Za-zＡ-Ｚａ-ｚ0-9０-９"
    r"①-⑳()（）\[\]〔〕:：∶︰.．_/+－–—-]{2,60})"
)



def overlaps_column(left, right):
    if not left.w or not right.w:
        return False
    overlap = min(left.x+left.w, right.x+right.w) - max(left.x, right.x)
    return overlap >= .58 * min(left.w, right.w) and abs(left.x-right.x) <= max(
        3 * max(left.h, right.h), .24 * max(left.w, right.w)
    )


class PageEvidence:
    """One manifest/canvas at a time, with immutable original line references."""

    def __init__(self, lines, *, preserve_literal=False):
        self.source = tuple(lines)
        if preserve_literal:
            # Existing explicit mentions near margins are still evidence; margin
            # lines cannot establish cross-line identity or typing on their own.
            self.source = tuple(l for l in self.source if l.block.block_type not in {"table", "graphic_text"}
                                and l.char_start_in_block is not None and l.char_end_in_block is not None)
        self.lines = tuple(eligible_lines(self.source)) if preserve_literal else self.source
        self._physical_ids = {line.id for line in self.lines}
        canvas_ids = {line.canvas_id for line in self.source}
        if len(canvas_ids) > 1:
            raise ValueError("A physical evidence window cannot cross a page")
        self._rows = sorted((l for l in self.lines if l.h > 0 and l.w > 0),
                            key=lambda l: (l.y, l.x, l.line_index))
        self._ys = [l.y for l in self._rows]
        self._identities = None

    def following(self, line):
        # A neighboring column may appear between these lines in OCR reading order.
        max_y = line.y + 3.15 * line.h
        for next_line in self._rows[bisect_right(self._ys, line.y):bisect_right(self._ys, max_y)]:
            distance = next_line.y - line.y
            if distance >= .53 * min(line.h, next_line.h) and overlaps_column(line, next_line):
                yield next_line

    def next_line(self, line):
        near = list(self.following(line))
        if not near:
            return None
        if len(near) > 1 and near[1].y - near[0].y < .35 * min(near[0].h, near[1].h):
            return None
        return near[0]

    def identities(self):
        if self._identities is None:
            self._identities = list(self._read_identities())
        return self._identities

    def _read_identities(self):
        for line in self.source:
            txt = line.content_text
            spans = identity_spans(txt)
            for sp in spans:
                yield SpecimenEvidence(sp["text"], (Piece(line, sp["start"], sp["end"]),), "literal")
            if line.id not in self._physical_ids:
                continue
            norm = normalize_specimen_typography(txt.rstrip())
            head = _UNIT_AT_END.search(norm)
            for guess in _UNPARSED_EXPLICIT.finditer(txt):
                lo, hi = guess.span("raw")
                code = guess["raw"]
                if (head and head.span() == (lo, hi)
                        or any(s["start"] == lo and hi <= s["end"] for s in spans)
                        or not any(c.isdecimal() for c in code)):
                    continue
                yield SpecimenEvidence(code, (Piece(line, lo, hi),), "review")
            if not head or any(s["end"] > head.start() for s in spans):
                continue
            options = []
            for near in self.following(line):
                raw = near.content_text
                trimmed = raw.lstrip()
                start = len(raw)-len(trimmed)
                tail = _TAIL_AT_START.match(normalize_specimen_typography(trimmed))
                if not tail:
                    # This is the next line in the same track; never jump over it.
                    break
                pieces = (Piece(line, head.start(), head.end()), Piece(near, start, start+tail.end()))
                code = "".join(piece.quote for piece in pieces)
                sp = identity_spans(code)
                if len(sp) == 1 and sp[0]["text"] == code:
                    options.append((near, code, pieces))
                if options and near.y - options[0][0].y > .35 * near.h:
                    break
            next_row = self.next_line(line)
            if options and next_row is options[0][0] and (
                len(options) < 2 or options[1][0].y-options[0][0].y > .35 * options[0][0].h
            ):
                _, code, pieces = options[0]
                yield SpecimenEvidence(code, pieces, "same_column")
            elif options or _EXPLICIT_AT_END.search(norm[:head.start()]):
                source = tuple(p for _, _, pieces in options for p in pieces) or (
                    Piece(line, head.start(), head.end()),
                )
                yield SpecimenEvidence(head[0], source, "review",
                                       tuple(dict.fromkeys(code for _, code, _ in options)))

    def windows(self, max_lines=3):
        """Physical same-column windows with copied text and original positions."""
        for line in self.lines:
            result = [line]
            while len(result) < max_lines:
                following = self.next_line(result[-1])
                if following is None:
                    break
                result.append(following)
            if len(result) > 1:
                yield EvidenceWindow(tuple(result))


@dataclass(frozen=True)
class EvidenceWindow:
    lines: tuple

    @property
    def text(self):
        return "\n".join(line.content_text for line in self.lines)

    def pieces(self, start, end):
        pieces, cursor = [], 0
        for line in self.lines:
            boundary = cursor + len(line.content_text)
            lo, hi = max(cursor, start), min(boundary, end)
            if lo < hi:
                pieces.append(Piece(line, lo-cursor, hi-cursor))
            cursor = boundary + 1
        return tuple(pieces)


_EXCLUDED_ROLES = frozenset(("table", "graphic_text", "footnote", "footnote_candidate",
                             "running_header", "running_footer", "header", "footer"))


def eligible_lines(lines):
    return [line for line in lines if line.block.block_type not in _EXCLUDED_ROLES
            and line.block.page_zone == "print_space"
            and line.char_start_in_block is not None and line.char_end_in_block is not None]


def persist_evidence(session, canvas, evidence_items, resolve, base_url):
    """Persist each matched ID and its original segments; unresolved ones are review tasks."""
    from src.db.models import ArtifactOccurrence, ProvenanceAnchor, ReviewTask

    occurrences = []
    for evidence in evidence_items:
        line = evidence.pieces[0].line
        boxes = [{"xywh": piece.line.xywh, "line_id": piece.line.id,
                  "block_id": piece.line.block_id, "char_start": piece.block_start,
                  "char_end": piece.block_end, "quote": piece.quote}
                 for piece in evidence.pieces]
        artifact = resolve(evidence) if evidence.kind != "review" else None
        if artifact is None:
            session.add(ReviewTask(
                manifest_id=canvas.manifest_id, canvas_id=canvas.id, target_type="artifact_link",
                target_id=line.id, risk_type="specimen_identity_uncertain", priority_score=.7,
                description="器号可能跨行、同号异物或来源有歧义，请对照原页；尚未自动关联。",
                candidates_snapshot=[{"code": evidence.code, "alternatives": list(evidence.alternatives),
                                      "source": boxes, "context": evidence.context}],
            ))
            continue
        occurrence = ArtifactOccurrence(
            artifact_id=artifact.id, canvas_id=canvas.id, layout_block_id=line.block_id,
            role="captioned" if line.block.block_type == "caption" else "mentioned",
            confidence=.93 if evidence.kind == "same_column" else .99,
            context_snippet=evidence.context, target_xywh=evidence.xywh,
        )
        session.add(occurrence)
        occurrences.append((occurrence, evidence, boxes))
    session.flush()
    for occurrence, evidence, boxes in occurrences:
        session.add(ProvenanceAnchor(
            source_entity_type="artifact_occurrence", source_entity_id=str(occurrence.id),
            manifest_id=canvas.manifest_id, canvas_id=canvas.id, printed_page=canvas.printed_page_label,
            verbatim_quote="\n".join(piece.quote for piece in evidence.pieces), highlight_boxes=boxes,
            iiif_target_uri=f"{base_url}/manifest/{canvas.manifest_id}/canvas/{canvas.id}#xywh={evidence.xywh}",
        ))
    return [(occurrence, evidence) for occurrence, evidence, _ in occurrences]
