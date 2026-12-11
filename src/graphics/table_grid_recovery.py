"""Conservative table geometry recovery from a complete measured grid."""
from collections import defaultdict
import math
from statistics import median

import numpy as np


def regular_grid_cell_boxes(decoded, measured, *, width, height):
    """Resolve phantom axes by order only when every measured row is a full grid.

    The recognizer can split a drawn vertical axis into several logical indices.
    Never shift merged rows, accept partial coverage, or trust decoded values as
    geometric evidence. Keep physical boxes rather than manufacturing equal cells.
    """
    if not decoded or len(decoded)!=len(measured) or len(decoded)>1024 or min(width,height)<20:
        return {}
    decoded_rows=defaultdict(list)
    measured_rows=defaultdict(list)
    for cell in decoded:
        if cell.get('row_span',1)!=1 or cell.get('column_span',1)!=1:
            return {}
        decoded_rows[cell['row']].append(cell['column'])
    rows=len(decoded_rows)
    columns=len(decoded_rows.get(0,[]))
    if rows<3 or columns<3 or set(decoded_rows)!=set(range(rows)):
        return {}
    if any(sorted(v)!=list(range(columns)) for v in decoded_rows.values()):
        return {}
    for cell in measured:
        # Rows may not span; a phantom X rule can inflate column_span on an
        # otherwise closed contour, so actual horizontal geometry decides.
        if cell.get('row_span',1)!=1 or cell.get('method')!='grid' or cell.get('diagonal_header'):
            return {}
        box=cell.get('bbox',[])
        if len(box)!=4 or not all(math.isfinite(x) for x in box):
            return {}
        x0,y0,x1,y1=box
        if not (0<=x0<x1<=width and 0<=y0<y1<=height) or min(x1-x0,y1-y0)<8:
            return {}
        measured_rows[cell['row']].append(tuple(box))
    if set(measured_rows)!=set(decoded_rows) or any(len(v)!=columns for v in measured_rows.values()):
        return {}
    by_row=[sorted(measured_rows[r],key=lambda b:b[0]) for r in range(rows)]
    x_tolerance=max(6,width*.015)
    gap_tolerance=max(6,width*.012)
    reference=[(median(r[c][0] for r in by_row),median(r[c][2] for r in by_row)) for c in range(columns)]
    answer={}
    prior_bottom=None
    for rn,boxes in enumerate(by_row):
        center_y=median((b[1]+b[3])/2 for b in boxes)
        row_height=median(b[3]-b[1] for b in boxes)
        top,bottom=(median(b[i] for b in boxes) for i in (1,3))
        if prior_bottom is not None and abs(prior_bottom-top)>max(7,row_height*.22):
            return {}
        for cn,b in enumerate(boxes):
            x0,y0,x1,y1=b
            left,right=reference[cn]
            if (abs(x0-left)>x_tolerance or abs(x1-right)>x_tolerance
                    or abs((y0+y1)/2-center_y)>row_height*.25
                    or (cn and abs(x0-boxes[cn-1][2])>gap_tolerance)):
                return {}
            answer[rn,cn]=b
        prior_bottom=bottom
    return answer


def corroborated_regular_grid(image, decoded, measured):
    """Require the observed empty/nonempty pattern inside closed cells to agree."""
    height,width=image.shape[:2]
    boxes=regular_grid_cell_boxes(decoded,measured,width=width,height=height)
    if not boxes:
        return {}
    for cell in decoded:
        x0,y0,x1,y1=map(int,boxes[cell['row'],cell['column']])
        dx=max(2,min(8,(x1-x0)//12))
        dy=max(2,min(8,(y1-y0)//10))
        inside=image[y0+dy:y1-dy,x0+dx:x1-dx]
        if not inside.size:
            return {}
        gray=inside.mean(axis=2) if inside.ndim==3 else inside
        fraction=float(np.mean(gray<150))
        nonempty=bool(str(cell.get('text') or '').strip())
        if (nonempty and fraction<.002) or (not nonempty and fraction>.003):
            return {}
    return boxes
