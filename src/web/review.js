const STATUS = {pending:'待复审', in_review:'复审中', approved:'已通过', rejected:'已排除'};
const VERDICTS = {same_object:'同一器物', different_object:'不同器物', insufficient:'证据不足'};
const ORIGIN = {ai:'AI建议', system:'系统检测', manual:'人工新增'};
const SUGGESTION_LABELS = {
  verify_header_rows:'核对表头行与层级关系', verify_unit_scope:'核对计量单位的适用范围',
  interpret_as_count:'核对该数值是否表示数量', interpret_as_note:'核对该文字是否属于表注',
  verify_type_code:'核对型式代码与分组关系', leave_unresolved:'证据不足，需人工对照原图核查',
  span_ambiguity:'核对跨行、跨列的合并范围', header_ambiguity:'核对表头归属', unreadable:'原文难以辨读，需核对原图',
};
const taskTitle = task => task.risk === 'manual_ocr_review'
  ? (['graphic_object','graphic_cell'].includes(task.target_type) ? '表格复审' : '正文复审') : task.risk_label;

function node(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined) item.textContent = text;
  return item;
}

export function createReviewWorkbench({root, request, documents, openReader, openGraphic, openAttribute, openGrounding}) {
  root.innerHTML = `
    <div class="rw-toolbar">
      <h2>复审工作台</h2>
      <div class="rw-counts" aria-live="polite"><span><strong id="rw-pending">0</strong>待复审</span><span><strong id="rw-done">0</strong>已处理</span></div>
      <div class="rw-toolbar-actions"><span id="rw-provider" class="rw-ai-indicator">正在检查AI服务</span><button id="rw-settings">AI接入配置</button><button id="rw-provider-settings">复核 API 配置</button><button id="rw-create" class="primary">新增人工复审</button></div>
    </div>
    <div class="rw-layout">
      <aside class="rw-queue" aria-label="复审任务队列">
        <div class="rw-filters">
          <select id="rw-document" class="rw-wide" aria-label="复审报告"><option value="all">全部报告</option></select>
          <select id="rw-scope" aria-label="复审类型"><option value="all">全部类型</option><option value="identifiers">器号冲突</option><option value="figures">图版与裁片</option><option value="tables">表格</option><option value="ocr">OCR与表格</option><option value="attributes">器物属性</option><option value="footnotes">脚注</option><option value="mapping">页码对应</option><option value="toc">目录</option></select>
          <select id="rw-status" aria-label="复审状态"><option value="pending">待复审</option><option value="in_review">复审中</option><option value="approved">已通过</option><option value="rejected">已排除</option><option value="all">全部状态</option></select>
          <select id="rw-origin" class="rw-wide" aria-label="复审来源"><option value="all">全部来源</option><option value="ai">AI建议</option><option value="system">系统检测</option><option value="manual">人工新增</option></select>
          <input id="rw-query" class="rw-wide" type="search" aria-label="搜索复审事项" placeholder="搜索复审说明或任务ID">
        </div>
        <div class="rw-queue-head"><span id="rw-total">正在加载</span><button id="rw-refresh" aria-label="刷新复审队列">刷新</button></div>
        <div id="rw-tasks" class="rw-task-list"></div>
        <div class="rw-pagination"><button id="rw-prev">上一页</button><span id="rw-page-info"></span><button id="rw-next">下一页</button></div>
      </aside>
      <section class="rw-source" aria-label="复审原文与原图">
        <div id="rw-source-controls" class="rw-source-toolbar" hidden>
          <div class="rw-source-tabs"><button id="rw-page-tab" class="active">原页</button><button id="rw-table-tab">结构表</button></div>
          <select id="rw-page" aria-label="复审来源页"></select>
          <button id="rw-zoom-out" aria-label="缩小原图">−</button><span id="rw-zoom-label" class="rw-meta">100%</span><button id="rw-zoom-in" aria-label="放大原图">＋</button><button id="rw-locate">定位</button>
        </div>
        <div id="rw-source-empty" class="rw-empty-context"><h3>选择一项开始复审</h3><p>对照原页核查器号、图版、表格和正文。</p></div>
        <div id="rw-viewport" class="rw-scan-viewport" hidden><div id="rw-sheet" class="rw-scan-sheet"><img id="rw-image" alt="复审来源原页"><svg id="rw-overlay" aria-hidden="true"></svg></div></div>
        <iframe id="rw-table" class="rw-table-frame" title="来源结构表" sandbox="allow-same-origin" hidden></iframe>
        <div id="rw-source-caption" class="rw-source-caption" hidden><span id="rw-page-caption"></span><span id="rw-geometry"></span></div>
      </section>
      <aside class="rw-editor" aria-label="人工与AI复审面板">
        <div id="rw-editor-empty" class="rw-empty">从左侧队列选择复审事项，或新增一项人工复审。</div>
        <div id="rw-detail" class="rw-detail-scroll" hidden>
          <div class="rw-detail-heading"><h3 id="rw-title"></h3><span id="rw-state" class="rw-status"></span></div>
          <div id="rw-meta" class="rw-meta"></div><p id="rw-description" class="rw-description"></p>
          <div id="rw-source-warning" class="rw-warning" hidden>该来源已有更新版本或暂不可用，请在阅览器中核对当前来源。</div>
          <div class="rw-link-row"><button id="rw-reader">打开原页阅览</button><button id="rw-advanced" hidden>打开专用审校</button></div>
          <div id="rw-proposal-section" class="rw-section" hidden><h4 id="rw-proposal-heading">复审建议</h4><div id="rw-suggestions"></div></div>
          <section id="rw-identifier-section" class="rw-section" hidden>
            <h4>逐条对照器号证据</h4><p class="rw-hint">同号不等于同一器物。此处只记录审校判断，不合并档案。</p>
            <div id="rw-identifier-evidence" class="rw-identifier-evidence"></div>
            <label class="rw-label" for="rw-verdict">复审结论</label><select id="rw-verdict">
              <option value="">请选择</option><option value="same_object">同一器物</option><option value="different_object">不同器物</option><option value="insufficient">证据不足，保留复审</option>
            </select>
          </section>
          <div id="rw-text-section" class="rw-section">
            <h4>人工核对</h4>
            <label id="rw-unit-label" class="rw-label" for="rw-unit">来源文字行或单元格</label><select id="rw-unit"></select>
            <label class="rw-label">原始OCR</label><pre id="rw-original" class="rw-original"></pre>
            <label class="rw-label" for="rw-correction">当前文字与人工更正</label><textarea id="rw-correction" spellcheck="false"></textarea>
            <p id="rw-edit-hint" class="rw-hint">核对原图后保存更正。</p>
          </div>
          <div id="rw-ai-section" class="rw-ai-card"><div class="rw-ai-card-head"><strong>AI辅助复审</strong><button id="rw-run-ai">发起AI复审</button></div><p id="rw-ai-message" class="rw-ai-message"></p><progress id="rw-ai-progress" max="1" value="0" hidden></progress><button id="rw-view-ai" hidden>查看AI建议</button></div>
          <div class="rw-section"><h4>审校信息</h4><label class="rw-label" for="rw-actor">审校人</label><input id="rw-actor" autocomplete="name" placeholder="填写姓名" maxlength="128"><label class="rw-label" for="rw-note">原图依据与说明</label><textarea id="rw-note" placeholder="说明核对位置、修改内容及依据" maxlength="255"></textarea></div>
          <details id="rw-evidence" class="rw-evidence"><summary>查看任务依据</summary><pre id="rw-evidence-text"></pre></details>
          <div class="rw-section"><h4>修订历史</h4><div id="rw-history"></div></div>
        </div>
        <div id="rw-actions" class="rw-action-bar" hidden><div class="rw-action-buttons"><button id="rw-approve" class="primary">保存并通过</button><button id="rw-reject">排除此项</button><button id="rw-next-task">下一项</button></div><p id="rw-feedback" class="rw-feedback" role="status" aria-live="polite"></p></div>
      </aside>
    </div>`;

  const el = id => root.querySelector('#rw-' + id);
  const state = {items:[], total:0, offset:0, limit:40, detail:null, unit:null, docs:[], configuration:null,
    queueVersion:0, detailVersion:0, zoom:100, imagePage:null, view:'page', job:null, timer:null, active:false,
    loaded:false, initialization:null, saving:false, appliedFilters:{}};
  let savedActor = '';
  try { savedActor = localStorage.getItem('archaeology-review-actor') || ''; } catch {}
  el('actor').value = savedActor;

  const isTable = detail => detail?.object_id && (!detail.object_category || detail.object_category === 'table');
  const isIdentifier = () => state.detail?.target_type === 'identifier_conflict';
  const pending = () => state.detail && ['pending','in_review'].includes(state.detail.status);
  const dirty = () => pending() && ((state.unit && el('correction').value !== state.unit.text) || el('note').value.trim() || (isIdentifier() && el('verdict').value !== (state.detail.identifier_verdict || '')));
  const discardDraft = () => !dirty() || window.confirm('放弃当前未保存的更正与说明并切换？');
  const post = (url, body) => request(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const feedback = (message, error=false) => { el('feedback').textContent = message; el('feedback').classList.toggle('error', error); };
  const run = action => async event => { try { await action(event); } catch (error) { feedback(error.message, true); } };
  const context = () => !state.detail || isIdentifier() || (state.detail.object_id && !isTable(state.detail)) ? null : state.detail.object_id
    ? {target_type:'graphic_object', target_id:state.detail.object_id, expected_revision:state.detail.object_revision}
    : state.detail.canvas_id ? {target_type:'canvas', target_id:state.detail.canvas_id, expected_revision:state.detail.page_revision} : null;
  const contextKey = () => { const value = context(); return value ? value.target_type + '/' + value.target_id : ''; };

  async function loadQueue({keepSelection=true, selectFirst=true}={}) {
    const version = ++state.queueVersion;
    el('total').textContent = '加载中';
    const query = new URLSearchParams({manifest:el('document').value, scope:el('scope').value,
      status:el('status').value, origin:el('origin').value, q:el('query').value.trim(), offset:state.offset, limit:state.limit});
    const result = await request('/api/review_workbench?' + query);
    if (version !== state.queueVersion) return;
    state.appliedFilters = Object.fromEntries(['document','scope','status','origin'].map(name => [name, el(name).value]));
    state.items = result.items; state.total = result.total;
    el('pending').textContent = (result.counts.pending || 0) + (result.counts.in_review || 0);
    el('done').textContent = (result.counts.approved || 0) + (result.counts.rejected || 0);
    el('total').textContent = result.total + ' 项复审事项';
    el('page-info').textContent = result.total ? `${Math.floor(state.offset / state.limit) + 1} / ${Math.ceil(result.total / state.limit)}` : '0 / 0';
    el('prev').disabled = state.offset === 0;
    el('next').disabled = state.offset + state.limit >= result.total;
    renderQueue();
    if (!keepSelection) clearDetail();
    if (selectFirst && !state.detail && result.items.length) await selectTask(result.items[0].id);
  }

  function renderQueue() {
    el('tasks').replaceChildren();
    if (!state.items.length) el('tasks').append(node('p', 'rw-empty', '当前筛选下没有复审事项。'));
    for (const item of state.items) {
      const button = node('button', 'rw-task');
      button.classList.toggle('selected', item.id === state.detail?.id);
      button.setAttribute('aria-pressed', String(item.id === state.detail?.id));
      const top = node('div', 'rw-task-top');
      top.append(node('span', 'rw-task-title', taskTitle(item)), node('span', 'rw-origin ' + item.origin, ORIGIN[item.origin]));
      button.append(top);
      if (item.risk !== 'manual_ocr_review') button.append(node('p', 'rw-task-description', item.description));
      button.append(node('p', 'rw-task-meta',
        item.document + (item.scan_index ? ' · 物理页 ' + item.scan_index : ' · 文献级事项')
        + (['graphic_object','graphic_cell','table'].includes(item.target_type) ? ' · 表格' : ['canvas','alto_line','ocr','line'].includes(item.target_type) ? ' · 正文' : '')));
      button.onclick = run(() => selectTask(item.id));
      el('tasks').append(button);
    }
  }

  function clearDetail() {
    state.detail = null; state.unit = null; state.job = null; state.detailVersion++;
    clearTimeout(state.timer);
    el('detail').hidden = el('actions').hidden = true;
    el('editor-empty').hidden = false;
    el('source-empty').hidden = false;
    el('source-empty').replaceChildren(node('h3', '', '选择一项开始复审'), node('p', '', '可更换筛选或新增人工复审。'));
    el('source-controls').hidden = el('source-caption').hidden = el('viewport').hidden = el('table').hidden = true;
  }

  async function selectTask(identifier, {force=false}={}) {
    if (!force && state.detail?.id === identifier) return;
    if (!force && !discardDraft()) return;
    const version = ++state.detailVersion;
    const retained = state.detail?.id === identifier ? {unitId:state.unit?.id, zoom:state.zoom, view:state.view} : {};
    const detail = await request('/api/review_workbench?id=' + encodeURIComponent(identifier));
    if (version !== state.detailVersion) return;
    clearTimeout(state.timer);
    state.detail = detail; state.job = null; state.unit = null; state.zoom = retained.zoom || 100; state.imagePage = null;
    renderQueue(); renderDetail(retained.unitId, retained.view);
    await loadLatestJob();
  }

  function renderDetail(preferredUnit, preferredView='page') {
    const detail = state.detail;
    el('detail').hidden = el('actions').hidden = false;
    el('editor-empty').hidden = true;
    el('title').textContent = taskTitle(detail);
    el('state').textContent = STATUS[detail.status] || detail.status;
    el('state').className = 'rw-status ' + detail.status;
    el('meta').textContent = `${detail.document}${detail.scan_index ? ' · 物理页 ' + detail.scan_index : ''} · ${ORIGIN[detail.origin]}`
      + (detail.object_revision !== null ? (isTable(detail) ? ' · 表格修订 ' : ' · 图版修订 ') + detail.object_revision : detail.page_revision !== null ? ' · 页面修订 ' + detail.page_revision : '');
    el('description').textContent = detail.description;
    el('description').hidden = detail.risk === 'manual_ocr_review';
    el('source-warning').hidden = detail.source_available;
    el('reader').disabled = !detail.canvas_id;
    el('advanced').hidden = !detail.object_id && (!detail.special_action || (detail.special_action.type === 'reader' && !detail.canvas_id));
    el('advanced').textContent = detail.object_id ? (isTable(detail) ? '表格与高级审校' : '图版与高级审校') : detail.special_action?.type === 'attribute' ? '器物属性审校'
      : detail.special_action?.type === 'grounding' ? '核对器物裁框' : '打开专用审校';
    el('text-section').hidden = !detail.units.length;
    el('ai-section').hidden = isIdentifier() || (detail.object_id && !isTable(detail)) || detail.special_action?.type === 'grounding';
    renderIdentifierEvidence();
    el('unit').replaceChildren(...detail.units.map(unit => new Option(unit.label, unit.id)));
    el('unit-label').textContent = detail.editor_kind === 'cell' ? '来源单元格' : '来源文字行';
    el('page').replaceChildren(...detail.pages.map(page => new Option(
      '物理页 ' + page.scan_index + (page.printed_page ? ' · 印刷页 ' + page.printed_page : ''), page.id)));
    el('table-tab').hidden = !isTable(detail);
    el('table').removeAttribute('src');
    el('note').value = pending() ? '' : detail.resolution_note || '';
    el('note').disabled = !pending();
    el('evidence-text').textContent = JSON.stringify(detail.snapshot, null, 2);
    el('evidence').hidden = !detail.snapshot?.length;
    el('history').replaceChildren();
    for (const item of detail.history) {
      const entry = node('div', 'rw-history-entry');
      entry.append(node('div', 'rw-meta', `${item.actor} · ${new Date(item.created_at).toLocaleString('zh-CN')}`), node('p', '', item.note || '审校记录'));
      if (item.after?.verdict) entry.append(node('p', '', VERDICTS[item.after.verdict] || item.after.verdict));
      if (item.after?.text !== undefined) entry.append(node('p', 'rw-original', item.after.text));
      el('history').append(entry);
    }
    if (!detail.history.length) el('history').append(node('p', 'rw-hint', '当前事项等待首次人工处置。'));
    renderSuggestions();
    if (detail.units.length) chooseUnit(detail.units.some(unit => unit.id === preferredUnit) ? preferredUnit : detail.units[0].id, true);
    else if (detail.pages.length) {
      showPage(detail.pages[0].id);
      el('geometry').textContent = detail.special_action?.type === 'grounding' ? '器物候选定位' : '来源定位';
    }
    else {
      el('source-empty').hidden = false;
      el('source-empty').replaceChildren(node('h3', '', '文献级复审事项'), node('p', '', '请查看右侧任务依据，填写审校结论。'));
      el('viewport').hidden = el('source-controls').hidden = el('source-caption').hidden = true;
    }
    showSourceView(preferredView === 'table' && isTable(detail) ? 'table' : 'page');
    el('approve').textContent = isIdentifier() ? '保存判断' : '保存并通过';
    el('reject').hidden = isIdentifier();
    el('reject').textContent = detail.origin === 'ai' ? '拒绝建议' : '排除此项';
    updateActions(); feedback(''); renderAI();
  }

  function renderIdentifierEvidence() {
    const detail = state.detail;
    el('identifier-section').hidden = !isIdentifier();
    const evidence = el('identifier-evidence');
    evidence.replaceChildren();
    if (!isIdentifier()) return;
    el('verdict').value = detail.identifier_verdict || '';
    el('verdict').disabled = !pending();
    for (const candidate of detail.identifier_candidates || []) {
      const card = node('article', 'rw-identifier-card');
      const name = candidate.label && candidate.label !== candidate.number ? ' · ' + candidate.label : '';
      card.append(node('strong', '', (candidate.number || '编号未录') + name));
      if (!candidate.sources?.length) card.append(node('p', 'rw-hint', '未找到可定位的原页证据'));
      for (const source of candidate.sources || []) {
        const ref = node('div', 'rw-identifier-source');
        if (source.canvas_id && detail.pages.some(page => page.id === source.canvas_id)) {
          const jump = node('button', '', '物理页 ' + source.scan_index
            + (source.printed_page ? ' · 印刷页 ' + source.printed_page : ''));
          jump.type = 'button';
          jump.onclick = () => { showSourceView('page'); showPage(source.canvas_id); };
          ref.append(jump);
        }
        if (source.role) {
          const role = {mentioned:'正文记载', illustrated:'线图', photographed:'照片', tabulated:'表格', captioned:'图注', excavation_context:'出土语境'}[source.role];
          if (role) ref.append(node('span', 'rw-meta', role));
        }
        if (source.figure_number || source.caption) ref.append(node('p', 'rw-hint', [source.figure_number, source.caption].filter(Boolean).join(' · ')));
        if (source.snippet && source.snippet !== source.caption) ref.append(node('p', 'rw-hint', source.snippet));
        if (source.crop_url?.startsWith('/iiif/') || source.crop_url?.startsWith('/api/artifact_region_image?')) {
          const crop = node('img', 'rw-identifier-crop');
          crop.src = source.crop_url; crop.alt = '器号来源裁片'; crop.loading = 'lazy';
          crop.addEventListener('error', () => { crop.hidden = true; });
          ref.append(crop);
        }
        card.append(ref);
      }
      evidence.append(card);
    }
  }

  function chooseUnit(identifier, force=false) {
    if (!force && state.unit && el('correction').value !== state.unit.text && !discardDraft()) {
      el('unit').value = state.unit.id; return false;
    }
    const unit = state.detail.units.find(item => item.id === identifier);
    if (!unit) return false;
    state.unit = unit;
    el('unit').value = identifier;
    el('original').textContent = unit.raw ?? '原始提取记录待补充';
    el('correction').value = unit.text;
    el('correction').disabled = !pending() || !state.detail.editor_kind || !state.detail.source_available;
    el('edit-hint').textContent = state.detail.editor_kind ? '核对原图后保存更正，器号与数值变更请写明依据。' : '该事项通过专用审校入口处置，可在此核对关联原文。';
    showPage(unit.canvas_id);
    el('geometry').textContent = ({cell:'单元格定位', line:'文字行定位', block:'文字块定位', table:'整表级定位', grid_axes:'网格推定定位'})[unit.geometry_level] || '来源定位';
    highlightUnit(); updateActions();
    highlightTableCell();
    return true;
  }

  function showPage(identifier) {
    const page = state.detail.pages.find(item => item.id === identifier);
    if (!page) return;
    el('source-empty').hidden = true;
    el('source-controls').hidden = el('source-caption').hidden = false;
    el('page').value = identifier;
    if (state.imagePage !== identifier) {
      el('image').src = page.image_url;
      state.imagePage = identifier;
    }
    el('overlay').setAttribute('viewBox', `0 0 ${page.width} ${page.height}`);
    el('page-caption').textContent = '物理页 ' + page.scan_index + (page.printed_page ? ' · 印刷页 ' + page.printed_page : '');
    el('sheet').style.width = state.zoom + '%';
    el('zoom-label').textContent = state.zoom + '%';
    highlightUnit();
  }

  function highlightUnit() {
    el('overlay').replaceChildren();
    if (state.detail?.special_action?.type === 'grounding') {
      for (const candidate of state.detail.snapshot?.[0]?.candidates || []) {
        const evidence = (xywh, isNumber=false) => {
          const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
          for (const [index, key] of ['x','y','width','height'].entries()) rect.setAttribute(key, xywh[index]);
          rect.classList.add('rw-evidence-reveal');
          if (isNumber) rect.classList.add('rw-figure-number');
          el('overlay').append(rect);
        };
        for (const view of candidate.views || [candidate.xywh]) evidence(view);
        if (candidate.number_xywh) evidence(candidate.number_xywh, true);
      }
      return;
    }
    const unit = state.unit;
    if (!unit || unit.canvas_id !== state.imagePage) return;
    const [x0, y0, x1, y1] = unit.bbox;
    const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    for (const [key, value] of Object.entries({x:x0, y:y0, width:x1-x0, height:y1-y0})) rect.setAttribute(key, value);
    rect.classList.add('rw-evidence-reveal');
    el('overlay').append(rect);
  }

  function showSourceView(view) {
    state.view = view;
    el('page-tab').classList.toggle('active', view === 'page');
    el('table-tab').classList.toggle('active', view === 'table');
    el('viewport').hidden = view !== 'page' || !state.detail?.pages.length;
    el('table').hidden = view !== 'table';
    if (view === 'table' && !el('table').getAttribute('src')) {
      el('table').src = '/api/graphic_export?id=' + encodeURIComponent(state.detail.object_id) + '&format=html';
    }
    if (view === 'table') highlightTableCell();
  }

  function highlightTableCell() {
    const content = el('table').contentDocument;
    if (!content || !state.unit || state.view !== 'table') return;
    for (const cell of content.querySelectorAll('[data-cell-id]')) cell.style.outline = '';
    const selected = content.querySelector('[data-cell-id="' + CSS.escape(state.unit.id) + '"]');
    if (selected) {
      selected.style.outline = '2px solid #b8821e';
      selected.scrollIntoView({block:'nearest', inline:'nearest'});
    }
  }

  function renderSuggestions() {
    const detail = state.detail;
    const suggestions = Array.isArray(detail.suggestions) ? detail.suggestions : [];
    el('proposal-section').hidden = !suggestions.length;
    el('proposal-heading').textContent = detail.origin === 'ai' ? 'AI建议 · 人工确认' : '系统核对结果';
    el('suggestions').replaceChildren();
    const evidence = detail.snapshot?.[0];
    if (detail.origin === 'ai' && evidence?.model) {
      let description = '模型 ' + evidence.model;
      if (Number.isFinite(evidence.sampled_cells) && Number.isFinite(evidence.total_cells)) {
        description += ` · 本次覆盖 ${evidence.sampled_cells} / ${evidence.total_cells} 个单元格`;
      }
      el('suggestions').append(node('p', 'rw-hint', description));
    }
    const currentRevision = detail.object_revision ?? detail.page_revision;
    if (detail.origin === 'ai' && Number.isFinite(detail.suggestion_revision) && detail.suggestion_revision !== currentRevision) {
      el('suggestions').append(node('p', 'rw-warning', `建议基于修订 ${detail.suggestion_revision}，当前为修订 ${currentRevision}，请核对更新后的来源。`));
    }
    for (const [index, item] of suggestions.entries()) {
      const sourceId = item.source_id || item.cell_id || item.cell_ids?.[0];
      const unit = detail.units.find(value => value.id === sourceId);
      const card = node('article', 'rw-proposal');
      if (Array.isArray(item.xywh)) card.append(node('p', 'rw-meta', item.source === 'inferred_number'
        ? '1 号线稿 · 版面反推，待核对' : item.figure_label
        ? `图下 ${item.figure_label} · ${item.artifact_no || '标本号待核对'} · ${item.views.length} 个视图`
        : item.source === 'printed_number'
          ? `${item.number} 号线稿 · 编号补检`
          : `候选 ${index + 1} · 图下编号待核对`));
      card.append(node('p', '', item.reason || item.message || SUGGESTION_LABELS[item.suggestion || item.kind]
        || item.suggestion || item.kind || item.code || '来源待核对'));
      if (item.quote !== undefined) card.append(node('p', 'rw-proposal-quote', item.quote || '空白来源'));
      if (item.caption) card.append(node('p', 'rw-proposal-quote', item.caption));
      if (typeof item.replacement === 'string') card.append(node('p', 'rw-proposal-change', item.replacement || '建议清空该处文字'));
      const controls = node('div', 'rw-proposal-actions');
      if (unit) {
        const locate = node('button', '', '定位来源');
        locate.onclick = () => { if (chooseUnit(unit.id)) { showSourceView('page'); locateUnit(); } };
        controls.append(locate);
      }
      if (unit && typeof item.replacement === 'string') {
        const adopt = node('button', '', '载入建议');
        adopt.disabled = !pending() || !detail.source_available;
        adopt.onclick = run(() => {
          if (!chooseUnit(unit.id)) return;
          const start = item.char_start ?? 0;
          const end = item.char_end ?? unit.text.length;
          if (unit.text.slice(start, end) !== item.quote) throw Error('该建议的来源文字已有更新，请重新核对。');
          el('correction').value = unit.text.slice(0, start) + item.replacement + unit.text.slice(end);
          el('correction').focus();
          feedback('建议已载入更正栏，请核对原图后保存。');
        });
        controls.append(adopt);
      }
      if (Number.isFinite(item.confidence)) controls.append(node('span', '', '模型置信度 ' + Math.round(item.confidence * 100) + '%'));
      if (controls.children.length) card.append(controls);
      el('suggestions').append(card);
    }
  }

  function updateActions() {
    const special = state.detail?.special_action?.type === 'attribute';
    el('approve').disabled = !pending() || state.saving || special;
    el('reject').disabled = !pending() || state.saving || special;
    el('next-task').disabled = !state.items.length;
  }

  async function resolve(status) {
    if (!pending() || state.saving) return;
    const actor = el('actor').value.trim(), note = el('note').value.trim();
    if (!actor) { el('actor').focus(); throw Error('请填写审校人。'); }
    if (!note) { el('note').focus(); throw Error('请填写原图依据与说明。'); }
    const detail = state.detail;
    const verdict = isIdentifier() ? el('verdict').value : null;
    if (isIdentifier() && !verdict) { el('verdict').focus(); throw Error('请选择复审结论。'); }
    const body = {task_id:detail.id, token:detail.token, actor, note, status,
      expected_revision:detail.page_revision, expected_object_revision:detail.object_revision};
    if (verdict) body.verdict = verdict;
    if (status === 'approved' && state.unit && el('correction').value !== state.unit.text) {
      body.source_id = state.unit.id; body.text = el('correction').value;
    }
    state.saving = true; updateActions(); feedback('正在保存');
    try {
      const saved = await post('/api/review_workbench/resolve', body);
      try { localStorage.setItem('archaeology-review-actor', actor); } catch {}
      await selectTask(detail.id, {force:true});
      await loadQueue({selectFirst:false});
      if (verdict) feedback(verdict === 'insufficient' ? '已记录，事项仍保留在复审中。' : '判断已保存，原档案未合并。');
      else feedback(saved.export_errors?.length ? '审校已保存，导出同步待处理。' : status === 'approved' ? '已保存并通过，修订记录已更新。' : '已记录本次排除意见。', Boolean(saved.export_errors?.length));
    } finally { state.saving = false; updateActions(); }
  }

  function locateUnit() {
    if (!state.unit || !state.detail) return;
    const page = state.detail.pages.find(item => item.id === state.unit.canvas_id);
    if (!page) return;
    showPage(page.id);
    const box = state.unit.bbox;
    el('viewport').scrollTop = Math.max(0, (box[1] + box[3]) / 2 / page.height * el('sheet').clientHeight - el('viewport').clientHeight / 2);
    el('viewport').scrollLeft = Math.max(0, (box[0] + box[2]) / 2 / page.width * el('sheet').clientWidth - el('viewport').clientWidth / 2);
  }

  async function loadConfiguration() {
    state.configuration = await request('/api/ocr_review');
    el('provider').textContent = state.configuration.configured
      ? state.configuration.reviewer?.input_mode === 'text' ? 'OCR复审 · 文字模式' : 'OCR复审 · 原图模式'
      : 'OCR复审待配置';
    el('provider').classList.toggle('ready', state.configuration.configured);
    renderAI();
  }

  function renderAI() {
    if (!state.detail) return;
    const scope = context();
    const job = state.job;
    const busy = job && ['queued','running'].includes(job.status);
    el('run-ai').disabled = !state.configuration?.configured || !scope || !state.detail.source_available || !state.detail.units.length || busy;
    el('run-ai').textContent = busy ? '复审中' : job && ['failed','interrupted'].includes(job.status) ? '重试AI复审' : '发起AI复审';
    el('ai-progress').hidden = !busy;
    el('view-ai').hidden = !job?.result?.review_tasks?.length;
    if (!state.configuration?.configured) {
      el('ai-message').textContent = '填写复审模型服务地址和模型名后，可在此发起AI复审。';
    } else if (job) {
      const label = {queued:'排队中', running:'正在复审', complete:'复审完成', failed:'复审失败', interrupted:'复审已中断', stale:'来源版本已更新'}[job.status] || job.status;
      el('ai-message').textContent = `${label} · ${job.completed_batches || 0}/${job.total_batches || 0} 批`
        + (job.result ? ` · ${job.result.issues.length} 项建议` : '') + (job.error ? '\n' + job.error : '');
      el('ai-progress').max = Math.max(1, job.total_batches || 1);
      el('ai-progress').value = job.completed_batches || 0;
    } else {
      const mode = state.configuration.reviewer?.input_mode === 'vision' ? '原图与OCR文字' : '文字一致性';
      el('ai-message').textContent = `${scope?.target_type === 'graphic_object' ? '复审整张表格' : '复审当前页正文'} · ${mode} · 建议进入待审队列`;
    }
  }

  async function loadLatestJob() {
    const scope = context(), key = contextKey();
    if (!scope) { renderAI(); return; }
    const jobs = await request('/api/ocr_review?' + new URLSearchParams({target_type:scope.target_type, target_id:scope.target_id}));
    if (key !== contextKey()) return;
    if (jobs.length) await pollJob(jobs[0].id, key);
    else renderAI();
  }

  async function pollJob(identifier, key) {
    clearTimeout(state.timer);
    const job = await request('/api/ocr_review?id=' + encodeURIComponent(identifier));
    if (key !== contextKey()) return;
    const justCompleted = job.status === 'complete' && state.job?.status !== 'complete';
    state.job = job; renderAI();
    if (justCompleted) await loadQueue({selectFirst:false});
    if (state.active && ['queued','running'].includes(job.status)) {
      state.timer = setTimeout(() => pollJob(identifier, key).catch(error => feedback(error.message, true)), 2000);
    }
  }

  async function startAI() {
    const scope = context(), key = contextKey();
    if (!scope) return;
    await loadConfiguration();
    if (!state.configuration.configured) throw Error('请先填写AI复审服务配置。');
    el('run-ai').disabled = true;
    try {
      const job = await post('/api/ocr_review', scope);
      if (key === contextKey()) { state.job = job; renderAI(); await pollJob(job.id, key); }
    } catch (error) { renderAI(); throw error; }
  }

  function showSettings() {
    const dialog = node('dialog', 'rw-dialog');
    dialog.append(node('h3', '', 'AI复审接入配置'), node('p', 'rw-description', '在本机外部配置中填写复审模型服务。提交新任务时读取配置。'));
    dialog.append(node('p', 'rw-meta', '~/.config/archaeology-digitization/.env'));
    const value = state.configuration?.reviewer;
    const template = node('textarea'); template.readOnly = true; template.setAttribute('aria-label', 'AI复审配置模板');
    template.value = `OCR_REVIEW_BASE_URL=${value?.endpoint || 'http://127.0.0.1:18083/v1'}\nOCR_REVIEW_MODEL=${value?.model || 'your-review-model'}\nOCR_REVIEW_API_KEY=\nOCR_REVIEW_INPUT_MODE=${value?.input_mode || 'vision'}\nOCR_REVIEW_RESPONSE_FORMAT=${value?.format || 'json_schema'}`;
    dialog.append(template, node('p', 'rw-hint', '原图模式需要支持图像输入的模型，文字模式使用 text。密钥保存在本机配置中。'));
    const actions = node('div', 'rw-dialog-actions');
    const refresh = node('button', 'primary', '检查配置');
    refresh.onclick = async () => { try { await loadConfiguration(); dialog.close(); } catch (error) { feedback(error.message, true); } };
    const close = node('button', '', '关闭'); close.onclick = () => dialog.close();
    actions.append(close, refresh); dialog.append(actions);
    dialog.addEventListener('close', () => dialog.remove()); document.body.append(dialog); dialog.showModal();
  }

  async function showProviderSettings() {
    const config = await request('/api/review_provider');
    const dialog = node('dialog', 'rw-dialog rw-provider-dialog');
    dialog.setAttribute('aria-label', '文献复核 API 配置');
    dialog.append(node('h3', '', '文献复核 API 配置'));
    const field = (label, control) => {
      const wrapper = node('label', '', label);
      wrapper.append(control);
      dialog.append(wrapper);
      return control;
    };
    const mode = field('抽样复核模式', node('select'));
    const modes = {local_only:'仅本地', hybrid:'本地初审 → 服务商复核疑难项', provider_only:'仅服务商'};
    Object.entries(modes).forEach(([id, name]) => mode.append(new Option(name, id)));
    const base = field('OpenAI 兼容 API 地址', node('input'));
    base.type = 'url'; base.spellcheck = false;
    const model = field('模型名', node('input'));
    model.spellcheck = false;
    const models = node('datalist'); models.id = 'rw-provider-model-options';
    model.setAttribute('list', models.id); dialog.append(models);
    const key = field('API Key', node('input'));
    key.type = 'password'; key.autocomplete = 'off';
    const keyStatus = node('p', 'rw-hint');
    dialog.append(keyStatus);
    const format = field('返回格式', node('select'));
    format.append(new Option('JSON 对象', 'json_object'), new Option('JSON Schema', 'json_schema'));
    const max = field('每轮服务商调用上限', node('input'));
    max.type = 'number'; max.min = 1; max.max = 12; max.step = 1;
    const actions = node('div', 'rw-dialog-actions');
    const saveButton = node('button', 'primary', '保存配置');
    const testButton = node('button', '', '读取模型列表');
    const smokeButton = node('button', '', '测试合成样本');
    const clearButton = node('button', '', '清除密钥');
    actions.append(saveButton, testButton, smokeButton, clearButton); dialog.append(actions);
    const message = node('p', 'rw-ai-message');
    message.setAttribute('role', 'status'); dialog.append(message);
    dialog.append(node('h4', '', '抽样复核'));
    const report = field('报告', node('select'));
    state.docs.forEach(item => report.append(new Option(item.short_title || item.title, item.id)));
    report.value = el('document').value === 'all' ? state.detail?.manifest_id || state.docs[0]?.id || '' : el('document').value;
    const consent = node('label', 'rw-provider-consent');
    const allow = node('input'); allow.type = 'checkbox';
    consent.append(allow, '允许将本轮待复核文字摘录发送至所配置的 API');
    dialog.append(consent);
    const runActions = node('div', 'rw-dialog-actions');
    const start = node('button', 'primary', '运行一轮');
    const close = node('button', '', '关闭'); close.onclick = () => dialog.close();
    runActions.append(close, start); dialog.append(runActions);
    const samples = node('div', 'rw-provider-results'); samples.setAttribute('aria-live', 'polite');
    dialog.append(samples);
    const reportStatus = {completed:'抽样复核完成', partial:'抽样复核部分完成', failed:'抽样复核失败',
      interrupted:'运行已中断', stale:'运行期间来源已更新，请重新抽样'};
    const families = {toc:'目录标题', ocr:'文字', figure:'图注', attributes:'器物属性', table:'表格'};
    const decisionName = {supported:'证据支持', verify_source:'待人工核对', insufficient:'证据不足', excluded:'建议排除目录候选'};
    const handles = [saveButton, testButton, smokeButton, clearButton, start];
    let busy = false;
    function controls() {
      handles.forEach(item => { item.disabled = busy; });
      start.disabled ||= !report.value || state.documentRun?.status === 'running';
      consent.hidden = mode.value === 'local_only';
    }
    function apply(values) {
      mode.value = values.mode; base.value = values.base_url; model.value = values.model;
      format.value = values.format; max.value = values.max_calls;
      keyStatus.textContent = values.has_key ? '当前会话已载入密钥，重启后需重新输入。' : '密钥仅保存在当前服务进程。';
      key.value = '';
      controls();
    }
    function configuration() {
      for (const input of [base, model, max]) {
        input.required = true;
        if (!input.reportValidity()) throw Error('请检查地址、模型和调用上限。');
      }
      return {mode:mode.value, base_url:base.value, model:model.value, api_key:key.value,
        format:format.value, max_calls:Number(max.value)};
    }
    const action = callback => async () => {
      busy = true; controls();
      try { await callback(); }
      catch (error) { message.textContent = error.message; }
      finally { busy = false; controls(); }
    };
    async function save() { apply(await post('/api/review_provider', configuration())); }
    saveButton.onclick = action(async () => { await save(); message.textContent = '配置已保存。'; });
    clearButton.onclick = action(async () => {
      apply(await post('/api/review_provider', {clear_key:true})); message.textContent = '已清除当前密钥。';
    });
    testButton.onclick = action(async () => {
      await save(); message.textContent = '正在读取模型列表…';
      const result = await post('/api/review_provider/test', {});
      models.replaceChildren(...(result.models || []).map(id => new Option(id)));
      message.textContent = result.models?.length ? result.models.join('、') : result.message;
    });
    smokeButton.onclick = action(async () => {
      await save(); message.textContent = '正在提交固定合成样本…';
      message.textContent = (await post('/api/review_provider/test', {completion:true})).message;
    });
    function render(result) {
      samples.replaceChildren();
      if (!result) return;
      if (result.status === 'running') {
        samples.append(node('p', 'rw-meta', '正在抽样复核…')); return;
      }
      samples.append(node('p', 'rw-meta', `${reportStatus[result.status] || result.status} · ${result.items?.length || 0} 项 · 服务商调用 ${result.provider_calls} 次`));
      if (result.coverage) {
        samples.append(node('p', 'rw-hint', '抽中 / 候选 · ' + Object.entries(result.coverage)
          .map(([key, count]) => `${families[key]} ${count.selected}/${count.eligible}`).join('，') + ' · 待人工验收'));
      }
      for (const error of result.errors || []) samples.append(node('p', 'rw-warning', error.message));
      for (const item of result.items || []) {
        const detail = node('details', 'rw-evidence'), source = item.source;
        detail.append(node('summary', '', `物理页 ${source.scan_index} · ${families[source.family]} · ${decisionName[item.suggestion?.decision] || '待核对'}`));
        detail.append(node('pre', '', source.quote));
        if (source.normalized) detail.append(node('p', 'rw-hint', '规范化 OCR · ' + source.normalized));
        for (const [name, label] of Object.entries({local:'本地', provider:'服务商', rule:'规则'})) {
          const opinion = item[name];
          if (opinion || item[name + '_error']) detail.append(node('p', 'rw-meta',
            `${label} · ${opinion ? decisionName[opinion.decision] + ' · ' + opinion.reason : item[name + '_error']}`));
        }
        const reader = node('button', '', '打开原页');
        reader.onclick = run(async () => { dialog.close(); await openReader(result.manifest_id, source.canvas_id, source.scan_index); });
        detail.append(reader); samples.append(detail);
      }
    }
    let timer;
    let viewVersion = 0;
    async function poll(id) {
      if (!dialog.open) return;
      const version = viewVersion;
      try {
        const result = await request('/api/document_review?id=' + encodeURIComponent(id));
        if (version !== viewVersion || !dialog.open) return;
        state.documentRun = result;
        render(result); controls();
        if (result.status === 'running') timer = setTimeout(() => poll(id), 1500);
      } catch (error) {
        if (version !== viewVersion || !dialog.open) return;
        message.textContent = error.message;
        timer = setTimeout(() => poll(id), 4000);
      }
    }
    async function loadRecent() {
      clearTimeout(timer);
      const version = ++viewVersion;
      const result = report.value ? await request('/api/document_review?manifest_id=' + encodeURIComponent(report.value)) : null;
      if (version !== viewVersion || !dialog.open) return;
      state.documentRun = result;
      render(result); controls();
      if (result?.status === 'running') await poll(result.id);
    }
    start.onclick = action(async () => {
      if (mode.value !== 'local_only' && !allow.checked) throw Error('请确认允许发送本轮文字摘录。');
      await save();
      clearTimeout(timer); ++viewVersion;
      state.documentRun = await post('/api/document_review', {manifest_id:report.value, allow_provider:allow.checked});
      allow.checked = false; message.textContent = '';
      render(state.documentRun); await poll(state.documentRun.id);
    });
    mode.onchange = () => { allow.checked = false; controls(); };
    base.oninput = () => { allow.checked = false; };
    report.onchange = action(async () => { allow.checked = false; await loadRecent(); });
    apply(config);
    dialog.addEventListener('close', () => { clearTimeout(timer); dialog.remove(); });
    document.body.append(dialog); dialog.showModal();
    try { await loadRecent(); } catch (error) { message.textContent = error.message; }
  }

  async function createManual() {
    if (!discardDraft()) return;
    const dialog = node('dialog', 'rw-dialog');
    dialog.append(node('h3', '', '新增人工复审'));
    const field = (label, control) => { const wrapper = node('label', '', label); wrapper.append(control); dialog.append(wrapper); return control; };
    const report = field('选择报告', node('select'));
    state.docs.forEach(item => report.append(new Option(item.short_title || item.title, item.id)));
    report.value = state.detail?.manifest_id || (el('document').value !== 'all' ? el('document').value : state.docs[0]?.id || '');
    const number = field('物理页', node('input')); number.type = 'number'; number.min = 1; number.value = state.detail?.scan_index || 1;
    const kind = field('复审对象', node('select')); kind.append(new Option('本页正文', 'canvas'), new Option('本页表格', 'graphic_object'));
    const table = field('表格', node('select')); table.parentElement.hidden = true;
    const message = node('p', 'rw-hint'); dialog.append(message);
    let pages = [], loadVersion = 0, tableVersion = 0;
    async function populatePages() {
      const version = ++loadVersion;
      pages = []; table.replaceChildren();
      const loaded = await request('/api/pages?manifest=' + encodeURIComponent(report.value));
      if (version !== loadVersion) return;
      pages = loaded;
      number.max = pages.length || 1;
      if (Number(number.value) > pages.length) number.value = 1;
      message.textContent = `共 ${pages.length} 页，按PDF物理页选择来源。`;
      await populateTables();
    }
    async function populateTables() {
      const version = ++tableVersion;
      table.parentElement.hidden = kind.value !== 'graphic_object';
      if (kind.value !== 'graphic_object') return;
      const page = pages.find(item => item.scan_index === Number(number.value));
      table.replaceChildren();
      if (!page) return;
      const bundle = await request('/api/page?id=' + encodeURIComponent(page.id));
      if (version !== tableVersion) return;
      const tables = (bundle.graphics || []).filter(item => item.category === 'table' && item.status !== 'rejected');
      tables.forEach(item => table.append(new Option(item.title || item.label || '表格', item.id)));
      if (!tables.length) table.append(new Option('当前页没有表格候选', ''));
    }
    report.onchange = run(populatePages); kind.onchange = run(populateTables); number.onchange = run(populateTables);
    const actions = node('div', 'rw-dialog-actions');
    const cancel = node('button', '', '取消'); cancel.onclick = () => dialog.close();
    const create = node('button', 'primary', '开始人工复审');
    create.onclick = async () => {
      create.disabled = true;
      try {
        const page = pages.find(item => item.scan_index === Number(number.value));
        const target = kind.value === 'canvas' ? page?.id : table.value;
        if (!target) throw Error('请选择有效的来源页或表格。');
        const task = await post('/api/review_workbench/create', {target_type:kind.value, target_id:target});
        el('document').value = report.value; el('scope').value = 'ocr'; el('origin').value = 'all'; el('status').value = 'pending'; el('query').value = ''; state.offset = 0;
        dialog.close(); await loadQueue({selectFirst:false}); await selectTask(task.id, {force:true});
      } catch (error) { message.textContent = error.message; }
      finally { create.disabled = false; }
    };
    actions.append(cancel, create); dialog.append(actions);
    dialog.addEventListener('close', () => dialog.remove()); document.body.append(dialog); dialog.showModal();
    try { await populatePages(); } catch (error) { message.textContent = error.message; }
  }

  for (const name of ['document','scope','status','origin']) el(name).onchange = run(async () => {
    if (!discardDraft()) { el(name).value = state.appliedFilters[name]; return; }
    state.offset = 0; await loadQueue({keepSelection:false});
  });
  el('query').onkeydown = run(async event => { if (event.key === 'Enter' && discardDraft()) { state.offset = 0; await loadQueue({keepSelection:false}); } });
  el('refresh').onclick = run(async () => {
    if (!discardDraft()) return;
    await loadConfiguration(); await loadQueue({selectFirst:!state.detail});
    if (state.detail) await selectTask(state.detail.id, {force:true});
  });
  el('prev').onclick = run(async () => { if (discardDraft()) { state.offset = Math.max(0, state.offset - state.limit); await loadQueue({keepSelection:false}); } });
  el('next').onclick = run(async () => { if (discardDraft()) { state.offset += state.limit; await loadQueue({keepSelection:false}); } });
  el('next-task').onclick = run(async () => {
    const index = state.items.findIndex(item => item.id === state.detail?.id);
    const next = state.items[index + 1];
    if (next) await selectTask(next.id);
    else if (state.offset + state.limit < state.total && discardDraft()) { state.offset += state.limit; await loadQueue({keepSelection:false}); }
  });
  el('unit').onchange = () => chooseUnit(el('unit').value);
  el('page').onchange = () => { showSourceView('page'); showPage(el('page').value); };
  el('page-tab').onclick = () => showSourceView('page'); el('table-tab').onclick = () => showSourceView('table');
  for (const [name, delta] of [['zoom-in',25],['zoom-out',-25]]) el(name).onclick = () => { state.zoom = Math.max(50, Math.min(300, state.zoom + delta)); showPage(state.imagePage); };
  el('locate').onclick = () => { showSourceView('page'); locateUnit(); };
  el('table').onload = () => {
    for (const item of el('table').contentDocument?.querySelectorAll('[data-cell-id]') || []) {
      item.style.cursor = 'pointer'; item.onclick = () => chooseUnit(item.dataset.cellId);
    }
    highlightTableCell();
  };
  el('image').onerror = () => feedback('来源原图加载失败，可刷新来源或检查页图文件。', true);
  el('approve').onclick = run(() => resolve('approved')); el('reject').onclick = run(() => resolve('rejected'));
  el('run-ai').onclick = run(startAI); el('settings').onclick = showSettings;
  el('provider-settings').onclick = run(showProviderSettings); el('create').onclick = run(createManual);
  el('reader').onclick = run(async () => {
    const page = state.detail.pages.find(item => item.id === state.imagePage) || state.detail.pages[0];
    if (page) await openReader(page.manifest_id || state.detail.manifest_id, page.id, page.scan_index, {
      taskId:state.detail.id, actor:el('actor').value, note:el('note').value,
      openEditor:!isIdentifier() && state.detail.editor_kind !== 'cell',
    });
  });
  el('advanced').onclick = run(async () => {
    if (state.detail.object_id) await openGraphic(state.detail.object_id, {actor:el('actor').value, note:el('note').value});
    else if (state.detail.special_action?.type === 'attribute') await openAttribute(state.detail.special_action.id, {actor:el('actor').value, note:el('note').value});
    else if (state.detail.special_action?.type === 'grounding') await openGrounding(state.detail.canvas_id, state.detail.snapshot?.[0]);
    else el('reader').click();
  });
  el('view-ai').onclick = run(async () => {
    if (!discardDraft()) return;
    const identifier = state.job?.result?.review_tasks?.[0]?.task_id;
    if (!identifier) return;
    el('origin').value = 'ai'; el('scope').value = 'ocr'; el('status').value = 'pending'; el('query').value = ''; state.offset = 0;
    await loadQueue({selectFirst:false}); await selectTask(identifier, {force:true});
  });
  document.addEventListener('library-review-updated', () => {
    if (!state.active) return;
    const identifier = state.detail?.id;
    const canReload = !dirty() || !state.detail?.editor_kind;
    loadQueue({selectFirst:!state.detail}).then(async () => {
      if (identifier && identifier === state.detail?.id && canReload) await selectTask(identifier, {force:true});
      else if (identifier && !canReload) feedback('关联审校已有更新，请刷新后核对当前更正。', true);
    }).catch(error => feedback(error.message, true));
  });

  el('viewport').addEventListener('wheel', event => {
    if (!event.ctrlKey && !event.metaKey) return;
    event.preventDefault();
    const delta = event.deltaY < 0 ? 15 : -15;
    state.zoom = Math.max(50, Math.min(260, state.zoom + delta));
    el('sheet').style.transition = 'none';
    el('sheet').style.width = state.zoom + '%';
    el('zoom-label').textContent = state.zoom + '%';
  }, { passive: false });

  return {
    async activate() {
      state.active = true;
      if (!state.loaded) {
        if (!state.initialization) state.initialization = (async () => {
          state.docs = documents();
          if (!state.docs.length) state.docs = await request('/api/documents');
          el('document').replaceChildren(new Option('全部报告', 'all'));
          for (const item of state.docs) el('document').append(new Option(item.short_title || item.title, item.id));
          await loadConfiguration(); await loadQueue(); state.loaded = true;
        })().catch(error => { state.initialization = null; throw error; });
        await state.initialization;
      } else {
        const identifier = state.detail?.id;
        await loadConfiguration();
        await loadQueue({selectFirst:!identifier});
        if (identifier && state.detail?.id === identifier) {
          if (!dirty()) await selectTask(identifier, {force:true});
          else {
            const current = await request('/api/review_workbench?id=' + encodeURIComponent(identifier));
            const textDraft = state.unit && el('correction').value !== state.unit.text;
            if (!['pending','in_review'].includes(current.status) && !textDraft) await selectTask(identifier, {force:true});
            else {
              if (current.token !== state.detail.token || current.page_revision !== state.detail.page_revision || current.object_revision !== state.detail.object_revision) feedback('关联来源已有更新，当前草稿待重新核对。', true);
              await loadLatestJob();
            }
          }
        }
      }
    },
    async openTableQueue({ manifestId = 'all', objectId = null, query = '' } = {}) {
      await this.activate();
      if (manifestId && [...el('document').options].some(o => o.value === manifestId)) {
        el('document').value = manifestId;
      } else {
        el('document').value = 'all';
      }
      el('scope').value = 'tables';
      el('origin').value = 'all';
      el('status').value = 'pending';
      el('query').value = query || '';
      state.offset = 0;
      await loadQueue({ keepSelection: false, selectFirst: false });
      const tableMatch = state.items.find(item =>
        (objectId && item.target_id === objectId)
        || ['graphic_object', 'graphic_cell', 'table'].includes(item.target_type)
      );
      if (tableMatch) {
        await selectTask(tableMatch.id, { force: true });
      } else if (state.items.length) {
        await selectTask(state.items[0].id, { force: true });
      } else if (el('status').value === 'pending') {
        el('status').value = 'all';
        await loadQueue({ keepSelection: false, selectFirst: true });
      }
    },
    deactivate() { state.active = false; clearTimeout(state.timer); },
  };
}
