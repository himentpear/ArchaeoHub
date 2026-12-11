const NS = 'http://www.w3.org/2000/svg';
const MEDIA = {line_drawing: '线图', photo: '器物照片'};
const METHODS = {color: '有明显色彩', sparse_neutral_strokes: '浅底低饱和线条',
  catalog: '线图图版与低饱和图像一致', grayscale_and_catalog: '灰阶分布与照片图版一致'};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function svgNode(tag, attributes) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

function field(parent, text, type) {
  const label = element('label', text);
  const control = element(type);
  control.setAttribute('aria-label', text);
  label.append(control);
  parent.append(label);
  return control;
}

function setBox(node, box) {
  ['x', 'y', 'width', 'height'].forEach((key, index) => node.setAttribute(key, box[index]));
}

function asBox(value) {
  const box = Array.isArray(value) ? value : String(value || '').split(',').map(Number);
  return box.length === 4 && box.every(Number.isInteger) && box[2] > 1 && box[3] > 1 ? box : null;
}

function normalizedCode(text) {
  return String(text || '').normalize('NFC').replace(/[∶︰：]/g, ':').replace(/\s+/g, '').toUpperCase();
}

function specimenMatches(record, entry) {
  const codes = entry.artifact_no ? [normalizedCode(entry.artifact_no)]
    : normalizedCode(entry.text).match(/[A-Z0-9\u3400-\u9fff①-⑳Ⅰ-Ⅻ]+:[A-Z0-9.~～—-]+/g) || [];
  return [record.artifact_no, record.original_artifact_no].some(number => codes.includes(normalizedCode(number)));
}

function matchNumber(box, anchors) {
  const [x, y, w, h] = box;
  const eligible = anchors.flatMap(({number, point: [px, py], outline}) => {
    if (outline) {
      const [ox, oy, ow, oh] = outline;
      const overlap = Math.max(0, Math.min(x + w, ox + ow) - Math.max(x, ox))
        * Math.max(0, Math.min(y + h, oy + oh) - Math.max(y, oy));
      return overlap / (w * h + ow * oh - overlap) >= .55 ? [{number, score: .05}] : [];
    }
    const gap = py - (y + h);
    const offset = Math.abs(px - (x + w / 2));
    if (gap < -Math.min(h * .24, 30) || gap > Math.max(20, Math.min(h * .65, 62)) || offset > w * .48 + 5) return [];
    return [{number, score: Math.abs(gap) / Math.max(14, h * .55) + .6 * offset / Math.max(12, w / 2)}];
  }).sort((a, b) => a.score - b.score);
  const best = eligible[0];
  return best && !eligible.some(other => other.number !== best.number && other.score - best.score < .30)
    ? best.number : '';
}

