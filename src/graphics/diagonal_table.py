"""Conservative physical-column reconciliation for diagonal continuation headers."""
from collections import defaultdict
import re

import cv2
import numpy as np

from src.graphics.vision import classify_ink, recover_grid_cells


_GROUP = re.compile(r'^第([0-9一二三四五六七八九十]+)[组組]$')


def _number(label):
    match = _GROUP.fullmatch(re.sub(r'\s+', '', label or ''))
    if not match:
        return None
    raw = match[1]
    if raw.isascii() and raw.isdigit():
        return int(raw)
    digits = {character: index for index, character in enumerate('〇一二三四五六七八九')}
    if raw in digits:
        return digits[raw]
    if raw.count('十') == 1:
        left, right = raw.split('十')
        if (not left or left in digits) and (not right or right in digits):
            return (digits[left] if left else 1) * 10 + (digits[right] if right else 0)
    return None


def _diagonal_corner(image, box):
    x0, y0, x1, y1 = map(int, box)
    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    crop = gray[y0:y1, x0:x1]
    height, width = crop.shape
    if min(height, width) < 24:
        return False
    length = max(20, int(min(height, width) * .47))
    edges = cv2.Canny(crop, 60, 120)
    lines = cv2.HoughLinesP(edges, 1, np.pi/360, threshold=max(16, length//2),
                            minLineLength=length, maxLineGap=max(5, length//5))
    for x, y, xx, yy in lines.reshape(-1, 4) if lines is not None else ():
        if x > xx:
            x, y, xx, yy = xx, yy, x, y
        if (xx-x >= width*.22 and yy-y >= height*.22 and (x <= width*.10 or y <= height*.10)
                and xx >= width*.81 and yy >= height*.81):
            return True
    return False


def repair_diagonal_continuation(image, decoded, *, continuation, measured=None):
    """Return (cells, evidence), preserving unsupported rows and original spellings.

    Use a measured diagonal corner and ordinal header sequence, not a guessed
    global shift. Body mapping starts at the evidenced header rule and stops at
    the first inconsistent, merged-across-data, or ambiguous occupancy row.
    """
    if not continuation or not decoded:
        return decoded, None
    rows = defaultdict(dict)
    for cell in decoded:
        if cell['column'] in rows[cell['row']]:
            return decoded, None
        rows[cell['row']][cell['column']] = cell
    head = rows.get(0, {})
    codes = [_number(head[index].get('text')) for index in range(1, len(head)) if index in head]
    if len(codes) < 3 or any(code is None for code in codes) or codes != list(range(codes[0],codes[0]+len(codes))):
        return decoded, None
    if not head.get(0) or set(head) != set(range(len(codes)+1)) or any(
            c.get('row_span',1)!=1 or c.get('column_span',1)!=1 for c in head.values()):
        return decoded, None
    grid = recover_grid_cells(image) if measured is None else measured
    physical = defaultdict(dict)
    for cell in grid:
        if cell.get('method') == 'grid':
            physical[cell['row']][cell['column']] = cell
    corners = physical.get(0,{})
    corner = corners.get(0)
    if not corner or corner['column_span'] < 2 or corner['row_span'] != 1:
        return decoded, None
    start = corner['column_span']
    group_cols = list(range(start,start+len(codes)))
    if sorted(corners) != [0,*group_cols] or any(
            corners[c]['column_span']!=1 or corners[c]['row_span']!=1 for c in group_cols):
        return decoded, None
    if not _diagonal_corner(image, corner['bbox']):
        return decoded, None
    if not rows.get(1):
        return decoded, None
    first = rows[1]
    logical_start = 1 + max(first) - len(codes)
    if logical_start == start:
        return _repair_aligned(image, decoded, rows, physical, start, group_cols)
    if not 1 < logical_start < start or not first.get(logical_start-1):
        return decoded, None
    logical = range(logical_start,logical_start+len(codes))
    edits = {}
    def classify(cell):
        x0,y0,x1,y1 = map(int,cell['bbox'])
        return classify_ink(image[y0:y1,x0:x1])

    visual_cache = {}
    def visual_row(row):
        if row not in visual_cache:
            parts = [physical[row].get(column) for column in group_cols]
            visual_cache[row] = ([classify(part) for part in parts]
                                 if all(part and part['column_span']==1 and part['row_span']==1 for part in parts) else None)
        return visual_cache[row]

    for row in range(1, max(rows)+1):
        logical_row, physical_row = rows[row], physical[row]
        if not all(c in logical_row for c in logical) or not all(c in physical_row for c in group_cols):
            break
        chosen = [logical_row[c] for c in logical]
        grid_cells = [physical_row[c] for c in group_cols]
        if any(c.get('column_span',1)!=1 or c.get('row_span',1)!=1 for c in chosen+grid_cells):
            break
        label = logical_row.get(logical_start-1)
        label_part = physical_row.get(start-1)
        if not label or not label.get('text','').strip() or not label_part or label_part['column_span'] != 1:
            break
        if classify(label_part)[0] == 'blank':
            break
        present = tuple(bool(c.get('text','').strip()) for c in chosen)
        if not any(present) or all(present):
            break
        visual = visual_row(row)
        observed = tuple(kind != 'blank' for kind, _ in visual)
        if present != observed:
            break
        # A neighboring indistinguishable physical line makes an OCR row skip
        # plausible. Do not anchor that row or assume later rows still align.
        visual_key = lambda entries: tuple((kind != 'blank', tuple(sorted(
            symbol.get('text','') for symbol in symbols))) for kind,symbols in entries)
        neighbors = (visual_row(alternative) for alternative in (row-1,row+1) if alternative>0 and alternative in physical)
        if any(alternative and visual_key(alternative)==visual_key(visual) for alternative in neighbors):
            break
        symbols_ok = True
        for c, (_, symbols) in zip(chosen,visual):
            raw = c.get('text','').strip()
            if raw in {'△','○','□','×','＋','◇'} and raw not in {symbol.get('text') for symbol in symbols}:
                symbols_ok = False
                break
        if not symbols_ok:
            break
        edits[(row,logical_start-1)] = (label_part,[])
        for cell, part, (_,symbols) in zip(chosen,grid_cells,visual):
            edits[(row,cell['column'])] = (part,symbols)
    prefix_rows = sorted({row for row,_ in edits})
    if len(prefix_rows)<3:
        return decoded, None
    fixed = []
    for old in decoded:
        pos = old['row'],old['column']
        draft = dict(old)
        if pos == (0,0):
            draft['column_span'] = logical_start
            draft['diagonal_header'] = True
        if old['row']==0 and old['column']>0:
            index = old['column']-1
            draft['column'] = logical_start+index
            edits[pos] = (corners[group_cols[index]],[])
        if pos in edits:
            part, symbols = edits[pos]
            draft.update(bbox=list(part['bbox']), geometry_level='cell',
                         measured_geometry='diagonal_header_contiguous_grid',
                         structure_repair={'original_column':old['column'],
                                           'physical_grid_column':part['column'],
                                           'visual_symbols':symbols})
            if symbols and old.get('text','').strip() in {symbol.get('text') for symbol in symbols}:
                draft['symbols'] = old.get('symbols') or symbols
        fixed.append(draft)
    return fixed, {'method':'diagonal_header_contiguous_grid','repaired_prefix_rows':prefix_rows,
                   'header_shift':logical_start-1,'physical_group_start':start,
                   'repaired_cells':len(edits),'unmapped_rows':sorted(row for row in rows if row and row not in prefix_rows)}



def _mark(image):
    """Distinguish a standalone mark from the same glyph above an underline."""
    kind, symbols = classify_ink(image)
    if kind == 'blank':
        return kind, symbols
    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape
    pad = max(2, min(height, width)//12)
    inner = gray[pad:-pad, pad:-pad]
    if not inner.size:
        return kind, symbols
    ink = cv2.threshold(inner, 160, 255, cv2.THRESH_BINARY_INV)[1]
    _, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
    significant = [(i,x,y,w,h,a) for i,(x,y,w,h,a) in enumerate(stats[1:],1) if a >= 15]
    if len(significant) != 2:
        # A joined or otherwise ambiguous mark is not silently declared plain.
        if len(significant) != 1:
            return kind, []
        return kind, symbols
    glyphs = sorted(significant, key=lambda part: part[2])
    _, x,y,w,h,_ = glyphs[0]
    idx, lx,ly,lw,lh,_ = glyphs[1]
    if not (w >= 8 and h >= 8 and .5 <= w/h <= 1.65
            and 0 <= ly-(y+h) <= h*.35 and lh <= max(3,h*.23)
            and .8 <= lw/w <= 1.45 and abs((x+w/2)-(lx+lw/2)) <= w*.24
            and lx+lw < inner.shape[1]*.85):
        return kind, []
    clean = image.copy()
    window = clean[pad:-pad,pad:-pad]
    window[labels == idx] = 255
    _, marks = classify_ink(clean)
    return kind, [{**mark,'variant':'underlined'} for mark in marks if mark['text']=='△']


def _repair_aligned(image, decoded, rows, physical, start, group_cols):
    """Require an entire bounded hierarchy block with matching row count and occupancy.

    The header collapsed the hierarchy into one diagonal cell; the body already
    uses physical column indices. Neighboring duplicate occupancy is safe only
    inside a block whose measured boundaries and complete ordered rows agree.
    """
    label_col = start-1
    grouping_col = start-2
    def crop(part):
        x,y,X,Y = map(int,part['bbox'])
        return image[y:Y,x:X]
    def single(part):
        return part and part.get('row_span',1)==1 and part.get('column_span',1)==1
    edits = {}
    supported = []
    row = 1
    while row <= max(rows):
        group = rows[row].get(grouping_col)
        source = physical[row].get(grouping_col)
        if not group or not source or not group.get('text','').strip():
            break
        span = group.get('row_span',1)
        if not 3 <= span <= 32 or source['row_span'] != span or source['column_span'] != 1:
            break
        block = []
        occupancy = set()
        for i in range(row,row+span):
            dr = rows[i]
            pr = physical[i]
            label = dr.get(label_col)
            label_part = pr.get(label_col)
            if not single(label) or not single(label_part) or not label.get('text','').strip():
                break
            if i != row and (grouping_col in dr or grouping_col in pr):
                break
            if classify_ink(crop(label_part))[0] == 'blank':
                break
            chosen = [dr.get(c) for c in group_cols]
            parts = [pr.get(c) for c in group_cols]
            if not all(single(c) for c in chosen+parts):
                break
            visual = [_mark(crop(part)) for part in parts]
            observed = tuple(kind != 'blank' for kind, _ in visual)
            if observed != tuple(bool(c.get('text','').strip()) for c in chosen):
                break
            occupancy.add(observed)
            block.append((i,label,label_part,chosen,parts,visual))
        if len(block) != span or len(occupancy) < 2:
            break
        for i,label,label_part,chosen,parts,visual in block:
            supported.append(i)
            edits[(i,label_col)] = (label_part,{})
            for cell,part,(kind,marks) in zip(chosen,parts,visual):
                raw = cell.get('text','').strip()
                if kind == 'blank':
                    fields = {}
                elif raw in {'△','○'} and len(marks)==1 and marks[0]['text']==raw:
                    fields = {'symbols':marks}
                else:
                    # Layout proves the row/column, not the content of an
                    # unverified mark or longer text. Keep this cell in draft.
                    continue
                edits[(i,cell['column'])] = (part,fields)
        row += span
    if not supported:
        return decoded, None
    fixed = []
    for old in decoded:
        r,c = old['row'],old['column']
        cell = dict(old)
        if r == 0:
            if c == 0:
                cell.update(column_span=start,diagonal_header=True)
                part = physical[0][0]
            else:
                cell['column'] = group_cols[c-1]
                part = physical[0][cell['column']]
            edits[r,c] = (part,{})
        if (r,c) in edits:
            part, fields = edits[r,c]
            trace = {'original_column':c,'physical_grid_column':part['column']}
            cell.update(fields)
            cell.update(bbox=list(part['bbox']),geometry_level='cell',
                        measured_geometry='diagonal_header_aligned_grid',structure_repair=trace)
        fixed.append(cell)
    return fixed, {'method':'diagonal_header_aligned_grid','physical_group_start':start,
                   'repaired_prefix_rows':supported,'repaired_cells':len(edits),
                   'unmapped_rows':sorted(r for r in rows if r and r not in supported)}
