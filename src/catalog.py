"""Read/write catalogue services and idempotent legacy-report projection."""
from __future__ import annotations

import json
import re
import unicodedata

from sqlalchemy import func, or_, select, update

from src.catalog_models import CatalogEvidence as Evidence, CatalogIdentifier as Identifier
from src.catalog_models import CatalogRecord as Record, CatalogRelation as Relation
from src.db.models import Artifact, ArtifactOccurrence, Canvas, Manifest, Revision, Work
from src.region_models import ArtifactImageRegion

KINDS = {
    "object": "单件器物", "lot": "遗物批次／成组器物", "site": "遗址／保护单位",
    "project": "考古项目", "activity": "发掘／入藏／修复事件", "agent": "机构／人员", "context": "探方／层位／出土语境", "feature": "遗迹／建筑／构件",
    "sample": "样本／标本", "inscription": "铭文／文字记录", "document": "报告／文献",
    "media": "照片／图纸／数字资源", "other": "其他记录",
}
SCHEMES = {"excavation": "发掘器号", "accession": "馆藏号", "inventory": "盘点号",
           "field": "田野编号", "legacy": "旧号", "doi": "DOI", "external": "外部库编号"}
RELATIONS = {"part_of": "属于／组成部分", "from_context": "出土于", "sample_of": "取样自",
             "documented_in": "记载于", "depicts": "表现／拍摄对象", "inscribed_on": "题刻于",
             "related": "相关", "same_as": "经审校为同一对象"}
STATES = {"draft", "reviewed"}


def line(value, label, maximum=255, required=False):
    if not isinstance(value, str) or len(value.strip())>maximum or (required and not value.strip()):
        raise ValueError(f"{label}长度不符")
    return value.strip()


def identifier_key(value):
    # Keep circled stratum numbers: NFKC would turn ③ into 3 and conflate IDs.
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", value)).translate(
        str.maketrans("：∶︰", ":::")).casefold()


def record(session, id):
    item=session.get(Record, id)
    if item is None:
        raise LookupError("未找到总库档案")
    return item


def shape(item):
    return {k:getattr(item,k) for k in ("id","kind","label","description","fields","status","revision",
                                      "legacy_artifact_id","source_work_id")}


def list_records(session, *, kind="", q="", offset=0, limit=30, status=""):
    if (kind and kind not in KINDS) or (status and status not in STATES) or not 1<=limit<=100 or offset<0:
        raise ValueError("无效的分类、状态或分页")
    q=line(q,"检索词",128)
    clauses=[]
    if kind:
        clauses.append(Record.kind==kind)
    if status:
        clauses.append(Record.status==status)
    if q:
        key=identifier_key(q)
        id_hit=select(Identifier.record_id).where(or_(Identifier.value.contains(q,autoescape=True),
                                                     Identifier.key.contains(key,autoescape=True)))
        typed_fields=[Record.fields[k].as_string().contains(q,autoescape=True)
                      for k in ("material","period","artifact_type","reported_number","reported_site","excavation_unit")]
        clauses.append(or_(Record.label.contains(q,autoescape=True),
                           Record.description.contains(q,autoescape=True),Record.id==q,Record.id.in_(id_hit),
                           *typed_fields))
    total=session.scalar(select(func.count()).select_from(Record).where(*clauses))
    rows=session.scalars(select(Record).where(*clauses).order_by(Record.kind,Record.label,Record.id)
                         .limit(limit).offset(offset)).all()
    counts=dict(session.execute(select(Record.kind,func.count()).group_by(Record.kind)).all())
    scope_count={"reports":session.scalar(select(func.count()).select_from(Work)),
                 "artifacts":session.scalar(select(func.count()).select_from(Artifact))}
    return {"items":[shape(o) for o in rows],"total":total,"offset":offset,"limit":limit,
            "kinds":KINDS,"schemes":SCHEMES,"relations":RELATIONS,"counts":counts,"legacy":scope_count}


def page_ref(session, canvas_id):
    page=session.get(Canvas,canvas_id) if canvas_id else None
    if not page:
        return None
    manifest=page.manifest
    return {"canvas_id":page.id,"manifest_id":manifest.id,"report":manifest.work.title,
            "scan":page.scan_index,"printed":page.printed_page_label,
            "image_url":f"/iiif/image/{manifest.id}/{page.scan_index}/full/max/0/default.jpg"}


