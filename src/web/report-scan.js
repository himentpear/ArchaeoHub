const get = id => document.getElementById("scan-" + id);
const drop = get("drop"), input = get("file"), select = get("select");
const panel = get("job"), label = get("status"), progress = get("progress"), open = get("open");
const confirmation = get("confirm-row"), selected = get("selected"), confirm = get("confirm");
const MAX_BYTES = 128 * 1024 * 1024;
let active = false, depth = 0, manifestId, timer, pendingFile = null;
const LAST_JOB = "archaeohub.scan.last";

function render(message, value, error = false) {
  panel.hidden = false;
  panel.classList.toggle("scan-error", error);
  label.textContent = message;
  progress.hidden = value === null;
  if (value === undefined) progress.removeAttribute("value");
  else if (value !== null) progress.value = value;
}
function showSelection() {
  confirmation.hidden = active || !pendingFile;
  selected.textContent = pendingFile ? pendingFile.name + " · 待确认，尚未上传" : "";
  select.textContent = active ? "扫描进行中" : pendingFile ? "更换报告" : "选择报告";
}
function busy(value) {
  active = value;
  select.disabled = value;
  showSelection();
  drop.classList.toggle("scan-busy", value);
}
function watch(job) {
  try { sessionStorage.setItem(LAST_JOB, job.id); } catch {}
  busy(true);
  if (job.status === "completed") {
    busy(false);
    manifestId = job.manifest_id;
    render(job.filename + (job.reused ? " · 已在报告库中，未重复导入。" : " · 已扫描 " + job.total + " 页并建立报告索引。"), 100);
    open.hidden = false;
    return;
  }
  if (job.status === "failed") {
    busy(false);
    render(job.filename + " · " + job.error, null, true);
    return;
  }
  if (job.status === "scanning") {
    render(job.filename + " · 正在扫描 " + job.pages + " / " + job.total + " 页",
      job.total ? Math.round(job.pages / job.total * 100) : undefined);
  } else if (job.status === "indexing") {
    render(job.filename + " · 扫描完成，正在建立可检索的报告索引…", undefined);
  } else {
    render(job.filename + " · 正在检查 PDF…", undefined);
  }
  timer = setTimeout(() => poll(job.id), 900);
}
async function poll(id, failures = 0) {
  try {
    const response = await fetch("/api/report_scan?" + new URLSearchParams({id}), {cache:"no-store"});
    if (response.status === 404) {
      try { sessionStorage.removeItem(LAST_JOB); } catch {}
      busy(false); render("扫描任务不在当前服务中。可在文献列表查看，或重新提交 PDF。", null, true); return;
    }
    if (!response.ok) throw Error("状态不可用");
    watch(await response.json());
  } catch {
    if (failures < 4) timer = setTimeout(() => poll(id, failures + 1), 1700);
    else {busy(false); render("暂时无法读取扫描进度，刷新首页可重新连接任务。", null, true);}
  }
}
function stage(files) {
  if (active || !files.length) return;
  pendingFile = null;
  showSelection();
  open.hidden = true;
  if (files.length !== 1) {render("一次扫描一份 PDF，请只拖入一个文件。", null, true);return;}
  const file = files[0];
  if (!file.name.toLowerCase().endsWith(".pdf")) {render("请选择 PDF 格式的考古报告。", null, true);return;}
  if (!file.size || file.size > MAX_BYTES) {render("PDF 必须大于 0 字节且不超过 128 MB。", null, true);return;}
  panel.hidden = true;
  pendingFile = file;
  showSelection();
}
function submit() {
  if (active || !pendingFile) return;
  const file = pendingFile;
  pendingFile = null;
  open.hidden = true;
  clearTimeout(timer);
  busy(true);
  render(file.name + " · 正在传到本机扫描服务…", 0);
  const request = new XMLHttpRequest();
  request.open("POST", "/api/report_scan");
  request.responseType = "json";
  request.setRequestHeader("Content-Type", "application/pdf");
  request.setRequestHeader("X-Report-Name", encodeURIComponent(file.name));
  request.upload.onprogress = e => {
    if(e.lengthComputable) render(file.name + " · 正在传到本机扫描服务…", Math.round(e.loaded/e.total*100));
  };
  request.onload = () => {
    if (request.status === 202 && request.response?.id) watch(request.response);
    else {
      busy(false);
      render(request.response?.error || "未能提交报告，请重试。", null, true);
    }
  };
  request.onerror = () => {busy(false);render("连接已中断，未确认提交结果。刷新首页查看活动任务。", null, true);};
  request.send(file);
}
select.onclick = () => input.click();
input.onchange = () => {stage(input.files); input.value = "";};
confirm.onclick = submit;
get("cancel").onclick = () => {
  pendingFile = null;
  showSelection();
  select.focus();
};
function draggingFiles(event) {return [...(event.dataTransfer?.types || [])].includes("Files");}
drop.addEventListener("dragenter", event => {
  if (!draggingFiles(event)) return;
  event.preventDefault(); depth++;
  if (!active) drop.classList.add("scan-over");
});
drop.addEventListener("dragover", event => {
  if (!draggingFiles(event)) return;
  event.preventDefault(); event.dataTransfer.dropEffect = active ? "none" : "copy";
});
drop.addEventListener("dragleave", () => {if (--depth <= 0) {depth=0; drop.classList.remove("scan-over");}});
drop.addEventListener("drop", event => {
  if (!draggingFiles(event)) return;
  event.preventDefault(); depth=0; drop.classList.remove("scan-over"); stage(event.dataTransfer.files);
});
window.addEventListener("dragover", event => {if (draggingFiles(event)) event.preventDefault();});
window.addEventListener("drop", event => {if (draggingFiles(event)) event.preventDefault();});
open.onclick = () => window.dispatchEvent(new CustomEvent("open-scanned-report", {detail:manifestId}));
fetch("/api/report_scan",{cache:"no-store"}).then(r=>r.ok?r.json():null).then(r=>{
  if (active || !r) return;
  if (r.active) watch(r.active);
  else {
    let last;
    try { last = sessionStorage.getItem(LAST_JOB); } catch {}
    if (last) { busy(true); poll(last); }
  }
}).catch(()=>{});
