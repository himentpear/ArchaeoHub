"""Conservative source-pixel outline proposals for paired coin rubbings."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from functools import lru_cache
from statistics import median
import unicodedata

from PIL import Image, ImageOps

import cv2
import numpy as np

ANGLE = np.linspace(0, 2*np.pi, 48, endpoint=False)
UNIT_X, UNIT_Y = np.cos(ANGLE), np.sin(ANGLE)


def applies_to(figure, entries):
    title = figure.caption_text or ''
    return (6 <= len(entries) <= 80 and '拓' in title and
            bool(re.search(r'铜钱|铜币|钱币|古钱|钱拓|古币',title)))


def circular_outlines(gray):
    """Measure rings at a bounded scale and require edge support in all quadrants."""
    height,width = gray.shape
    shorter = min(width,height)
    blurry = cv2.GaussianBlur(gray,(5,5),1)
    circles = cv2.HoughCircles(blurry,cv2.HOUGH_GRADIENT,1,max(12,round(shorter*.028)),
        param1=110,param2=28,minRadius=max(10,round(shorter*.023)),maxRadius=max(11,round(shorter*.105)))
    if circles is None:
        return []
    distance = cv2.distanceTransform((cv2.Canny(blurry,45,110)==0).astype('uint8'),cv2.DIST_L2,3)
    outlines = []
    for x,y,r in circles[0][:400]:
        if not (r+1 <= x < width-r-1 and r+1 <= y < height-r-1):
            continue
        sx = np.rint(x+r*UNIT_X).astype(int)
        sy = np.rint(y+r*UNIT_Y).astype(int)
        rim = distance[sy,sx] <= max(2.5,r*.095)
        quadrants = rim.reshape(4,12).mean(axis=1)
        if rim.mean() >= .65 and quadrants.min() >= .42:
            outlines.append((float(x),float(y),float(r),float(rim.mean())))
    return outlines


def _scaled_rings(gray, width, height):
    factor = min(1.,1400/max(width,height))
    if factor<1:
        gray = cv2.resize(gray,(round(width*factor),round(height*factor)),interpolation=cv2.INTER_AREA)
    return circular_outlines(gray),gray.shape[1]/width,gray.shape[0]/height


def _fits_pair(upper, lower):
    ux,uy,ur,_=upper
    lx,ly,lr,_=lower
    d=2*lr
    return (.73<=ur/lr<=1.37 and abs(ux-lx)<=.18*d
            and -.025*d<=ly-lr-(uy+ur)<=.57*d)


def row_gap_limits(rings, points, *, excluded=()):
    """Learn a band per physical row from distinct, already-read nearby labels.

    Each candidate is judged against other labels in its row, not itself.
    Newly recovered numbers cannot loosen their own acceptance band.
    """
    samples=[]
    for number,(px,py,inferred) in points.items():
        if inferred or number in excluded:
            continue
        choices=[]
        for i,(x,y,r,support) in enumerate(rings):
            d=2*r
            ratio=(py-y-r)/d
            if (abs(px-x)<=.19*d and .025<=ratio<=.48
                    and any(_fits_pair(upper,rings[i]) for upper in rings)):
                choices.append((abs(px-x)/d + .4*(1-support),i,ratio))
        if not choices:
            continue
        choices.sort()
        best,i,ratio=choices[0]
        if len(choices)>1 and choices[1][0]-best<.12:
            continue
        x,y,r,_=rings[i]
        samples.append((number,i,x,y+r,2*r,ratio))
    limits={}
    for number,(px,py,_) in points.items():
        for i,(x,y,r,_) in enumerate(rings):
            d=2*r
            if abs(px-x)>.23*d or not .025*d<=py-y-r<=.50*d:
                continue
            row={j:ratio for other,j,xx,bottom,diameter,ratio in samples
                 if other!=number and j!=i and .65<=diameter/d<=1.55
                 and abs(bottom-y-r)<=.28*max(d,diameter) and abs(xx-x)>.45*d}
            if len(row)<2:
                continue
            band=list(row.values()); middle=median(band)
            if max(band)-min(band)>.18:
                continue
            limits[number,i]=min(.46,max(.29,middle+.145))
    return limits


def pair_outlines(gray, scope, points, *, do_not_calibrate=()):
    """Use independently read numerals only; never fill a grid slot by index."""
    x0,y0,width,height = scope
    if min(width,height)<180:
        return {}
    rings,fx,fy = _scaled_rings(gray,width,height)
    local_points={number:((ax-x0)*fx,(ay-y0)*fy,inferred)
                  for number,(ax,ay,inferred) in points.items()}
    row_limits=row_gap_limits(rings,local_points,excluded=do_not_calibrate)
    selected = {}

    def equivalent(a,b):
        x,y,r,_=rings[a];u,v,s,_=rings[b]
        return math.hypot(x-u,y-v) <= .20*max(r,s) and .8<=r/s<=1.25

    for number,(px,py,inferred) in local_points.items():
        if inferred:
            continue
        proposals = []
        for j,(lx,ly,lr,ls) in enumerate(rings):
            d = 2*lr
            label_gap = py-ly-lr
            if abs(px-lx)>.23*d or not .025*d <= label_gap <= row_limits.get((number,j),.29)*d:
                continue
            for i,(ux,uy,ur,us) in enumerate(rings):
                if not _fits_pair(rings[i],rings[j]):
                    continue
                cost = (abs(px-lx)+abs(ux-lx)+.45*abs(ur-lr))/d + .40*(2-ls-us)
                proposals.append((cost,i,j))
        if not proposals:
            continue
        cost,upper,lower = min(proposals)
        if any(other-cost<.10 and not (equivalent(i,upper) and equivalent(j,lower))
               for other,i,j in proposals if (i,j)!=(upper,lower)):
            continue
        selected[number]=(upper,lower)

    # Count both exact reuse and almost-identical Hough responses.
    used = Counter(i for ids in selected.values() for i in ids)
    def exclusive(index):
        return used[index]==1 and not any(i!=index and equivalent(index,i) for i in used)

    def bounds(index):
        x,y,r,_ = rings[index]
        extent = r*1.065+1
        left = max(x0,x0+math.floor((x-extent)/fx))
        top = max(y0,y0+math.floor((y-extent)/fy))
        right = min(x0+width,x0+math.ceil((x+extent)/fx))
        bottom = min(y0+height,y0+math.ceil((y+extent)/fy))
        return [left,top,right-left,bottom-top]

    return {number:[bounds(i) for i in ids] for number,ids in selected.items()
            if all(exclusive(i) for i in ids)}



def read_digit_patch(patch, reader):
    """Recognize only a detached, small numeral, confirmed by two renderings."""
    raw=np.asarray(patch)
    if raw.size<30 or np.ptp(raw)<18:
        return None
    a=np.asarray(ImageOps.autocontrast(patch))
    _,ink=cv2.threshold(a,0,255,cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)
    n,_,boxes,_=cv2.connectedComponentsWithStats(ink)
    glyphs=[(x,y,w,h) for x,y,w,h,area in boxes[1:n] if area>=4 and h>=3 and
            0<x<x+w<a.shape[1] and 0<y<y+h<a.shape[0] and h<=a.shape[0]*.62]
    if not 1<=len(glyphs)<=3:
        return None
    l=min(x for x,y,w,h in glyphs); t=min(y for x,y,w,h in glyphs)
    r=max(x+w for x,y,w,h in glyphs); b=max(y+h for x,y,w,h in glyphs)
    if not .11<=(r-l)/(b-t)<=2.9 or b-t>a.shape[0]*.65:
        return None
    names=[]
    for frame in (a,255-ink):
        chip=frame[t:b,l:r]
        chip=cv2.resize(chip,None,fx=4,fy=4,interpolation=cv2.INTER_CUBIC)
        chip=cv2.copyMakeBorder(chip,7,7,8,8,cv2.BORDER_CONSTANT,value=255)
        out=reader(chip,use_det=False,use_cls=False)
        if not out.txts or not out.scores or out.scores[0]<.90:
            return None
        name=unicodedata.normalize('NFKC',out.txts[0]).strip()
        if not re.fullmatch(r'[1-9][0-9]{0,2}',name):
            return None
        names.append(name)
    return (names[0],(l+r)/2,(t+b)/2) if names[0]==names[1] else None


@lru_cache(maxsize=24)
def recover_window_numbers(source, digest, size, scope, allowed, existing):
    """Read bounded high-res crops at contour-defined sites; no row-order guesses."""
    from src.artifact_crop_context import OCR_LOCK, number_reader
    x0,y0,w,h=scope
    if not allowed or min(w,h)<180:
        return ()
    with Image.open(source) as image:
        page=image.convert('L')
    canvas=page.resize(size)
    rings,fx,fy=_scaled_rings(np.asarray(canvas.crop((x0,y0,x0+w,y0+h))),w,h)
    if len(rings)<4:
        return ()
    scale_x,scale_y=page.width/size[0],page.height/size[1]
    # Prefer strong, large rims; suppress small interior circles before OCR.
    proposals=defaultdict(list)
    processed=[]
    with OCR_LOCK:
        reader=number_reader()
        for x,y,r,support in sorted(rings,key=lambda z:(-z[2],-z[3]))[:80]:
            if any(math.hypot(x-u,y-v)+r<=q*1.14 for u,v,q in processed):
                continue
            processed.append((x,y,r))
            d=2*r
            if any(abs((ax-x0)*fx-x)<=.32*d and 0<=(ay-y0)*fy-y-r<=.65*d for ax,ay in existing):
                continue
            l,t,rr,bb=x-.34*d,y+r+.008*d,x+.34*d,min(fy*h,y+r+.55*d)
            if rr>fx*w or l<0:
                continue
            neighbor_tops=[v-q for u,v,q,_ in rings
                           if v>y+r+.10*d and l<u+q and u-q<rr and t<v+q and v-q<bb]
            if neighbor_tops:
                bb=min(bb,min(neighbor_tops)-1)
            if bb-t<.15*d:
                continue
            box=(math.floor((x0+l/fx)*scale_x),math.floor((y0+t/fy)*scale_y),
                 math.ceil((x0+rr/fx)*scale_x),math.ceil((y0+bb/fy)*scale_y))
            reading=read_digit_patch(page.crop(box),reader)
            if not reading:
                continue
            number,px,py=reading
            if number in allowed:
                point=(round((box[0]+px)/scale_x),round((box[1]+py)/scale_y))
                if all(math.dist(point,prev)>8 for prev in proposals[number]):
                    proposals[number].append(point)
    return tuple((number,*points[0]) for number,points in proposals.items() if len(points)==1)