def get_detail(session, id):
    item=record(session,id)
    ids=[{"scheme":i.scheme,"scope":i.scope,"value":i.value,"evidence":i.evidence}
         for i in session.scalars(select(Identifier).where(Identifier.record_id==id)
                                  .order_by(Identifier.scheme,Identifier.value))]
    relations=[]
    for link in session.scalars(select(Relation).where(or_(Relation.subject_id==id,Relation.object_id==id))
                                .order_by(Relation.relation,Relation.id)):
        outbound=link.subject_id==id
        other=record(session,link.object_id if outbound else link.subject_id)
        relations.append({"relation":link.relation,"direction":"out" if outbound else "in",
                          "target_id":other.id,"target":other.label,"evidence":link.evidence})
    evidence=[{"citation":row.citation,"page":page_ref(session,row.canvas_id),"xywh":row.xywh,
               "image_url":f"/api/artifact_region_image?id={row.region_id}" if row.region_id else None}
              for row in session.scalars(select(Evidence).where(Evidence.record_id==id).order_by(Evidence.id))]
    if item.legacy_artifact_id:
        for occ in session.scalars(select(ArtifactOccurrence).where(
                ArtifactOccurrence.artifact_id==item.legacy_artifact_id).order_by(ArtifactOccurrence.id).limit(100)):
            evidence.append({"citation":occ.context_snippet or occ.role,"page":page_ref(session,occ.canvas_id),
                             "xywh":occ.target_xywh,"kind":"report_occurrence"})
        for region in session.scalars(select(ArtifactImageRegion).where(
                ArtifactImageRegion.artifact_id==item.legacy_artifact_id,ArtifactImageRegion.status=="approved")
                .order_by(ArtifactImageRegion.id).limit(100)):
            evidence.append({"citation":region.view_label or "原页裁片","page":page_ref(session,region.canvas_id),
                             "xywh":region.xywh,"image_url":f"/api/artifact_region_image?id={region.id}"})
    if item.source_work_id:
        for m in session.scalars(select(Manifest).where(Manifest.work_id==item.source_work_id)
                                 .order_by(Manifest.volume_number)):
            evidence.append({"citation":m.label,"manifest_url":f"/iiif/manifest/{m.id}/manifest.json"})
    audit=[{"revision":r.revision_no,"actor":r.actor,"reason":r.reason,"at":r.created_at.isoformat()}
           for r in session.scalars(select(Revision).where(Revision.entity_type=="catalog_record",
               Revision.entity_id==id).order_by(Revision.revision_no.desc()).limit(30))]
    return {**shape(item),"identifiers":ids,"relations":relations,"evidence":evidence,"history":audit}


def edit_record(session, *, kind, label, actor, description="", fields=None,
                status="draft", id=None, expected_revision=None, reason=""):
    if kind not in KINDS or status not in STATES:
        raise ValueError("未知类型或状态")
    label=line(label,"档案名称",255,True)
    actor=line(actor,"记录人",128,True)
    reason=line(reason,"修改依据",255,status=="reviewed")
    description=line(description,"说明",12000)
    fields={} if fields is None else fields
    if not isinstance(fields,dict) or len(json.dumps(fields,ensure_ascii=False,allow_nan=False))>20000:
        raise ValueError("扩展字段需要是 20,000 字以内的 JSON 对象")
    if "quantity" in fields and (type(fields["quantity"]) is not int or fields["quantity"]<1):
        raise ValueError("数量必须是正整数")
    values=dict(kind=kind,label=label,description=description,fields=fields,status=status)
    before={}
    if id:
        item=record(session,id)
        if type(expected_revision) is not int or expected_revision!=item.revision:
            raise ValueError("档案版本已更新，请刷新再修改")
        if kind!=item.kind:
            raise ValueError("档案类型不能直接改写；请建新档并关联")
        before=shape(item)
        values["revision"]=expected_revision+1
        updated=session.execute(update(Record).where(Record.id==id,Record.revision==expected_revision)
            .values(**values).execution_options(synchronize_session=False))
        if updated.rowcount!=1:
            raise ValueError("档案版本已更新，请刷新再修改")
        session.refresh(item)
    else:
        item=Record(**values)
        session.add(item)
        session.flush()
    after=shape(item)
    session.add(Revision(entity_type="catalog_record",entity_id=item.id,revision_no=item.revision,
                         actor=actor,reason=reason,before_state=before,after_state=after))
    return after


def add_identifier(session, *, id, scheme, scope, value, evidence=""):
    record(session,id)
    if scheme not in SCHEMES:
        raise ValueError("未知编号类型")
    scope=line(scope,"编号机构／范围",160,True)
    value=line(value,"编号",160,True)
    evidence=line(evidence,"编号来源",2000)
    key=identifier_key(value)
    prior=session.scalar(select(Identifier).where(Identifier.scheme==scheme,Identifier.scope==scope,Identifier.key==key))
    if prior and prior.record_id!=id:
        raise ValueError("相同类型、范围下的编号已用于另一档案；先核对身份")
    if prior:
        return {"id":prior.id,"existing":True}
    item=Identifier(record_id=id,scheme=scheme,scope=scope,value=value,key=key,evidence=evidence)
    session.add(item);session.flush()
    return {"id":item.id,"existing":False}


