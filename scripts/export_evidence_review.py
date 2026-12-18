"""Export local self-contained evidence sheets with interactive PDF line overlays."""

import argparse
import base64
import json
import sys
from pathlib import Path

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.ingest.page_pipeline import file_hash
from src.io_utils import atomic_write, read_json

HTML = """<!doctype html><html lang=zh-CN><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>考古智汇 · 原页证据核对</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f4f2eb;color:#1a302c;font:15px/1.55 "Microsoft YaHei",sans-serif}
header{padding:17px 3%;display:flex;gap:14px;align-items:center;flex-wrap:wrap;background:#183c37;color:white}
b{font-size:19px;letter-spacing:.08em}small{color:#6c776d}header small{color:#cbe2d4}
button,input,select{padding:9px 11px;color:inherit;font:inherit;background:white;border:1px solid #d8dcd1;border-radius:5px}
select{color:#153e38;max-width:100%}header select{margin-left:auto}main{max-width:1680px;margin:auto;padding:20px 3%;display:grid;grid-template-columns:minmax(340px,1fr) minmax(360px,1fr);gap:22px}
aside{position:sticky;top:8px;align-self:start}figure{margin:0;position:relative;box-shadow:0 2px 13px #1f39351c}
img{display:block;width:100%}.lit{position:absolute;outline:2px solid #af4a16;background:#ffbf5255;pointer-events:none}
nav{display:flex;gap:8px;margin:14px 0}input{flex:1;min-width:0}
article{background:white;border:1px solid #deded4;padding:17px;margin-bottom:14px;border-radius:6px}
h2{font-family:serif;font-size:22px;margin:0 0 10px}p{margin:6px 0;overflow-wrap:anywhere}
.ref{color:#954220;margin-right:10px}.item{text-align:left;width:100%;margin-bottom:6px;cursor:pointer;overflow-wrap:anywhere}
.item:hover,.selected{background:#dcece4;border-color:#428174}#proof{max-height:32vh;overflow:auto}
#proof h3{font-size:14px;margin:12px 0 4px;color:#6d4532}
#warnings{font-size:14px;color:#8a471c}#warnings:empty{display:none}
#exam{margin-bottom:12px;background:#fff;border-radius:5px;border:1px solid #d8dcd1}
summary{padding:11px;cursor:pointer;color:#185144}#answers{max-height:32vh;overflow:auto;padding:0 12px}
#answers div{border-top:1px solid #edece4;padding:8px 0}#answers button{padding:3px 8px;font-size:13px;margin-right:6px;cursor:pointer}
.miss{color:#923617;background:#fff4e5}.ok{color:#135142;background:#edf7f0}
#list{max-height:54vh;overflow:auto}#tally{margin-top:6px}#terms{color:#6d5642}
@media(max-width:850px){main{display:block}aside{position:static;margin-bottom:20px}#proof{max-height:none}}
</style>
<header><b>考古智汇</b> 原页证据核对 <small>本地只读 · 不写入正式库</small><select id=page aria-label=选择报告></select></header>
<main><aside><figure id=sheet><img id=paper alt=报告原页></figure>
<p id=tally></p><p id=warnings role=status></p><small>橙框标示所选记录引用的原文行。待审记录可能缺少部分或全部证据。</small></aside>
<section><details id=exam hidden><summary id=totals></summary><div id=answers></div></details>
<article id=proof></article><nav><select id=tier aria-label=状态></select>
<input id=search placeholder="搜索主体、数值或 #编号" aria-label=筛选记录></nav>
<div id=terms></div><div id=list></div></section></main>
<script>
const pages=__PAGES__, el=id=>document.getElementById(id);
const states={Candidate:'自动候选',NeedsReview:'待审',Rejected:'未采纳',Duplicate:'重复'};
const modes={O:'陈述',I:'推断',U:'未确定',C:'转引'};
const roles={subject:'主体',subject_part:'主体部位',raw_predicate:'谓词',value:'值或受事',object_part:'受事部位',qualifier:'限定',unit:'单位'};
const reasons={keep:'核对通过',reject:'核对未通过',unsure:'依据不足',conflict:'存在冲突',dup:'重复',
invalid_fields:'字段不完整',missing_literal:'找不到原文',invalid_box:'坐标无效',unknown_anchor:'无法定位',
anchor_without_event:'锚点未包含本条事实',unproven_header:'表头关联未证实',distant_subject:'主体位置过远',ocr_crop_required:'请核对原图'};
function why(f){const [code,part]=(f.reason||'').split(':');return [reasons[code]||code,roles[part]||part].filter(Boolean).join(' · ')}
function make(tag,text,parent,cls=''){const x=document.createElement(tag);x.textContent=text;x.className=cls;parent.appendChild(x);return x}
let page;
function title(f){if(!f.subject)return JSON.stringify(f.raw);let value=f.value;
if(f.unit&&!value.endsWith(f.unit))value+=f.unit;
value+=f.unit&&f.object_part.startsWith(f.unit)?f.object_part.slice(f.unit.length):f.object_part;
return [f.subject+f.subject_part,f.predicate,value].join(' · ')}
function select(f,button){
document.querySelectorAll('.lit').forEach(x=>x.remove());
document.querySelectorAll('.selected').forEach(x=>x.classList.remove('selected'));
const proof=el('proof');proof.replaceChildren();
if(!f){make('p','没有匹配的记录',proof);return}
button.classList.add('selected');make('h2',title(f),proof);
make('small',[states[f.status],modes[f.mode],f.qualifier,why(f)].filter(Boolean).join('  /  '),proof);
if(f.recheck||f.judge)make('p',f.recheck||f.judge,proof);
if(f.related?.length){
 make('h3','同一冲突中的其他记录',proof);
 for(const i of f.related)make('p','#'+i+'   '+title(page.facts[i]),proof);
}
if(f.normalized_value&&f.value!==f.normalized_value)make('p','规范值  '+f.normalized_value,proof);
const seen=new Set();
for(const r of f.refs){
 const line=make('p','',proof);make('span',roles[r.role]+' · '+r.id,line,'ref');make('span',r.quote,line);
 if(seen.has(r.id))continue;seen.add(r.id);
 const [a,b,c,d]=r.box,z=make('div','',el('sheet'),'lit');
 Object.assign(z.style,{left:100*a/page.w+'%',top:100*b/page.h+'%',width:100*(c-a)/page.w+'%',height:100*(d-b)/page.h+'%'})
}
proof.scrollTop=0
}
function filter(){
const list=el('list');list.replaceChildren();let count=0;
page.facts.forEach((f,i)=>{const s=el('search').value.trim().toLowerCase();
if(f.status!==el('tier').value||(s.startsWith('#')?s!=='#'+i:![title(f),JSON.stringify(f.raw),why(f),f.normalized_value].join(' ').toLowerCase().includes(s)))return;
 const btn=make('button','#'+i+'   '+title(f),list,'item');btn.onclick=()=>select(f,btn);if(!count++)btn.click()});
el('terms').textContent='共 '+count+' 条';if(!count)select();list.scrollTop=0
}
function grades(){
 el('exam').hidden=!page.exam;if(!page.exam)return;
 const root=el('answers');root.replaceChildren();
 el('totals').textContent='盲测逐题核对　'+page.exam.grades.map(g=>g.name+' '+g.hits+'/'+page.exam.pos+' · 负控误收 '+g.bad).join('　');
 page.exam.items.forEach((t,i)=>{
   const expected=i<page.exam.pos;
   const row=make('div','',root);
   make('p',(expected?'正例 '+(i+1):'负控 '+(i+1-page.exam.pos))+'　'+t.join(' · '),row);
   const info=make('small','',row);
   for(const g of page.exam.grades){
    const m=g.results[i], found=m.candidate!=null;
    const status=found?(expected?'命中':'误收')+' #'+m.candidate:(expected?'未命中':'未误收');
    const btn=make('button',g.name+'  '+status,row,found===expected?'ok':'miss');
    btn.title=m.reason;
    btn.onclick=()=>{
      info.textContent=g.name+'　'+m.reason;
      if(found){el('tier').value='Candidate';el('search').value='#'+m.candidate;filter()}
      else{select();el('proof').textContent='未找到等价候选。'+m.reason}
    }
   }
 })
}
function change(){page=pages[el('page').selectedIndex];el('paper').src='data:image/jpeg;base64,'+page.jpg;grades();
el('warnings').textContent=page.warnings.join(' · ');
el('search').value='';el('tier').replaceChildren();
for(const [key,label] of Object.entries(states)){el('tier').add(new Option(label+'  '+(page.counts[key]||0),key))}
el('tally').textContent='PDF 第 '+page.n+' 页  ·  '+page.rows+' 行  ·  '+page.reviewed+' 行定向复读';filter()}
pages.forEach(p=>el('page').add(new Option(p.label))); el('page').onchange=change;el('tier').onchange=filter;el('search').oninput=filter;change()
</script></html>"""


