"""A continuation is a logical relationship, not proof of image overlap."""
import re
import cv2
import numpy as np
from src.graphics.geometry import box_polygon, transform_points, bounds


LABEL = re.compile(
    r"^(续\s*)?((?:附\s*)?表|图版|彩版|插图|附图|图)\s*"
    r"([一二三四五六七八九十百零〇○0-9]+(?:[.．]\d+)*)"
)
DASH_TABLE_LABEL = re.compile(r"^((?:附\s*)?表)\s*([—－]{2,})\s+(\S.+)")


def caption_for(region, lines, page_height, *, category=None):
    x0,y0,x1,y1=region
    nearby=[line for line in lines if (
        y0-page_height*.13 <= line["bbox"][1] <= y0+8
        or y1-8 <= line["bbox"][1] <= y1+page_height*.1
    ) and line["bbox"][0] < x1 and line["bbox"][2] > x0]
    marked=[]
    for line in nearby:
        first=line["text"].strip().split("\n",1)[0].strip()
        explicit=line.get("layout_label") in {"figure_title","table_title","chart_title","caption"}
        if explicit and (dash := DASH_TABLE_LABEL.match(first)):
            first=f"{dash[1]}{'一'*len(dash[2])} {dash[3]}"
        match=LABEL.match(first)
        if not match:
            continue
        is_table="表" in match[2]
        if category == "table" and not is_table or category in {"figure","chart"} and is_table:
            continue
        remainder=first[match.end():]
        if not explicit and (remainder.startswith(("、","，","。","和","中","所","为","可","及","至","到"))
                             or (remainder and not remainder[0].isspace() and category=="table")):
            continue
        marked.append((line,match,explicit))
    if not marked:
        return {"label":"","title":"","continuation":False,"appendix":False}
    def rank(item):
        line,match,explicit=item
        box=line["bbox"]
        distance=abs(y0-box[3]) if "表" in match[2] or "版" in match[2] else abs(box[1]-y1)
        return distance, not explicit
    line,match,_=min(marked,key=rank)
    return {"label":re.sub(r"\s+","",match[2]+match[3]).replace("○","〇"),
            "title":line["text"],"continuation":bool(match[1]),"appendix":"附" in match[2],
            "caption_bbox":line["bbox"]}


def table_label_key(label):
    if not label:
        return label
    match=LABEL.fullmatch(re.sub(r'\s+','',label))
    if not match:return label
    digits={character:index for index,character in enumerate('零一二三四五六七八九')}
    digits['〇']=digits['○']=0
    digits.update({str(index): index for index in range(10)})
    def number(value):
        if all(character in digits for character in value):
            return str(int(''.join(str(digits[character]) for character in value)))
        if any(character in '0123456789' for character in value):
            return value
        total=0;current=0
        for character in value:
            if character in digits:current=digits[character]
            else:total+=(current or 1)*{'十':10,'百':100}[character];current=0
        return str(total+current)
    return match[2]+'.'.join(number(part) for part in re.split(r'[.．]',match[3]))


def box_coverage(box,container):
    x0,y0,x1,y1=box
    return max(0,min(x1,container[2])-max(x0,container[0]))*max(0,min(y1,container[3])-max(y0,container[1]))/max(1,(x1-x0)*(y1-y0))


def boxes_coverage(box,containers):
    rectangles=[]
    for container in containers:
        clipped=[max(box[0],container[0]),max(box[1],container[1]),min(box[2],container[2]),min(box[3],container[3])]
        if clipped[2]>clipped[0] and clipped[3]>clipped[1]:rectangles.append(clipped)
    edges=sorted({value for rectangle in rectangles for value in (rectangle[0],rectangle[2])})
    area=0.
    for left,right in zip(edges,edges[1:]):
        intervals=sorted((rectangle[1],rectangle[3]) for rectangle in rectangles if rectangle[0]<=left and rectangle[2]>=right)
        height=0.;end=None
        for bottom,top in intervals:
            height+=max(0,top-max(bottom,end if end is not None else bottom))
            end=max(top,end if end is not None else top)
        area+=(right-left)*height
    return area/max(1,(box[2]-box[0])*(box[3]-box[1]))