export async function mountArtifactCrop(root, fig, {request, reviewer, onSave, onCompare, onOpenCompare, onOpenArtifact}) {
  const data = await request('/api/artifact_regions?canvas=' + encodeURIComponent(fig.canvas_id));
  if (!root.isConnected) return;
  const page = data.canvas;
  const pageBox = [0, 0, page.width, page.height];
  const scope = asBox(fig.xywh) || asBox(fig.grounding_result?.xywh) || pageBox;
  const imageSource = new URL(fig.image_url || '/', location.origin);
  const figureId = fig.parent_figure_id || (imageSource.pathname === '/api/figure_image' ? imageSource.searchParams.get('id') : null);
  const base = {canvas_id: fig.canvas_id, expected_image_hash: page.image_hash};
  const context = extra => request('/api/artifact_crop_context', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({...base, figure_id: figureId || undefined, ...extra})});
  const records = [...new Map([...data.artifacts, ...(fig.artifact_records || [])].map(item => [item.id, item])).values()];
  const panel = element('section', '', 'artifact-crop');
  const workspace = element('div', '', 'crop-workspace');
  const left = element('div', '', 'crop-surface');
  const sidebar = element('div', '', 'crop-sidebar');
  const tools = element('div', '', 'crop-actions');
  const modeTools = element('div', '', 'crop-mode-tools');
  modeTools.setAttribute('role', 'group');
  modeTools.setAttribute('aria-label', '裁切工具');
  const instructions = element('p', '', 'crop-helper');
  const status = element('p', '', 'crop-status');
  const candidateList = element('div', '', 'crop-candidate-list');
  candidateList.hidden = true;
  candidateList.setAttribute('aria-label', '候选裁片列表');
  status.setAttribute('role', 'status');
  const evidence = element('div', '', 'crop-evidence');
  const tray = element('section', '', 'crop-compare-tray');
  const draftPreview = element('div', '', 'crop-draft-preview');
  const draftImage = element('img'); draftImage.alt = '';
  const draftLabel = element('span');
  const addDraft = element('button', '加入比对');
  const drop = element('div', '拖到这里，打开比对台', 'crop-compare-drop');
  const openCompare = element('button', '打开比对台', 'crop-compare-open');
  const scaleControl = element('div', '正在识别本图比例尺…', 'crop-scale-control');
  addDraft.type = openCompare.type = 'button';
  draftPreview.append(draftImage, draftLabel, addDraft);
  tray.append(draftPreview, drop, openCompare, scaleControl);
  const numberWarning = element('p', '', 'crop-helper');
  numberWarning.setAttribute('role', 'status');
  numberWarning.hidden = true;
  const entryList = element('div', '', 'crop-caption-list');
  const saved = element('div', '', 'crop-saved');
  const multiview = element('section', '', 'crop-multiview');
  multiview.hidden = true;
  multiview.setAttribute('aria-label', '多视图归组建议');
  const multiviewStatus = element('p', '', 'crop-helper');
  multiviewStatus.setAttribute('role', 'status');
  const multiviewCards = element('div', '', 'crop-multiview-cards');
  multiview.append(element('h4', '多视图归组建议'), multiviewStatus, multiviewCards);
  const fields = element('div', '', 'crop-fields');
  const number = field(fields, '图注编号', 'select');
  const artifacts = field(fields, '器物档案', 'select');
  artifacts.append(new Option('选择器物', ''));
  for (const record of records) artifacts.append(new Option(
    (record.artifact_no || record.original_artifact_no) + (record.short_title ? ' · ' + record.short_title : ''), record.id));
  const media = field(fields, '图像类型', 'select');
  media.append(new Option('选择类型', ''), new Option('线图', 'line_drawing'), new Option('器物照片', 'photo'));
  const view = field(fields, '视图名称', 'input'); view.placeholder = '如口沿、正视、底视'; view.maxLength = 128;
  const actor = field(fields, '审校人', 'input'); actor.value = reviewer || ''; actor.maxLength = 128;
  const note = field(fields, '裁切依据', 'input'); note.maxLength = 255;
  const coordinates = field(fields, '裁框坐标', 'input'); coordinates.placeholder = 'x, y, 宽, 高';
  const source = svgNode('svg', {viewBox: scope.join(' '), tabindex: '0', 'aria-label': '图版裁切画布'});
  source.style.aspectRatio = scope[2] + '/' + scope[3];
  const image = svgNode('image', {x: 0, y: 0, width: page.width, height: page.height, href: page.image_url});
  const candidates = svgNode('g', {});
  const markers = svgNode('g', {class: 'crop-markers'});
  const selection = svgNode('g', {visibility: 'hidden'});
  const rect = svgNode('rect', {class: 'crop-selection', 'data-handle': 'move'});
  const handles = ['nw', 'ne', 'sw', 'se'].map(handle => svgNode('circle',
    {class: 'crop-handle', 'data-handle': handle, r: Math.max(4, scope[2] / 125)}));
  selection.append(rect, ...handles);
  source.append(image, candidates, selection, markers);
  left.append(modeTools, tools, instructions, source, status, candidateList);
  sidebar.append(evidence, numberWarning, tray, multiview, fields, saved, entryList);
  workspace.append(left, sidebar);
  panel.append(workspace);
  root.replaceChildren(panel);

  let box = null, selected = null, drag = null, figure = null, entries = [], anchors = [];
  let mode = 'draw';
  let draggingComparison = null;
  let figureScale = null;
  let editVersion = 0, manualNumber = false, manualMedia = false, previousAutoArtifact = '';
  let ai, refine, multiviewButton, groundingBusy = false, saving = false;
  let groundingId = null, groupingBusy = false;
  let regions = data.regions;
  const initialArtifact = (fig.artifact_records || []).length === 1 ? fig.artifact_records[0].id : '';
  artifacts.value = initialArtifact;

  function modeButton(label, path, value) {
    const button = element('button', label);
    button.type = 'button';
    const icon = svgNode('svg', {viewBox:'0 0 24 24', width:16, height:16, 'aria-hidden':'true'});
    icon.append(svgNode('path', {d:path, fill:'none', stroke:'currentColor', 'stroke-width':1.8,
      'stroke-linecap':'round', 'stroke-linejoin':'round'}));
    button.prepend(icon);
    button.onclick = () => setMode(value);
    modeTools.append(button);
    return button;
  }

  const drawMode = modeButton('画框裁切', 'M12 3v5m0 8v5M3 12h5m8 0h5 M12 10v4m-2-2h4', 'draw');
  const selectMode = modeButton('选择／拖拽', 'M5 3l14 10-7 1-3 6z', 'select');
  function setMode(next) {
    mode = next;
    source.dataset.mode = mode;
    drawMode.setAttribute('aria-pressed', String(mode === 'draw'));
    selectMode.setAttribute('aria-pressed', String(mode === 'select'));
    instructions.textContent = mode === 'draw' ? '在图上拖出新的裁框。'
      : '点击候选边框或编号，拖动框内移动裁框，拖动四角调整大小。';
  }
  setMode(mode);

  function showBox(next) {
    box = next;
    syncGroundingButtons();
    selection.setAttribute('visibility', box ? 'visible' : 'hidden');
    coordinates.value = box?.join(', ') || '';
    if (!box) return;
    setBox(rect, box);
    const [x, y, w, h] = box;
    [[x, y], [x + w, y], [x, y + h], [x + w, y + h]].forEach(([cx, cy], index) => {
      handles[index].setAttribute('cx', cx);
      handles[index].setAttribute('cy', cy);
    });
  }

  function showEvidence() {
    const entry = entries.find(item => item.number === number.value);
    evidence.replaceChildren();
    if (entry) {
      evidence.append(element('strong', entry.number + ' 号', 'crop-number-chip'), element('span', entry.text));
      if (anchors.some(mark => mark.number === entry.number && mark.method === 'inferred_first')) {
        evidence.append(element('span', ' 版面反推，待核对', 'crop-inference-label'));
      }
    } else evidence.append(element('span', '选择编号以关联本图图注'));
    for (const button of entryList.querySelectorAll('button')) {
      button.setAttribute('aria-pressed', String(button.value === number.value));
    }
    for (const badge of markers.children) badge.classList.toggle('is-linked', badge.dataset.number === number.value);
    if (entry) {
      const links = element('div', '', 'crop-evidence-links');
      const frames = (entry.source_lines || []).flatMap(line => {
        if (!Array.isArray(line.xywh) || line.xywh.length !== 4 || !line.xywh.every(Number.isFinite)) return [];
        const [x,y,w,h] = line.xywh;
        const left = Math.max(0, Math.floor(x)-6), top = Math.max(0, Math.floor(y)-3);
        const right = Math.min(page.width, Math.ceil(x+w)+6), bottom = Math.min(page.height, Math.ceil(y+h)+3);
        return right>left && bottom>top ? [[left,top,right-left,bottom-top]] : [];
      });
      const caption = element('button', frames.length ? '查看原页图注' : '定位第 ' + entry.number + ' 条图注');
      caption.type = 'button';
      if (frames.length) {
        const original = element('div', '', 'crop-caption-source');
        original.hidden = true;
        caption.setAttribute('aria-expanded', 'false');
        caption.onclick = () => {
          original.hidden = !original.hidden;
          caption.setAttribute('aria-expanded', String(!original.hidden));
          if (original.hidden || original.childElementCount) return;
          for (const [index, frame] of frames.entries()) {
            const row = element('img');
            row.alt = '原页图注第 ' + (index + 1) + ' 段';
            row.src = page.image_url.replace('/full/max/', '/' + frame.join(',') + '/max/');
            original.append(row);
          }
        };
        links.append(caption, original);
      } else {
        caption.onclick = () => {
          const item = [...entryList.querySelectorAll('button')].find(button => button.value === entry.number);
          item?.scrollIntoView({block:'nearest'});
          item?.focus({preventScroll:true});
        };
        links.append(caption);
      }
      const matches = records.filter(record => specimenMatches(record, entry));
      if (matches.length === 1) {
        const match = matches[0];
        const artifact = element('button', '器物档案 ' + (match.artifact_no || match.original_artifact_no));
        artifact.type = 'button';
        artifact.onclick = () => onOpenArtifact(match.id).catch(error => { status.textContent = error.message; });
        links.append(artifact);
      }
      evidence.append(links);
    }
    refreshDraftPreview();
  }

  function selectNumber(value, inferArtifact = true) {
    number.value = value;
    const entry = entries.find(item => item.number === value);
    if (inferArtifact && !selected) {
      const matches = entry ? records.filter(record => specimenMatches(record, entry)) : [];
      if (matches.length === 1) {
        artifacts.value = matches[0].id;
        previousAutoArtifact = matches[0].id;
      } else if (artifacts.value === previousAutoArtifact) {
        artifacts.value = initialArtifact;
        previousAutoArtifact = '';
      }
    }
    showEvidence();
  }

  number.onchange = () => { manualNumber = true; selectNumber(number.value); suggestNumber(); };
  media.onchange = () => { manualMedia = true; media.title = ''; };

  function suggestNumber() {
    const detected = box ? matchNumber(box, anchors) : '';
    if (!manualNumber && box) selectNumber(detected);
    const conflict = Boolean(manualNumber && detected && number.value && detected !== number.value);
    numberWarning.hidden = !conflict;
    numberWarning.textContent = conflict ? '当前裁框附近是 ' + detected + ' 号，已选 ' + number.value + ' 号，请核对。' : '';
  }

  async function inspect() {
    const version = ++editVersion;
    suggestNumber();
    refreshDraftPreview();
    if (!box || box[2] < 2 || box[3] < 2) return;
    try {
      const result = await context({xywh: box});
      if (!root.isConnected || editVersion !== version || manualMedia) return;
      media.value = result.media.type || '';
      media.title = METHODS[result.media.method] || '无法确定，请选择图像类型';
      status.textContent = result.media.type ? '图像建议：' + MEDIA[result.media.type] + ' · ' + media.title
        : '图像类型待确认，请手动选择。';
    } catch (error) {
      if (root.isConnected && editVersion === version) status.textContent = error.message;
    }
  }

  function startDraft(next = null) {
    selected = null;
    manualMedia = false;
    manualNumber = false;
    view.value = '';
    media.value = '';
    note.value = '';
    artifacts.disabled = false;
    artifacts.value = initialArtifact;
    previousAutoArtifact = '';
    selectNumber('');
    status.textContent = '';
    showBox(next);
    renderSaved();
    inspect();
  }

  function restore(region) {
    setMode('select');
    selected = region;
    manualMedia = true;
    manualNumber = Boolean(region.caption_link);
    ++editVersion;
    artifacts.value = region.artifact_id;
    artifacts.disabled = true;
    view.value = region.view_label;
    media.value = region.media_type;
    media.title = '';
    note.value = '';
    selectNumber(region.caption_link?.figure_id === figure ? region.caption_link.number : '', false);
    showBox(region.xywh);
    renderSaved();
    suggestNumber();
    refreshDraftPreview();
  }

  function visibleRegion(region) {
    const [x, y, w, h] = region.xywh;
    return x < scope[0] + scope[2] && x + w > scope[0] && y < scope[1] + scope[3] && y + h > scope[1];
  }

  function regionComparison(region, label) {
    return {...fig, id: region.id, image_url: region.image_url,
      parent_figure_id: region.caption_link?.figure_id || figure,
      xywh: region.xywh.join(','), title: label, caption: region.caption_link?.text || fig.caption};
  }

  function addCropComparison(item) {
    if (figureScale && (!item.parent_figure_id || item.parent_figure_id === figure)) {
      onCompare({...item, figure_scale: figureScale});
    } else onCompare(item);
  }

  function renderScale(result) {
    figureScale = result.figure_scale || null;
    scaleControl.textContent = figureScale ? '本图已校准：' + figureScale.label
      : result.scale_warning || '未核实本图比例尺';
  }

  function draftComparison() {
    const current = asBox(box);
    if (!current || current[0] < 0 || current[1] < 0
        || current[0] + current[2] > page.width || current[1] + current[3] > page.height) return null;
    const entry = entries.find(item => item.number === number.value);
    const title = entry ? entry.number + ' 号 · ' + entry.text : view.value.trim() || '当前裁片';
    if (selected?.status === 'approved' && selected.xywh.join(',') === current.join(',')) {
      return regionComparison(selected, title);
    }
    const xywh = current.join(',');
    return {...fig, id: 'crop-preview:' + page.id + ':' + page.image_hash + ':' + xywh,
      canvas_id: page.id, manifest_id: page.manifest_id, scan_index: page.scan_index, parent_figure_id: figure,
      image_url: page.image_url.replace('/full/max/', '/' + xywh + '/max/'),
      title, caption: entry?.text || fig.caption, xywh};
  }

  function refreshDraftPreview() {
    const item = draftComparison();
    draftPreview.draggable = Boolean(item);
    addDraft.disabled = !item;
    draftImage.hidden = !item;
    if (item && draftImage.getAttribute('src') !== item.image_url) draftImage.src = item.image_url;
    draftLabel.textContent = item?.title || '选中或画出裁框后，可直接拖入比对台。';
  }

  function beginComparisonDrag(event, item, regionId) {
    if (!item) { event.preventDefault(); return; }
    draggingComparison = item;
    event.dataTransfer.setData('application/x-artifact-comparison', item.id);
    if (regionId) event.dataTransfer.setData('application/x-artifact-crop', regionId);
    event.dataTransfer.setData('text/plain', item.title);
    event.dataTransfer.effectAllowed = regionId ? 'copyMove' : 'copy';
    tray.classList.add('drag-ready');
  }

  function endComparisonDrag() {
    draggingComparison = null;
    tray.classList.remove('drag-ready');
    drop.classList.remove('drag-over');
  }

  draftImage.draggable = false;
  draftPreview.ondragstart = event => beginComparisonDrag(event, draftComparison());
  draftPreview.ondragend = endComparisonDrag;
  view.oninput = refreshDraftPreview;
  addDraft.onclick = () => { const item = draftComparison(); if (item) addCropComparison(item); };
  openCompare.onclick = onOpenCompare;
  drop.ondragover = event => {
    if (!draggingComparison || !event.dataTransfer.types.includes('application/x-artifact-comparison')) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    drop.classList.add('drag-over');
  };
  drop.ondragleave = () => drop.classList.remove('drag-over');
  drop.ondrop = event => {
    if (!draggingComparison || event.dataTransfer.getData('application/x-artifact-comparison') !== draggingComparison.id) return;
    event.preventDefault();
    addCropComparison(draggingComparison);
    endComparisonDrag();
    onOpenCompare();
  };

  function renderSaved() {
    saved.replaceChildren(element('h4', '已保存的裁片'));
    const visible = regions.filter(visibleRegion);
    for (const region of visible) {
      const label = region.caption_link ? region.caption_link.number + ' · ' + region.caption_link.text
        : region.view_label || records.find(item => item.id === region.artifact_id)?.artifact_no || '器物裁片';
      const row = element('div', '', 'crop-saved-item');
      const button = element('button', label + (region.status === 'rejected' ? '（已撤回）' : ''));
      button.type = 'button';
      button.setAttribute('aria-pressed', String(selected?.id === region.id));
      button.onclick = () => restore(region);
      if (region.status === 'approved') {
        const preview = element('img'); preview.src = region.image_url; preview.alt = ''; preview.loading = 'lazy'; preview.draggable = false;
        button.prepend(preview);
        button.draggable = true;
        button.ondragstart = event => beginComparisonDrag(event, regionComparison(region, label), region.id);
        button.ondragend = endComparisonDrag;
        const compare = element('button', '加入比对');
        compare.type = 'button';
        compare.onclick = () => addCropComparison(regionComparison(region, label));
        row.append(button, compare);
      } else row.append(button);
      saved.append(row);
    }
  }

  function renderContext(result) {
    figure = result.figure_id;
    entries = result.entries;
    anchors = result.anchors;
    number.replaceChildren(new Option('未选编号', ''));
    entryList.replaceChildren();
    markers.replaceChildren();
    if (entries.length) entryList.append(element('h4', '本图编号与图注'));
    for (const entry of entries) {
      number.append(new Option(entry.number + ' · ' + entry.text, entry.number));
      const button = element('button', entry.number + ' · ' + entry.text);
      button.type = 'button'; button.value = entry.number;
      button.onclick = () => { manualNumber = true; selectNumber(entry.number); suggestNumber(); };
      entryList.append(button);
    }
    for (const marker of anchors) {
      const [x, y] = marker.point;
      const radius = Math.max(14, scope[2] / 47);
      const cx = Math.max(scope[0] + radius, Math.min(scope[0] + scope[2] - radius, x));
      const cy = Math.max(scope[1] + radius, Math.min(scope[1] + scope[3] - radius, y));
      const inferred = marker.method === 'inferred_first';
      const ring = svgNode('g', {'data-number': marker.number, role: 'button', tabindex: '0',
        class: inferred ? 'crop-inferred-marker' : '',
        'aria-label': '查看图注 ' + marker.number + (inferred ? '（版面反推）' : '')});
      ring.append(svgNode('circle', {cx, cy, r:radius, class:'crop-number-hit'}), svgNode('circle', {cx, cy, r:radius}));
      const text = svgNode('text', {x:cx, y:cy, 'font-size':radius * 1.05, 'text-anchor':'middle', 'dominant-baseline':'central'});
      text.textContent = marker.number + (inferred ? '?' : '');
      ring.append(text);
      ring.onclick = () => { manualNumber = true; selectNumber(marker.number); suggestNumber(); };
      ring.onkeydown = event => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); ring.onclick(); }
      };
      markers.append(ring);
    }
    if (selected?.caption_link?.figure_id === figure) selectNumber(selected.caption_link.number, false);
    suggestNumber();
    showEvidence();
    if (result.number_warning) status.textContent = result.number_warning;
    renderScale(result);
  }

  function point(event) {
    const local = new DOMPoint(event.clientX, event.clientY).matrixTransform(source.getScreenCTM().inverse());
    const [x, y, w, h] = scope;
    return [Math.round(Math.max(x, Math.min(x + w, local.x))), Math.round(Math.max(y, Math.min(y + h, local.y)))];
  }

  function moveBox(rectangle, dx, dy) {
    const [x, y, w, h] = rectangle;
    const minX = Math.min(scope[0], x), minY = Math.min(scope[1], y);
    const maxX = Math.max(scope[0] + scope[2], x + w), maxY = Math.max(scope[1] + scope[3], y + h);
    return [Math.min(maxX - w, Math.max(minX, x + dx)), Math.min(maxY - h, Math.max(minY, y + dy)), w, h];
  }

  source.onpointerdown = event => {
    if (event.button !== 0) return;
    const handle = mode === 'select' ? event.target.dataset.handle : null;
    if (mode === 'select' && !handle) return;
    event.preventDefault();
    source.focus({preventScroll: true});
    source.setPointerCapture(event.pointerId);
    if (!handle) startDraft();
    drag = {id: event.pointerId, start: point(event), original: box?.slice(), handle};
    if (handle === 'move') source.dataset.dragging = 'true';
  };
  source.onpointermove = event => {
    if (!drag || drag.id !== event.pointerId) return;
    const [x, y] = point(event), [sx, sy] = drag.start;
    if (drag.handle === 'move') {
      showBox(moveBox(drag.original, x - sx, y - sy));
    } else if (drag.handle) {
      const [ox, oy, ow, oh] = drag.original;
      const l = drag.handle.includes('w') ? Math.min(x, ox + ow - 2) : ox;
      const t = drag.handle.includes('n') ? Math.min(y, oy + oh - 2) : oy;
      const r = drag.handle.includes('e') ? Math.max(x, ox + 2) : ox + ow;
      const b = drag.handle.includes('s') ? Math.max(y, oy + 2) : oy + oh;
      showBox([l, t, r - l, b - t]);
    } else {
      showBox([Math.min(x, sx), Math.min(y, sy), Math.abs(x - sx), Math.abs(y - sy)]);
    }
  };
  source.onpointerup = event => {
    if (drag?.id !== event.pointerId) return;
    source.onpointermove(event);
    drag = null;
    delete source.dataset.dragging;
    if (box && (box[2] < 2 || box[3] < 2)) showBox(null);
    inspect();
  };
  source.onpointercancel = () => {
    if (drag) showBox(drag.original || null);
    drag = null;
    delete source.dataset.dragging;
  };
  source.onkeydown = event => {
    const delta = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]}[event.key];
    if (mode !== 'select' || !box || !delta) return;
    event.preventDefault();
    const step = event.shiftKey ? 10 : 1;
    showBox(moveBox(box, delta[0] * step, delta[1] * step)); inspect();
  };
  coordinates.onchange = () => {
    const next = asBox(coordinates.value);
    if (next && next[0] >= 0 && next[1] >= 0 && next[0] + next[2] <= page.width && next[1] + next[3] <= page.height) {
      showBox(next); inspect();
    } else {
      status.textContent = '裁框坐标超出原页或尺寸过小。';
    }
  };
  source.ondragover = event => {
    if (event.dataTransfer.types.includes('application/x-artifact-crop')) event.preventDefault();
  };
  source.ondrop = event => {
    const region = regions.find(item => item.id === event.dataTransfer.getData('application/x-artifact-crop'));
    if (!region) return;
    event.preventDefault();
    restore(region);
    const [x, y] = point(event);
    showBox(moveBox(region.xywh, x - region.xywh[0] - region.xywh[2] / 2, y - region.xywh[1] - region.xywh[3] / 2)
      .map(Math.round));
    inspect();
  };

  function showGrounding(result, refining = false) {
    if (!refining) {
      groundingId = result.candidates?.length && result.id ? result.id : null;
      multiview.hidden = true;
      multiviewCards.replaceChildren();
      syncGroundingButtons();
    }
    candidates.replaceChildren();
    candidateList.replaceChildren();
    candidateList.hidden = !result.candidates?.length;
    for (const [index, candidate] of (result.candidates || []).entries()) {
      const inferred = candidate.source === 'inferred_number';
      const guided = candidate.source === 'printed_number' || inferred;
      const detail = inferred ? '版面反推' : guided ? '编号补检' : '检测得分 ' + Math.round(candidate.score * 100) + '%';
      const typeClass = inferred ? 'crop-inferred-candidate' : guided ? 'crop-number-candidate' : '';
      const overlay = svgNode('rect', {class: 'crop-candidate ' + typeClass,
        'data-candidate': '', tabindex: '0', role: 'button', 'aria-label': candidate.label + ' · ' + detail});
      overlay.append(svgNode('title', {}));
      overlay.firstChild.textContent = candidate.label + ' · ' + detail;
      setBox(overlay, candidate.xywh);
      overlay.onclick = () => {
        if (refining) {
          showBox(candidate.xywh);
          inspect();
        } else startDraft(candidate.xywh);
        if (guided && entries.some(item => item.number === candidate.number)) {
          manualNumber = true;
          selectNumber(candidate.number);
        }
      };
      overlay.onkeydown = event => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); overlay.onclick(); }
      };
      const numberHint = candidate.number || matchNumber(candidate.xywh, anchors);
      const listItem = element('button', inferred ? '1 号 · 版面反推'
        : numberHint ? numberHint + ' 号 · 裁框 ' + (index + 1) : '候选裁框 ' + (index + 1));
      listItem.type = 'button';
      listItem.onclick = () => {
        setMode('select');
        overlay.onclick();
      };
      candidateList.append(listItem);
      candidates.append(overlay);
    }
    if (result.candidates.length) setMode('select');
    const guidedCount = result.number_guided_count ? '编号补检新增 ' + result.number_guided_count + ' 个。' : '';
    status.textContent = result.candidates.length ? '定位到 ' + result.candidates.length
      + (refining ? ' 个细切候选，点击框内或下方列表替换当前裁框。' : ' 个候选，点击框内或下方列表载入。')
      : refining ? '当前裁框内没有找到更细的候选，可以继续手动调整。' : '本次未定位到器物，可在图上拖框。';
    status.textContent += guidedCount + (result.number_warning || '');
  }

  function action(label, handler, className) {
    const button = element('button', label, className);
    button.type = 'button'; button.onclick = handler; tools.append(button);
    return button;
  }
  action('新建裁片', () => { setMode('draw'); startDraft(); });
  function syncGroundingButtons() {
    if (ai) ai.disabled = groundingBusy || saving || groupingBusy;
    if (refine) refine.disabled = groundingBusy || saving || groupingBusy || !asBox(box);
    if (multiviewButton) {
      multiviewButton.disabled = !groundingId || groundingBusy || saving || groupingBusy || !(figure || figureId);
      multiviewButton.title = multiviewButton.disabled ? '先对有编号图注的整张图版运行 AI 定位' : '查看同一件器物的多个视图；不会保存';
    }
  }

  const roles = {side: '侧视', front: '正视', back: '背面', bottom: '底视', top: '顶视', section: '剖面', unknown: '待辨视图'};
  function openSuggestedView(bounds, groupNumber) {
    const xywh = asBox(bounds);
    if (!xywh || saving) return;
    setMode('select');
    startDraft(xywh);
    // A displayed suggestion never writes a record. Binding still uses the printed caption controls.
    manualNumber = true;
    if (groupNumber != null && entries.some(entry => entry.number === String(groupNumber))) {
      selectNumber(String(groupNumber));
    } else {
      artifacts.value = '';
      previousAutoArtifact = '';
      selectNumber('', false);
    }
    coordinates.focus();
  }

  function renderMultiview(result) {
    multiviewCards.replaceChildren();
    const groups = Array.isArray(result.groups) ? result.groups : [];
    const unassigned = Array.isArray(result.unassigned) ? result.unassigned : [];
    const mode = result.model_status === 'used' ? '已用本机视觉模型辅助。'
      : result.model_status === 'unconfigured' || result.model_status === 'unavailable'
        ? '视觉模型未返回结果，以下仅为规则建议。' : '没有需要调用模型的冲突。';
    const outlines = result.dense_pairs ? '其中 ' + result.dense_pairs + ' 组已用原图拓印轮廓交叉核对。' : '';
    const reread = result.recovered_numbers ? ' 小窗复读补到 ' + result.recovered_numbers + ' 个编号。' : '';
    multiviewStatus.textContent = mode + outlines + reread + ' 选中裁片只会填入草稿，人工确认后才保存。';
    if (result.status === 'no_ambiguity' && !groups.length && !unassigned.length) {
      multiviewCards.append(element('p', '没有发现需要归组的候选。', 'crop-helper'));
    }
    for (const group of groups) {
      if (!Array.isArray(group.views) || !group.views.length) continue;
      const card = element('article', '', 'crop-multiview-card');
      const title = element('strong', group.number != null
        ? String(group.number) + ' 号' + (group.artifact_no ? ' · ' + group.artifact_no : '')
        : '器号待核对');
      const reason = element('p', group.reason || '', 'crop-helper');
      const controls = element('div', '', 'crop-multiview-controls');
      card.append(title, reason, controls);
      const drawViews = (orderedViews, keepIdentity) => {
        controls.replaceChildren();
        orderedViews.forEach((view, i) => {
          const b = element('button', (roles[view.role] || roles.unknown) + ' ' + (i + 1));
          b.type = 'button';
          b.onclick = () => openSuggestedView(view.xywh, keepIdentity ? group.number : null);
          controls.append(b);
        });
      };
      drawViews(group.views, true);
      if (group.views.length > 1) {
        const split = element('button', '拆开查看');
        split.type = 'button';
        split.onclick = () => {
          drawViews(group.views, false);
          title.textContent = '已拆开 · 器号待核对';
          reason.textContent = '逐个查看原始裁框，不继承归组器号。';
          split.remove();
          controls.querySelector('button')?.focus();
        };
        controls.append(split);
      }
      multiviewCards.append(card);
    }
    if (unassigned.length) {
      const pending = element('details', '', 'crop-multiview-card');
      pending.append(element('summary', '未归组 · ' + unassigned.length + ' 个候选'));
      for (const [i, v] of unassigned.entries()) {
        const b = element('button', '查看候选 ' + (i + 1));
        b.type = 'button';
        b.title = v.reason || '编号或视图归属需要核对';
        b.onclick = () => openSuggestedView(v.xywh, null);
        pending.append(b);
      }
      multiviewCards.append(pending);
    }
    if (Array.isArray(result.missing_numbers) && result.missing_numbers.length) {
      multiviewCards.append(element('p', '尚无可靠裁框的编号：' + result.missing_numbers.join('、'), 'crop-helper'));
    }
    for (const warning of (Array.isArray(result.warnings) ? result.warnings : [])) {
      if (typeof warning === 'string') multiviewCards.append(element('p', warning, 'crop-helper'));
    }
  }

  async function requestMultiview() {
    const knownFigure = figure || figureId, run = groundingId;
    if (!knownFigure || !run || groupingBusy || groundingBusy || saving) return;
    groupingBusy = true;
    syncGroundingButtons();
    multiview.hidden = false;
    multiview.setAttribute('aria-busy', 'true');
    multiviewCards.replaceChildren();
    multiviewStatus.textContent = '正在核对同件器物的多个视图…';
    try {
      const result = await request('/api/artifact_multiview', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...base, figure_id: knownFigure, grounding_id: run}),
      });
      if (root.isConnected && groundingId === run) renderMultiview(result);
    } catch (error) {
      if (root.isConnected && groundingId === run) {
        multiviewStatus.textContent = '无法取得归组建议，可重试或继续手工框选。' + (error?.message ? ' ' + error.message : '');
      }
    } finally {
      groupingBusy = false;
      if (root.isConnected) {
        multiview.removeAttribute('aria-busy');
        syncGroundingButtons();
      }
    }
  }

  async function runGrounding(refining) {
    const target = refining ? asBox(box)?.slice() : scope;
    if (!target || groundingBusy || saving) return;
    groundingBusy = true;
    syncGroundingButtons();
    const version = editVersion;
    status.textContent = refining ? '正在细切当前裁框…' : '正在定位器物…';
    try {
      const result = await request('/api/artifact_grounding', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...base, xywh: target, figure_id: figure || figureId || undefined})});
      if (!root.isConnected) return;
      if (refining && (version !== editVersion || target.join(',') !== box?.join(','))) {
        status.textContent = '当前裁框已改变，可以对新裁框重新细切。';
        return;
      }
      showGrounding(result, refining);
    } catch (error) { status.textContent = error.message; }
    finally { groundingBusy = false; syncGroundingButtons(); }
  }
  ai = action('AI 定位器物', () => runGrounding(false));
  refine = action('AI 进一步裁切', () => runGrounding(true));
  multiviewButton = action('核对多视图', requestMultiview);
  refine.title = '先拖出裁框，或选择一个已保存的裁片';
  syncGroundingButtons();
  const save = async state => {
    if (state === 'rejected' && !selected) { status.textContent = '请先选择一张已保存的裁片。'; return; }
    if (!box || !artifacts.value || !media.value || !actor.value.trim() || !note.value.trim()) {
      status.textContent = '请检查裁框、器物档案、图像类型、审校人和裁切依据。'; return;
    }
    saving = true;
    for (const button of tools.querySelectorAll('button')) button.disabled = true;
    try {
      const caption = state === 'approved' && figure && (!selected?.caption_link || selected.caption_link.figure_id === figure)
        ? {caption_figure_id: figure, caption_number: number.value} : {};
      const result = await request('/api/artifact_regions', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...base, ...caption, artifact_id: artifacts.value, xywh: box, view_label: view.value,
          media_type: media.value, actor: actor.value, note: note.value, region_id: selected?.id || null,
          expected_revision: selected?.revision || 0, status: state})});
      if (!root.isConnected) return;
      regions = [...regions.filter(item => item.id !== result.id), result];
      restore(result);
      status.textContent = result.export_errors?.length ? '裁片已保存，导出待同步。'
        : state === 'rejected' ? '裁片已撤回。' : result.caption_link ? '裁片及编号关联已保存。' : '裁片已保存。';
      onSave();
    } catch (error) { status.textContent = error.message; }
    finally {
      saving = false;
      for (const button of tools.querySelectorAll('button')) button.disabled = false;
      syncGroundingButtons();
    }
  };
  action('保存裁片', () => save('approved'), 'primary');
  action('撤回裁片', () => save('rejected'));
  renderSaved();
  showEvidence();
  if (fig.grounding_result?.image_hash === page.image_hash) showGrounding(fig.grounding_result);
  try {
    const result = await context({read_numbers: true, read_scale: true});
    if (root.isConnected) {
      renderContext(result);
      syncGroundingButtons();
    }
  } catch (error) { if (root.isConnected) status.textContent = error.message; }
}