def sheet(path, label, pdf):
    from src.evidence_review import conflicts

    data = read_json(path)
    if data["sha"] != file_hash(pdf):
        raise ValueError("Wrong source PDF")
    src = data["source"]
    with fitz.open(pdf) as doc:
        p = doc[src["page"] - 1]
        p.set_rotation(0)
        pix = p.get_pixmap(matrix=fitz.Matrix(2.4, 2.4), alpha=False)
        jpg = base64.b64encode(pix.tobytes("jpg", jpg_quality=87)).decode("ascii")
    warnings = []
    if not src["rows"]:
        warnings.append("无可读文字")
    if src.get("issues"):
        warnings.append("原页文字或版面需核对")
    if any(r["status"] != "Completed" for r in data["receipts"]):
        warnings.append("部分调用未完成，请检查预算与调用记录")
    if any(o.get("check") for step in ["first", "second"] for o in data[step]["outcomes"]):
        warnings.append("有原文行需人工核对")
    pending = [(i, f) for i, f in enumerate(data["final"]) if f.get("reason") == "conflict"]
    for i, f in pending:
        f["related"] = [j for j, g in pending if j != i and conflicts(f, g)]
    return dict(
        warnings=warnings,
        label=label,
        n=src["page"],
        w=src["bounds"][2],
        h=src["bounds"][3],
        jpg=jpg,
        rows=len(src["rows"]),
        reviewed=sum(len(o["targets"]) for o in data["second"]["outcomes"]),
        counts=data["counts"],
        facts=data["final"],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--grades", action="store_true", help="Link saved masked grades to candidates")
    args = parser.parse_args()
    plan = read_json(args.plan)
    pages = [
        sheet(args.run / k / "targeted.json", r.get("title", k), Path(r["pdf"]))
        for k, r in plan.get("cases", plan).items()
    ]
    if args.grades:
        for (key, case), page in zip(plan["cases"].items(), pages, strict=True):
            grades = []
            for name, model in (("Pro", "deepseek-v4-pro"), ("Flash", "deepseek-flash")):
                saved = read_json(args.run / "assessment" / model / "results.json")["cases"][key]
                if saved["output_sha"] != file_hash(args.run / key / "targeted.json"):
                    raise ValueError("Grades do not match the saved records")
                grades.append(
                    dict(
                        name=name,
                        hits=saved["positive"],
                        bad=saved["negative"],
                        results=saved["matches"],
                    )
                )
            page["exam"] = dict(
                pos=len(case["positive"]), items=case["positive"] + case["negative"], grades=grades
            )
    encoded = json.dumps(pages, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    atomic_write(args.out, HTML.replace("__PAGES__", encoded).encode("utf8"))


if __name__ == "__main__":
    main()