def data_table_regions(regions, layout, lines, page_height):
    """Disambiguate measured grids inside illustrations using layout and captions."""
    kept=[];excluded=[]
    figures=[box['coordinate'] for box in layout.get('boxes',[]) if box['label'].lower() in {'image','figure','chart'}]
    for region in regions:
        if region['category']!='table':continue
        caption=caption_for(region['bbox'],lines,page_height)
        label=caption['label']
        if region['method']!='grid_supplement' or '表' in label:
            kept.append(region);continue
        coverage=boxes_coverage(region['bbox'],figures)
        if label.startswith('图') or coverage>=.8:
            excluded.append({**region,'reason':'grid_in_illustration','figure_coverage':round(coverage,4),'caption':caption})
        else:
            kept.append(region)
    return kept,excluded


def table_signature(cells,width,image=None,header_count=2):
    if not cells:return {"columns":0,"edges":[],"headers":[]}
    columns=max(c["column"]+c["column_span"] for c in cells)
    headers=[re.sub(r"\s+","",c.get("text","")) for c in cells if c["row"]<header_count and c.get("text")]
    edges=sorted({round(c["bbox"][0]/max(1,width),2) for c in cells if c.get("bbox")})
    method='cell_boxes'
    if image is not None:
        # Neural bboxes can surround text rather than cell boundaries. Prefer
        # measured rules only when their count corroborates the parsed columns.
        from src.graphics.vision import binary_grid,supported_vertical_rules
        binary,_,vertical,_=binary_grid(image)
        _,axes,_=supported_vertical_rules(binary,vertical)
        if axes is not None and len(axes)==columns+1:
            edges=[round(x/max(1,width),2) for x in axes[:-1]];method='supported_ruled_boundaries'
    return {"columns":columns,"edges":edges,"headers":headers,'edge_method':method}


def continuation_evidence(a,b):
    if a["manifest_id"]!=b["manifest_id"] or a.get("namespace")!=b.get("namespace"):
        return {"accepted":False,"reason":"different_source"}
    if a.get("category")!="table" or b.get("category")!="table":
        return {"accepted":False,"reason":"not_a_table_continuation"}
    if not a.get("label") or table_label_key(a["label"])!=table_label_key(b.get("label",'')):
        return {"accepted":False,"reason":"different_label"}
    adjacent=0<b["page"]-a["page"]<=1
    appendix=a.get("appendix") and b.get("appendix") and a.get("section_id")==b.get("section_id")
    if b['page']<=a['page'] or (not adjacent and not appendix):return {"accepted":False,"reason":"outside_search_scope"}
    sa,sb=a["signature"],b["signature"]
    if not sa["columns"] or sa["columns"]!=sb["columns"]:
        return {"accepted":False,"reason":"column_conflict"}
    ea,eb=sa.get("edges",[]),sb.get("edges",[])
    # A shared left edge is not evidence for a multi-column alignment.
    def usable(edges):
        return (len(edges) == sa['columns'] and all(isinstance(v, (int, float)) and 0 <= v < 1 for v in edges)
                and all(y - x >= .01 for x, y in zip(edges, edges[1:])))
    if not usable(ea) or not usable(eb):
        return {"accepted":False,"reason":"column_boundary_evidence_missing"}
    agreement=sum(abs(x-y)<=.025 for x,y in zip(ea,eb))/len(ea)
    words=lambda s:set("".join(s.get("headers",[])))
    wa,wb=words(sa),words(sb);similarity=len(wa&wb)/max(1,len(wa|wb))
    accepted=agreement>=.85 and similarity>=.5 and b.get("continuation",False)
    return {"accepted":accepted,"reason":"explicit_continuation" if accepted else "insufficient_structure_evidence",
        "edge_agreement":round(agreement,4),"header_similarity":round(similarity,4),"image_stitched":False}


