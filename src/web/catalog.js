const root = document.getElementById("catalog-workbench");
const el = (id) => root.querySelector("#"+id);
const n = (tag, text, attrs = {}) => {
  const node=document.createElement(tag);
  if(text!==undefined) node.textContent=text;
  for(const [key,value] of Object.entries(attrs)) node.setAttribute(key,value);
  return node;
};
const options = (values) => Object.entries(values).map(([v,t])=>n("option",t,{value:v}));
const status = (message="",error=false) => {
  el("catalog-status").textContent=message;
  el("catalog-status").classList.toggle("alert",error);
};
async function request(path,body) {
  const response=await fetch(path,body ? {method:"POST",headers:{"Content-Type":"application/json"},
     body:JSON.stringify(body)} : {});
  const data=await response.json();
  if(!response.ok) throw new Error(data.error||"操作失败");
  return data;
}
const post = (action,body={}) => request("/api/catalog",{action,...body});
let current=null, kindMap={}, schemeMap={}, relationMap={}, offset=0, seq=0, detailSeq=0;
const input = (type="text") => n("input",undefined,{type});
function field(title, control) {
  const row=n("label",title); row.append(control); return row;
}
function formSection(heading) {
  const frame=n("fieldset");frame.append(n("legend",heading));return frame;
}
function wire(form, action) {
  form.onsubmit=async ev=>{
    ev.preventDefault();
    let button=form.querySelector('button[type="submit"]');button.disabled=true;
    try{status("处理中…");await action();}catch(e){status(e.message,true);}finally{button.disabled=false;}
  };
}
async function load(reset=false) {
  if(reset) offset=0;
  const token=++seq;
  const query=new URLSearchParams({kind:el("kind-filter").value,q:el("query").value,status:el("status-filter").value,offset,limit:30});
  const data=await request("/api/catalog?"+query);
  if(token!==seq) return;
  if(!Object.keys(kindMap).length) el("kind-filter").replaceChildren(...options({"":"全部类别",...data.kinds}));
  kindMap=data.kinds;schemeMap=data.schemes;relationMap=data.relations;
  el("legacy-count").textContent="旧库可接入 "+data.legacy.reports+" 份报告、"+data.legacy.artifacts+" 条器号记录。重复接入不会重复建档。";
  el("import-legacy").disabled=!(data.legacy.reports || data.legacy.artifacts);
  el("catalog-results").replaceChildren();
  for(const row of data.items) {
    const b=n("button",undefined,{type:"button",class:"result-row","data-id":row.id,"aria-current":String(current===row.id)});
    b.append(n("span",row.label,{class:"result-label"}),n("span",kindMap[row.kind]+(row.status==="draft"?" · 待审校":""),
      {class:"result-meta"}));
    b.onclick=()=>open(row.id,true,true).catch(e=>status(e.message,true));
    const li=n("li");li.append(b);el("catalog-results").append(li);
  }
  if(!data.total) el("catalog-results").append(n("li","没有匹配档案。可以尝试短一点的编号，或清除类别与状态筛选。",{class:"empty"}));
  el("pager-info").textContent=data.total ? (data.offset+1)+"–"+(data.offset+data.items.length)+" / "+data.total : "0 条";
  el("catalog-previous").disabled=!offset;el("catalog-next").disabled=offset+data.items.length>=data.total;
  window.dispatchEvent(new CustomEvent("catalog-count-updated",{detail:{total:data.total,offset,kind:el("kind-filter").value,status:el("status-filter").value,currentId:current}}));
}
function makeRecordForm(item) {
  const form=n("form");form.id="record-form";
  const label=input();label.name="label";label.required=true;label.maxLength=255;label.value=item?.label||"";
  const type=n("select",undefined,{name:"kind"});type.append(...options(kindMap));type.value=item?.kind||"object";
  type.disabled=!!item;
  const description=n("textarea",undefined,{rows:"3"});description.value=item?.description||"";
  const who=input();who.required=true;who.placeholder="必填";
  const reason=input();reason.placeholder="标记已审校时必填";
  const state=n("select");state.append(...options({draft:"待审校",reviewed:"已审校"}));state.value=item?.status||"draft";
  const material=input(), period=input(), qty=input("number");
  material.value=String(item?.fields?.material||"");period.value=String(item?.fields?.period||"");
  qty.min="1";qty.step="1";qty.value=item?.fields?.quantity??"";
  const extra=n("details");extra.append(n("summary","扩展字段（JSON）"));
  const json=n("textarea",undefined,{rows:"5"});const fields={...(item?.fields||{})};
  for(const key of ["material","period","quantity"]) delete fields[key];
  json.value=JSON.stringify(fields,null,2);extra.append(json);
  form.append(field("名称",label),field("档案类别",type),field("说明",description),
    field("材质",material),field("年代",period),field("数量（选填，整件／该批总数）",qty),extra,
    field("审校状态",state),field("记录人",who),field("修改依据",reason),n("button","保存档案",{type:"submit",class:"primary"}));
  wire(form,async()=>{
    const fields=JSON.parse(json.value||"{}");
    if(!fields||Array.isArray(fields)||typeof fields!=="object")throw new Error("扩展字段必须是 JSON 对象");
    if(material.value.trim())fields.material=material.value.trim();
    if(period.value.trim())fields.period=period.value.trim();
    if(qty.value)fields.quantity=Number(qty.value);
    const result=await post("record",{id:item?.id,expected_revision:item?.revision,kind:type.value,
      label:label.value,description:description.value,status:state.value,actor:who.value,reason:reason.value,fields});
    await open(result.id);await load();status("已保存档案。");
  });
  return form;
}
function sectionList(title, rows, builder) {
  const section=n("section");section.append(n("h3",title));
  const list=n("ul");
  for(const row of rows){const li=n("li");li.append(...builder(row));list.append(li);}
  if(!rows.length)list.append(n("li","暂无"));
  section.append(list);return section;
}
function withForm(section, name, submitLabel, controls, action) {
  const details=n("details");details.append(n("summary",name));
  const form=n("form");form.append(...controls,n("button",submitLabel,{type:"submit"}));
  wire(form,action);details.append(form);section.append(details);
}
function detailsView(item) {
  const fragment=document.createDocumentFragment();
    const heading=n("div",undefined,{class:"detail-heading"});
  heading.append(n("span",kindMap[item.kind],{class:"muted"}),n("span",item.status==="draft"?"待审校":"已审校",{class:"pill "+item.status}));
  fragment.append(heading,n("h2",item.label));
  if(item.description)fragment.append(n("p",item.description));
  const labels={artifact_type:"器类",material:"材质",period:"年代",quantity:"数量",typology:"型式",
    excavation_unit:"探方／墓葬",stratum:"层位",reported_site:"报告所记遗址",reported_number:"报告原编号",
    publisher:"出版者",publish_year:"出版年",authors:"作者",measurements:"测量值",decoration:"纹饰"};
  const displayed=Object.entries(labels).filter(([k])=>item.fields?.[k]!=null);
  if(displayed.length)fragment.append(sectionList("已记录的属性",displayed,([key,label])=>{
    const v=item.fields[key];return [n("span",label+"："), n("span",typeof v==="object"?JSON.stringify(v):String(v))];
  }));
  if(item.fields?.legacy_source)fragment.append(n("p","旧库属性为来源记录，未自动视为已审校。",{class:"muted"}));
  if(item.fields?.identifier_conflict)fragment.append(n("p","旧库编号规范化后有冲突，请看原报告再核对。",{class:"alert"}));
  fragment.append(n("p","档案 ID：",{class:"muted"}),n("code",item.id));
  const edit=n("details");edit.append(n("summary","编辑档案"),makeRecordForm(item));fragment.append(edit);
  const ids=sectionList("多来源编号",item.identifiers,row=>[n("span",schemeMap[row.scheme]+" "+row.value+" · "+row.scope+(row.evidence?" · "+row.evidence:""))]);
  const scheme=n("select");scheme.append(...options(schemeMap));
  const scope=input(), value=input(), idEvidence=input(); scope.required=value.required=true;
  withForm(ids,"添加编号","保存编号",[field("编号类型",scheme),field("编号机构／范围",scope),
    field("编号原文",value),field("编号来源",idEvidence)],async()=>{
    await post("identifier",{id:item.id,scheme:scheme.value,scope:scope.value,value:value.value,evidence:idEvidence.value});
    await open(item.id);status("编号已记录。");
  });
  const links=sectionList("档案关联",item.relations,row=>{
    const button=n("button",row.target,{type:"button"});
    button.onclick=()=>open(row.target_id).catch(e=>status(e.message,true));
    return [n("span",(row.direction==="out"?"→ ":"← ")+relationMap[row.relation]+" "),button,n("span"," "+row.evidence,{class:"muted"})];
  });
  const relation=n("select");relation.append(...options(relationMap));
  const search=input("search"), target=n("select"), basis=input(); target.required=basis.required=true;
  target.append(n("option","先输入目标名称或编号",{value:""}));
  let searchSeq=0;
  const find=n("button","查找目标",{type:"button"}); find.onclick=async()=>{
    const t=++searchSeq;
    target.replaceChildren(n("option","查找中…",{value:""}));
    try{
      const data=await request("/api/catalog?"+new URLSearchParams({q:search.value,limit:20}));
      if(t!==searchSeq)return;
      const found=data.items.filter(x=>x.id!==item.id);
      target.replaceChildren(n("option",found.length?"请选择目标档案":"没有匹配结果",{value:""}),
        ...found.map(x=>n("option",x.label+" · "+kindMap[x.kind],{value:x.id})));
    }catch(e){status(e.message,true);}
  };
  withForm(links,"建立关联","保存关联",[field("关联类型",relation),field("检索目标",search),find,field("目标档案",target),
        field("关联依据",basis)],async()=>{
    await post("relation",{id:item.id,relation:relation.value,target_id:target.value,evidence:basis.value});
    await open(item.id);status("关联已保存；原档案没有合并或删除。");
  });
  const sources=sectionList("来源与影像",item.evidence,row=>{
    const entry=n("div",undefined,{class:"source-entry"});
    entry.append(n("span",row.citation||"原始证据",{class:"source-note"}));
    if(row.page) {
      entry.append(previewButton("原位看原页 "+(row.page.printed||row.page.scan),row.page.image_url));
      if(row.page.manifest_id && row.page.canvas_id) {
        const readerBtn=n("button","全宽原页",{type:"button",class:"source-reader-btn"});
        readerBtn.onclick=()=>{
          const xywhStr=Array.isArray(row.xywh)?row.xywh.join(","):(row.xywh||null);
          window.dispatchEvent(new CustomEvent("catalog-open-reader",{detail:{
            manifest_id:row.page.manifest_id,canvas_id:row.page.canvas_id,
            scan_index:row.page.scan,xywh:xywhStr,type:row.image_url?"figure":"text"
          }}));
        };
        entry.append(readerBtn);
      }
    }
    if(row.image_url)entry.append(previewButton("原位看裁片",row.image_url));
    if(row.manifest_url)entry.append(n("a","IIIF 卷册",{href:row.manifest_url,target:"_blank",rel:"noopener"}));
    const items=[entry];
    return items;
  });
  const cite=input(), canvas=input(), region=input();
  withForm(sources,"添加来源证据","保存来源",[field("来源说明／引文",cite),field("来源页 ID（选填）",canvas),
    field("已确认裁片 ID（选填）",region)],async()=>{
    await post("evidence",{id:item.id,citation:cite.value,canvas_id:canvas.value||null,region_id:region.value||null});
    await open(item.id);status("来源已关联。");
  });
  if(item.legacy_artifact_id) {
    sources.prepend(n("a","读取旧器物档案（JSON）",{href:"/api/artifact?id="+encodeURIComponent(item.legacy_artifact_id),
      target:"_blank",rel:"noopener"}));
  }
  fragment.append(ids,links,sources,sectionList("修改记录",item.history,row=>[n("span","第 "+row.revision+" 版 · "+row.actor+" · "+(row.reason||"建档或修改"))]));
  return fragment;
}
let detailAnimation;
function showDetail(...children) {
  const panel=el("detail");
  detailAnimation?.cancel();
  panel.replaceChildren(...children);
  panel.scrollTop=0;
  if(!matchMedia("(prefers-reduced-motion: reduce)").matches)
    detailAnimation=panel.animate([{opacity:.65,transform:"translateY(5px)"},{opacity:1,transform:"none"}],
      {duration:160,easing:"cubic-bezier(.2,.75,.25,1)"});
  for(const b of el("catalog-results").querySelectorAll("button[data-id]"))
    b.setAttribute("aria-current",String(b.dataset.id===current));
}
const preview=el("source-preview"), previewImg=el("preview-image"), retry=el("preview-retry");
const zoom=el("preview-zoom"), imageStage=previewImg.parentElement;
let activeSource, closing=false;
function setZoom(value){
  imageStage.classList.toggle("zoomed",value);
  zoom.setAttribute("aria-pressed",String(value));
  zoom.textContent=value?"适合窗口":"放大影像";
  imageStage.scrollTo(0,0);
}
zoom.onclick=()=>setZoom(zoom.getAttribute("aria-pressed")!=="true");
function closePreview(){
  if(!preview.open||closing)return;
  if(matchMedia("(prefers-reduced-motion: reduce)").matches){preview.close();return;}
  closing=true;
  preview.animate([{opacity:1,transform:"none"},{opacity:0,transform:"translateY(5px)"}],
    {duration:180,easing:"ease-in",fill:"both"}).finished.then(()=>preview.close());
}
el("preview-close").onclick=closePreview;
preview.addEventListener("cancel",ev=>{ev.preventDefault();closePreview();});
function loadPreview() {
  const {url,title}=activeSource;
  previewImg.removeAttribute("src");
  previewImg.classList.remove("ready");
  previewImg.dataset.loading="true";
  previewImg.alt=title;
  retry.hidden=true; zoom.disabled=true;setZoom(false);
  el("preview-state").textContent="正在读取影像…";
  previewImg.onload=()=>{delete previewImg.dataset.loading;previewImg.classList.add("ready");zoom.disabled=false;el("preview-state").textContent="";};
  previewImg.onerror=()=>{retry.hidden=false;el("preview-state").textContent="影像未能载入。仍可重试或打开原图。";};
  previewImg.src=url;
}
function previewButton(title, url) {
  const button=n("button",title,{type:"button","aria-haspopup":"dialog"});
  button.onclick=()=>{
    const source=new URL(url,location.origin);
    if(source.origin!==location.origin){status("该影像不在本地图库。",true);return;}
    activeSource={url:source.href,title,button};
    el("preview-title").textContent=title;
    el("preview-link").href=source.href;
    preview.showModal();
    loadPreview();
  };
  return button;
}
retry.onclick=loadPreview;
preview.addEventListener("close",()=>{
  previewImg.onload=previewImg.onerror=null;
  previewImg.removeAttribute("src");
  closing=false;for(const anim of preview.getAnimations())anim.cancel();
  activeSource?.button.focus();
  activeSource=null;
});
const focusSearchBtn=el("focus-search");
if(focusSearchBtn) focusSearchBtn.onclick=()=>document.getElementById("repoQuery")?.focus()||el("query").focus();
document.addEventListener("keydown",ev=>{
  const catalogView=document.getElementById("view-catalog");
  if(!catalogView?.classList.contains("active")||preview.open||ev.isComposing||ev.repeat)return;
  if((ev.ctrlKey||ev.metaKey)&&!ev.altKey&&ev.key.toLowerCase()==="k"){
    ev.preventDefault();
    (document.getElementById("repoQuery")||el("query")).focus();
  }
});
window.addEventListener("repo-catalog-search",ev=>{
  const detail=ev.detail||{};
  if(detail.q!==undefined) el("query").value=detail.q;
  if(detail.kind!==undefined) el("kind-filter").value=detail.kind;
  if(detail.status!==undefined) el("status-filter").value=detail.status;
  if(typeof detail.offset==="number") offset=Math.max(0,detail.offset);
  load(detail.reset!==false && typeof detail.offset!=="number").catch(e=>status(e.message,true));
});
window.__archaeohubCatalog={
  getState:()=>({q:el("query").value,kind:el("kind-filter").value,status:el("status-filter").value,offset,currentId:current}),
  restoreState:async(st={})=>{
    if(st.q!==undefined) el("query").value=st.q;
    if(st.kind!==undefined) el("kind-filter").value=st.kind;
    if(st.status!==undefined) el("status-filter").value=st.status;
    if(typeof st.offset==="number") offset=Math.max(0,st.offset);
    await load(false);
    if(st.currentId && st.currentId!==current) await open(st.currentId,false,false);
  },
  reload:()=>load(false),
  openById:async(id)=>{if(id) await open(id,true,false);}
};
el("catalog-results").addEventListener("keydown",ev=>{
  if(!["ArrowUp","ArrowDown"].includes(ev.key)||!ev.target.matches(".result-row"))return;
  const buttons=[...el("catalog-results").querySelectorAll(".result-row")];
  const next=buttons[buttons.indexOf(ev.target)+(ev.key==="ArrowDown"?1:-1)];
  if(next){ev.preventDefault();next.focus();}
});
async function open(id, setHash=true, focusDetail=false){
  const token=++detailSeq;
  const item=await request("/api/catalog?"+new URLSearchParams({id}));
  if(token!==detailSeq)return;
    current=id;showDetail(detailsView(item));
  if(focusDetail&&matchMedia("(max-width:625px)").matches)el("detail").focus();
  if(setHash && document.body.dataset.mainView==="catalog") history.replaceState(null,"","#catalog/"+encodeURIComponent(id));
}
el("filters").onsubmit=e=>{e.preventDefault();load(true).catch(e=>status(e.message,true));};
el("kind-filter").onchange=el("status-filter").onchange=()=>load(true).catch(e=>status(e.message,true));
el("catalog-previous").onclick=()=>{offset=Math.max(0,offset-30);load().catch(e=>status(e.message,true));};
el("catalog-next").onclick=()=>{offset+=30;load().catch(e=>status(e.message,true));};
el("new-record").onclick=()=>{
  detailSeq++;current=null;history.replaceState(null,"",location.pathname+location.search);
  showDetail(n("h2","新建档案"),makeRecordForm(null)); el("record-form").querySelector("input").focus();
};
el("import-legacy").onclick=async()=>{
  el("import-legacy").disabled=true;
  try{
    status("正在接入旧报告；原档案不会被改写…");
    const result=await post("import");
    await load(true);
    status("新增 "+result.documents_added+" 份报告和 "+result.objects_added+" 条器物档案。编号冲突 "+result.identifier_conflicts+" 条。");
  }catch(e){el("import-legacy").disabled=false;status(e.message,true);}
};
const syncRecordLink = () => {
  const id = location.hash.match(/^#(?:catalog\/)?([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$/i)?.[1];
  if(id && id!==current) return open(id,false);
};
const catalogReady = load();
catalogReady.then(syncRecordLink).catch(e=>status(e.message,true));
window.addEventListener("popstate",()=>catalogReady.then(syncRecordLink).catch(e=>status(e.message,true)));