def add_relation(session, *, id, relation, target_id, evidence):
    a,b=record(session,id),record(session,target_id)
    evidence=line(evidence,"关联依据",2000,True)
    if id==target_id or relation not in RELATIONS:
        raise ValueError("无效的关联")
    if relation=="same_as" and (a.kind!=b.kind or a.status!="reviewed" or b.status!="reviewed"):
        raise ValueError("同一对象关联要求两条同类型档案均已审校")
    if relation=="from_context" and (a.kind not in {"object","lot","sample","feature"} or b.kind!="context"):
        raise ValueError("出土关系只能把遗物、样本或遗迹关联到发掘语境")
    if relation=="documented_in" and b.kind!="document":
        raise ValueError("该关联的目标须为报告或文献")
    if relation=="depicts" and a.kind!="media":
        raise ValueError("拍摄关系应从数字资源出发")
    if relation=="inscribed_on" and a.kind!="inscription":
        raise ValueError("题刻关系应从铭文/文字记录出发")
    if relation=="sample_of" and a.kind!="sample":
        raise ValueError("取样关系应从样本出发")
    if relation=="part_of":
        edges=session.execute(select(Relation.subject_id,Relation.object_id).where(Relation.relation=="part_of")).all()
        parents={}
        for child,parent in edges:
            parents.setdefault(child,[]).append(parent)
        frontier=[target_id]; seen=set()
        while frontier:
            current=frontier.pop()
            if current==id:
                raise ValueError("上下级关系不能成环")
            if current not in seen:
                seen.add(current);frontier.extend(parents.get(current,[]))
    if relation in {"same_as","related"}:
        id,target_id=sorted((id,target_id))
    prior=session.scalar(select(Relation).where(Relation.subject_id==id,Relation.object_id==target_id,
                                               Relation.relation==relation))
    if prior:
        return {"id":prior.id,"existing":True}
    link=Relation(subject_id=id,object_id=target_id,relation=relation,evidence=evidence)
    session.add(link);session.flush()
    return {"id":link.id,"existing":False}


def add_evidence(session, *, id, citation="", canvas_id=None, region_id=None, xywh=None):
    item=record(session,id)
    citation=line(citation,"来源说明",2000)
    if region_id:
        region=session.get(ArtifactImageRegion,region_id)
        if (region is None or region.status!="approved" or (canvas_id and canvas_id!=region.canvas_id)
                or (item.legacy_artifact_id and region.artifact_id!=item.legacy_artifact_id)):
            raise ValueError("裁片不可用或与原页／旧档案不一致")
        canvas_id=region.canvas_id
        xywh=region.xywh
    if canvas_id:
        canvas=session.get(Canvas,canvas_id)
        if not canvas:
            raise LookupError("找不到来源页")
        if xywh is not None:
            if (not isinstance(xywh,list) or len(xywh)!=4 or any(type(v) is not int for v in xywh)):
                raise ValueError("裁框应为四个整数")
            x,y,w,h=xywh
            if min(x,y)<0 or min(w,h)<1 or x+w>canvas.width or y+h>canvas.height:
                raise ValueError("裁框超出原页")
    elif xywh is not None:
        raise ValueError("裁框必须关联来源页")
    if not citation and not canvas_id:
        raise ValueError("至少填写来源说明或原页编号")
    row=Evidence(record_id=id,canvas_id=canvas_id,region_id=region_id,xywh=xywh,citation=citation)
    session.add(row);session.flush()
    return {"id":row.id}


def import_legacy(session):
    existing_objects=set(session.scalars(select(Record.legacy_artifact_id).where(Record.legacy_artifact_id.is_not(None))))
    docs={r.source_work_id:r.id for r in session.scalars(select(Record).where(Record.source_work_id.is_not(None)))}
    ids={(i.scheme,i.scope,i.key) for i in session.scalars(select(Identifier))}
    result={"documents_added":0,"objects_added":0,"identifier_conflicts":0}
    for work in session.scalars(select(Work).order_by(Work.id)):
        if work.id in docs:
            continue
        r=Record(kind="document",label=work.title[:255],description="",source_work_id=work.id,
                 fields={"legacy_source":True,"publisher":work.publisher,"publish_year":work.publish_year,
                         "authors":work.authors,"reported_site":work.site_name})
        session.add(r);session.flush()
        docs[work.id]=r.id
        result["documents_added"]+=1
    for art in session.scalars(select(Artifact).order_by(Artifact.work_id,Artifact.artifact_no)):
        if art.id in existing_objects:
            continue
        ident=str(art.artifact_no)
        fields={"legacy_source":True,"reported_number":ident}
        fields.update({key:getattr(art,key) for key in ("artifact_type","typology","material","period",
            "excavation_unit","stratum","decoration","measurements") if getattr(art,key)})
        key=("excavation","report:"+art.work_id,identifier_key(ident))
        if key in ids:
            fields["identifier_conflict"]=True
            result["identifier_conflicts"]+=1
        r=Record(kind="object",label=(art.name or ident)[:255],description="",fields=fields,legacy_artifact_id=art.id)
        session.add(r);session.flush()
        if key not in ids:
            ids.add(key)
            session.add(Identifier(record_id=r.id,scheme=key[0],scope=key[1],key=key[2],
                                  value=ident,evidence="原发掘报告器号；以原档案为准"))
        session.add(Relation(subject_id=r.id,relation="documented_in",object_id=docs[art.work_id],
                             evidence="旧库报告关系；未推定跨报告同一实物"))
        result["objects_added"]+=1
    return result