def stitch_pair(first,second,category="figure"):
    """Only near-rigid, distinctive overlap can produce a composite. No inpainting."""
    factor=min(1.,1500/max(*first.shape[:2],*second.shape[:2]))
    images=[cv2.resize(im,None,fx=factor,fy=factor) for im in [first,second]]
    detector=cv2.SIFT_create(nfeatures=3000)
    features=[]
    for im in images:
        gray=cv2.cvtColor(im,cv2.COLOR_BGR2GRAY) if im.ndim==3 else im
        mask=np.full(gray.shape,255,np.uint8)
        if category=="table":
            from src.graphics.vision import binary_grid
            grid=binary_grid(gray)[3];mask[cv2.dilate(grid,np.ones((5,5),np.uint8))>0]=0
            mask[:int(gray.shape[0]*.18),:]=0  # repeated headers do not establish overlap
        features.append(detector.detectAndCompute(gray,mask))
    (ka,da),(kb,db)=features
    if da is None or db is None:return None,{"accepted":False,"reason":"no_distinctive_features"}
    pairs=cv2.BFMatcher().knnMatch(db,da,k=2)
    good=[m for pair in pairs if len(pair)==2 for m,n in [pair] if m.distance<.68*n.distance]
    if len(good)<24:return None,{"accepted":False,"reason":"insufficient_matches"}
    src=np.float32([kb[m.queryIdx].pt for m in good]);dst=np.float32([ka[m.trainIdx].pt for m in good])
    affine,inliers=cv2.estimateAffinePartial2D(src,dst,method=cv2.RANSAC,ransacReprojThreshold=2.)
    if affine is None:return None,{"accepted":False,"reason":"registration_failed"}
    keep=inliers.ravel().astype(bool);count=int(keep.sum());ratio=float(keep.mean())
    angle=float(np.degrees(np.arctan2(affine[1,0],affine[0,0])));scale=float(np.hypot(affine[0,0],affine[1,0]))
    if count<24 or ratio<.7 or abs(angle)>3 or not .95<scale<1.05:
        return None,{"accepted":False,"reason":"unstable_geometry","inliers":count,"inlier_ratio":ratio}
    matrix=np.vstack([affine,[0,0,1]]);matrix[:2,2]/=factor
    wa,ha=first.shape[1],first.shape[0];wb,hb=second.shape[1],second.shape[0]
    footprint=transform_points(box_polygon([0,0,wb,hb]),matrix)
    _,overlap_poly=cv2.intersectConvexConvex(np.float32(box_polygon([0,0,wa,ha])),np.float32(footprint))
    overlap=0 if overlap_poly is None else cv2.contourArea(overlap_poly)
    fraction=overlap/min(wa*ha,wb*hb)
    if not .12<fraction<.85:return None,{"accepted":False,"reason":"missing_or_duplicate_overlap","overlap":fraction}
    # Inliers must span a 2-D area, not a row of repetitive grid/axis marks.
    span=np.ptp(src[keep],axis=0)
    if span[0]<images[1].shape[1]*.15 or span[1]<images[1].shape[0]*.15:
        return None,{"accepted":False,"reason":"degenerate_overlap"}
    box=bounds(box_polygon([0,0,wa,ha])+footprint);x0,y0=np.floor(box[:2]).astype(int);x1,y1=np.ceil(box[2:]).astype(int)
    if (x1-x0)*(y1-y0)>2*(wa*ha+wb*hb):return None,{"accepted":False,"reason":"unreasonable_canvas"}
    shift=np.array([[1,0,-x0],[0,1,-y0],[0,0,1.]])
    shape=(x1-x0,y1-y0)
    a=cv2.warpPerspective(first,shift,shape);b=cv2.warpPerspective(second,shift@matrix,shape)
    ma=cv2.warpPerspective(np.full(first.shape[:2],255,np.uint8),shift,shape)>0
    mb=cv2.warpPerspective(np.full(second.shape[:2],255,np.uint8),shift@matrix,shape)>0
    out=np.full_like(a,255);out[ma]=a[ma];out[mb&~ma]=b[mb&~ma]
    both=ma&mb;out[both]=((a[both].astype(float)+b[both])/2).astype(np.uint8)
    return out,{"accepted":True,"method":"sift_similarity","inliers":count,"inlier_ratio":ratio,
        "overlap":fraction,"first_to_composite":shift.tolist(),"second_to_composite":(shift@matrix).tolist(),
        "seam":"average_only_in_verified_overlap","missing_pixels":int((~(ma|mb)).sum())}
