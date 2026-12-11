'use strict';

function createComparisonBoard({items, saveItems, replaceItems, close, openSource}) {
  const get = id => document.getElementById(id);
  const area = get('wbCanvasArea');
  const modal = get('compareModal');
  const world = get('wbWorld');
  const panel = get('wbImageNote');
  const controls = get('wbCanvasToolbar');
  const color = get('wbInkColor');
  const thickness = get('wbInkWidth');
  const attach = get('wbAttachInk');
  const svgNS = 'http://www.w3.org/2000/svg';
  const key = 'archaeohub-comparison-board-v1';
  const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
  const distance = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);
  const colors = {arrow: '#8F2D24', pen: '#292321', highlight: '#D89B3C'};
  const imageDefaults = {scale: 1, rotation: 0, flipX: false, flipY: false, invert: false,
    opacity: 100, brightness: 100, contrast: 100, crop: [0, 0, 0, 0]};
  const uid = () => globalThis.crypto?.randomUUID?.() || Date.now() + '-' + Math.random().toString(36).slice(2);
  let stored = {};
  try { stored = JSON.parse(localStorage.getItem(key) || '{}') || {}; } catch { /* Storage is optional. */ }
  let marks = Array.isArray(stored.marks) ? stored.marks : [];
  let notes = Array.isArray(stored.notes) ? stored.notes : [];
  let view = {x: 0, y: 0, zoom: 1, ...stored.view};
  let grid = stored.grid !== false;
  let guide = Number.isFinite(stored.guide) ? stored.guide : null;
  let tool = 'select';
  let selection = null;
  let gesture = null;
  let space = false;
  let panelImage = null;
  let panelTimer;
  let saveTimer;
  let knownIds = null;
  let boardInk;
  const undo = [];
  const redo = [];
  const images = new Map();
  const sticky = new Map();
  attach.checked = Boolean(stored.attach);

  function svgNode(name, attributes = {}) {
    const node = document.createElementNS(svgNS, name);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    return node;
  }

  function persist() {
    clearTimeout(saveTimer);
    saveTimer = undefined;
    let saved = saveItems();
    try {
      localStorage.setItem(key, JSON.stringify({marks, notes, view, grid, guide, attach: attach.checked}));
    } catch {
      saved = false;
    }
    const status = get('wbSaveStatus');
    status.textContent = saved ? '已保存到本机' : '本机保存失败';
    status.toggleAttribute('data-error', !saved);
  }

  function queueSave() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(persist, 230);
  }

  function snapshot() {
    return JSON.stringify({items: items(), marks, notes});
  }

  function remember(before) {
    if (before === snapshot()) return;
    pushUndo(before);
    persist();
  }

  function pushUndo(before) {
    undo.push(before);
    if (undo.length > 30) undo.shift();
    redo.length = 0;
    updateControls();
  }

  function travel(from, to) {
    if (!from.length || gesture) return;
    to.push(snapshot());
    const previous = JSON.parse(from.pop());
    marks = previous.marks;
    notes = previous.notes;
    replaceItems(previous.items);
    knownIds = itemIds();
    selection = null;
    render();
    if (!modal.contains(document.activeElement)) modal.focus({preventScroll: true});
    persist();
  }

  function updateControls() {
    get('wbUndoBtn').disabled = !undo.length;
    get('wbRedoBtn').disabled = !redo.length;
    get('wbDeleteBtn').hidden = !selection || selection.type === 'image';
    get('wbEmpty').hidden = items().length + marks.length + notes.length > 0;
    get('wbTileBtn').disabled = !items().length;
  }

  function select(value) {
    selection = value;
    for (const [item, entry] of images) {
      entry.handle.hidden = value?.type !== 'image' || value.data !== item;
    }
    for (const [note, node] of sticky) {
      node.classList.toggle('is-selected', value?.type === 'note' && value.data === note);
    }
    drawAllInk();
    updateControls();
  }

  function setTool(value) {
    tool = value;
    area.dataset.tool = value;
    for (const button of controls.querySelectorAll('[data-tool]')) {
      button.classList.toggle('active', button.dataset.tool === value);
      button.setAttribute('aria-pressed', button.dataset.tool === value);
    }
    const isInk = Object.hasOwn(colors, value);
    get('wbInkOptions').hidden = !isInk;
    if (isInk) color.value = colors[value];
    if (value !== 'select') {
      hidePanel();
      select(null);
    }
  }

  function updateView() {
    world.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.zoom})`;
    const step = 23 * view.zoom;
    area.style.backgroundSize = `${step}px ${step}px`;
    area.style.backgroundPosition = `${view.x % step}px ${view.y % step}px`;
    get('wbZoomLevel').textContent = Math.round(view.zoom * 100) + '%';
    const line = get('wbRefLine');
    line.hidden = guide === null;
    line.style.top = guide === null ? '' : view.y + guide * view.zoom + 'px';
    for (const [id, enabled] of [['wbToggleGridBtn', grid], ['wbToggleRefLineBtn', guide !== null]]) {
      get(id).setAttribute('aria-pressed', enabled);
      get(id).classList.toggle('active', enabled);
    }
    area.classList.toggle('show-grid', grid);
    positionPanel();
  }

  function zoomTo(factor, x = area.clientWidth / 2, y = area.clientHeight / 2) {
    const target = clamp(view.zoom * factor, 0.12, 5);
    view.x = x - (x - view.x) * target / view.zoom;
    view.y = y - (y - view.y) * target / view.zoom;
    view.zoom = target;
    updateView();
    drawAllInk();
    queueSave();
  }

  function boardPoint(event) {
    const bounds = area.getBoundingClientRect();
    return {x: (event.clientX - bounds.left - view.x) / view.zoom,
      y: (event.clientY - bounds.top - view.y) / view.zoom};
  }

  function placement(index) {
    return {x: 42 + (index % 3) * 330, y: 114 + Math.floor(index / 3) * 295,
      w: 285, h: 245, z: Math.max(0, ...items().map(item => item.z || 1)) + 1,
      ...structuredClone(imageDefaults)};
  }

  function fit() {
    const bounds = area.getBoundingClientRect();
    const boxes = [...images.values()].map(entry => entry.media.getBoundingClientRect())
      .concat([...sticky.values()].map(node => node.getBoundingClientRect()));
    const points = boxes.flatMap(rect => [
      boardPoint({clientX: rect.left, clientY: rect.top}),
      boardPoint({clientX: rect.right, clientY: rect.bottom})
    ]);
    for (const mark of marks) for (const point of mark.points) points.push(point);
    if (points.length && bounds.width && bounds.height) {
      let left = Infinity, right = -Infinity, top = Infinity, bottom = -Infinity;
      for (const point of points) {
        left = Math.min(left, point.x); right = Math.max(right, point.x);
        top = Math.min(top, point.y); bottom = Math.max(bottom, point.y);
      }
      const header = Math.min(get('wbCanvasToolbar').offsetHeight + 46, bounds.height / 3);
      const footer = Math.min(82, bounds.height / 4);
      view.zoom = clamp(Math.min((bounds.width - 55) / Math.max(right - left, 1),
        (bounds.height - header - footer) / Math.max(bottom - top, 1)), 0.12, 1.5);
      view.x = bounds.width / 2 - (left + right) / 2 * view.zoom;
      view.y = (bounds.height + header - footer) / 2 - (top + bottom) / 2 * view.zoom;
    } else {
      view = {x: 0, y: 0, zoom: 1};
    }
    updateView();
    drawAllInk();
    queueSave();
  }

  function imageSize(item, entry) {
    const ratio = entry.image.naturalWidth && entry.image.naturalHeight
      ? entry.image.naturalWidth / entry.image.naturalHeight : (item.w || 285) / (item.h || 245);
    const width = Math.min(item.w || 285, (item.h || 245) * ratio) * (item.scale || 1);
    return {w: width, h: width / ratio};
  }

  function updateImage(item) {
    const entry = images.get(item);
    const {w, h} = imageSize(item, entry);
    const [top, right, bottom, left] = item.crop || imageDefaults.crop;
    Object.assign(entry.node.style, {left: (item.x ?? 42) + 'px', top: (item.y ?? 114) + 'px',
      width: w + 'px', height: h + 'px', transform: `rotate(${item.rotation || 0}deg)`,
      zIndex: clamp(item.z || 1, 1, 9998)});
    entry.media.style.transform = `scale(${item.flipX ? -1 : 1}, ${item.flipY ? -1 : 1})`;
    entry.media.style.clipPath = `inset(${top}% ${right}% ${bottom}% ${left}%)`;
    entry.image.style.opacity = (item.opacity ?? 100) / 100;
    entry.image.style.filter = `brightness(${item.brightness ?? 100}%) contrast(${item.contrast ?? 100}%) invert(${item.invert ? 1 : 0})`;
    entry.handle.style.right = (item.flipX ? left : right) + '%';
    entry.handle.style.bottom = (item.flipY ? top : bottom) + '%';
    const scale = item.figure_scale;
    const sourceWidth = String(item.xywh || '').split(',').map(Number)[2];
    const mm = Number(scale?.millimeters);
    const pixels = Number(scale?.pixel_length);
    const unitsPerPixel = mm / pixels;
    const maxLength = .84 * sourceWidth * unitsPerPixel;
    if (Number.isFinite(maxLength) && maxLength > 0 && mm > 0 && pixels > 0 && Number.isFinite(sourceWidth)) {
      const limit = Math.min(maxLength, mm);
      const magnitude = 10 ** Math.floor(Math.log10(limit));
      const length = [5, 2, 1].map(factor => factor * magnitude).find(value => value <= limit * 1.0000001);
      const width = w * length / (sourceWidth * unitsPerPixel);
      entry.ruler.hidden = !Number.isFinite(width) || width < 6;
      if (!entry.ruler.hidden) {
        entry.ruler.style.setProperty('--ruler-width', width + 'px');
        entry.ruler.textContent = length >= 10 ? (length / 10) + ' 厘米' : Number(length.toPrecision(3)) + ' 毫米';
      }
    } else entry.ruler.hidden = true;
    drawInk(item);
  }

  function migrateInk(item) {
    if (!Array.isArray(item.marks)) item.marks = [];
    if (!Array.isArray(item.arrows)) return false;
    for (const arrow of item.arrows) {
      if (![arrow?.x1, arrow?.y1, arrow?.x2, arrow?.y2].every(Number.isFinite)) continue;
      item.marks.push({kind: 'arrow', color: colors.arrow, width: 3,
        points: [{x: arrow.x1, y: arrow.y1}, {x: arrow.x2, y: arrow.y2}]});
    }
    delete item.arrows;
    delete item.arrowUndo;
    return true;
  }

  function inkSurface() {
    return svgNode('svg', {width: 1, height: 1, 'aria-hidden': 'true', class: 'wb-ink'});
  }

  function drawInk(item) {
    const entry = item ? images.get(item) : null;
    const surface = entry?.ink || boardInk;
    if (!surface) return;
    const list = item ? item.marks : marks;
    const {w, h} = item ? imageSize(item, entry) : {w: 1, h: 1};
    const fragment = document.createDocumentFragment();
    list.forEach((mark, index) => {
      const points = mark.points.map(point => ({x: point.x * w, y: point.y * h}));
      if (!points.length) return;
      const [end, start] = [points.at(-1), points[0]];
      let path = points.map((point, pointIndex) => `${pointIndex ? 'L' : 'M'}${point.x} ${point.y}`).join(' ');
      if (points.length === 1) path += ` l0.01 0`;
      const weight = mark.kind === 'highlight' ? mark.width * 4 : mark.width;
      const selected = selection?.type === 'ink' && selection.data === mark;
      if (mark.kind === 'arrow' && distance(start, end) > 0.1) {
        const angle = Math.atan2(end.y - start.y, end.x - start.x);
        const size = Math.min(distance(start, end) * 0.55, 8 + weight * 2);
        const wing = side => `${end.x - size * Math.cos(angle + side)} ${end.y - size * Math.sin(angle + side)}`;
        path += ` M${wing(.52)} L${end.x} ${end.y} L${wing(-.52)}`;
      }
      const attributes = {d: path, fill: 'none', 'stroke-linecap': 'round', 'stroke-linejoin': 'round'};
      if (selected) {
        fragment.append(svgNode('path', {...attributes, stroke: '#168167', 'stroke-width': weight + 4,
          'stroke-opacity': .55, class: 'wb-ink-visible'}));
      }
      fragment.append(svgNode('path', {...attributes, stroke: mark.color, 'stroke-width': weight,
        'stroke-opacity': mark.kind === 'highlight' ? .34 : 1, class: 'wb-ink-visible'}));
      fragment.append(svgNode('path', {...attributes, stroke: 'transparent',
        'stroke-width': Math.max(weight, 12 / view.zoom), 'data-ink': index, class: 'wb-ink-hit'}));
      if (selected && mark.kind === 'arrow') {
        for (const [endpoint, point] of points.entries()) {
          fragment.append(svgNode('circle', {cx: point.x, cy: point.y, r: 5 / view.zoom,
            fill: 'white', stroke: '#167054', 'stroke-width': 2 / view.zoom, 'data-ink': index,
            'data-endpoint': endpoint, class: 'wb-ink-endpoint'}));
        }
      }
    });
    surface.replaceChildren(fragment);
  }

  function drawAllInk() {
    drawInk(null);
    for (const item of images.keys()) drawInk(item);
  }

  function addImage(item) {
    const node = document.createElement('div');
    node.className = 'wb-image';
    node.tabIndex = 0;
    node.setAttribute('role', 'button');
    node.setAttribute('aria-label', (item.title || item.figure_number || '器物图像') + '，查看器物便签');
    const media = document.createElement('div');
    media.className = 'wb-media';
    const image = document.createElement('img');
    image.alt = item.title || item.figure_number || '器物图像';
    image.draggable = false;
    const ink = inkSurface();
    const handle = document.createElement('div');
    handle.className = 'wb-resize';
    handle.title = '拖动等比调整图片尺寸';
    handle.hidden = true;
    const ruler = document.createElement('div');
    ruler.className = 'wb-calibrated-ruler';
    ruler.title = '依据这张图上的原始比例尺';
    ruler.hidden = true;
    media.append(image, ink);
    node.append(media, handle, ruler);
    images.set(item, {node, media, image, ink, handle, ruler});
    node.item = item;
    world.append(node);
    image.addEventListener('load', () => { if (images.get(item)?.node === node) updateImage(item); });
    image.addEventListener('error', () => media.setAttribute('data-missing', ''));
    image.src = item.image_url;
    node.addEventListener('pointerenter', event => {
      if (event.pointerType !== 'touch') showPanel(item);
    });
    node.addEventListener('pointerleave', event => {
      if (event.pointerType !== 'touch') scheduleHide();
    });
    node.addEventListener('focus', () => showPanel(item, true));
    node.addEventListener('blur', scheduleHide);
    updateImage(item);
  }

  function textEditor(field, model, property) {
    field.value = model[property] || '';
    let firstChange = true;
    field.addEventListener('focus', () => { firstChange = true; });
    field.addEventListener('input', () => {
      const before = firstChange ? snapshot() : null;
      model[property] = field.value;
      if (before) {
        pushUndo(before);
        firstChange = false;
      }
      queueSave();
    });
  }

  function addSticky(note) {
    const node = document.createElement('div');
    node.className = 'wb-sticky';
    node.note = note;
    node.style.left = note.x + 'px';
    node.style.top = note.y + 'px';
    node.style.zIndex = 9999;
    const label = document.createElement('label');
    label.className = 'wb-sticky-title';
    label.textContent = '便签';
    label.htmlFor = 'wb-sticky-' + note.id;
    const field = document.createElement('textarea');
    field.id = label.htmlFor;
    field.placeholder = '写下比对发现…';
    field.maxLength = 4000;
    textEditor(field, note, 'text');
    field.addEventListener('focus', () => { hidePanel(); select({type: 'note', data: note}); });
    node.append(label, field);
    sticky.set(note, node);
    world.append(node);
    return field;
  }

  function itemIds() {
    return JSON.stringify(items().map(item => item.id));
  }

  function render() {
    hidePanel();
    const ids = itemIds();
    const itemsAdded = knownIds !== null && ids !== knownIds;
    if (itemsAdded) {
      undo.length = redo.length = 0;
      selection = null;
    }
    knownIds = ids;
    let migrated = false;
    world.replaceChildren();
    images.clear();
    sticky.clear();
    boardInk = inkSurface();
    boardInk.classList.add('wb-board-ink');
    world.append(boardInk);
    for (const item of items()) {
      migrated = migrateInk(item) || migrated;
      addImage(item);
    }
    for (const note of notes) addSticky(note);
    updateView();
    select(selection);
    if ((itemsAdded || !stored.view && !render.didFit) && area.clientWidth && (items().length || notes.length || marks.length)) {
      fit();
      render.didFit = true;
    }
    if (migrated) persist();
    else if (!get('wbSaveStatus').textContent) get('wbSaveStatus').textContent = '本机自动保存';
  }

  function hidePanel() {
    clearTimeout(panelTimer);
    panelImage = null;
    panel.hidden = true;
  }

  function scheduleHide() {
    clearTimeout(panelTimer);
    panelTimer = setTimeout(() => {
      if (!panel.matches(':hover') && !panelHasFocus() && !images.get(panelImage)?.node.matches(':hover, :focus-visible')) {
        hidePanel();
      }
    }, 230);
  }

  function panelHasFocus() {
    return panel.matches(':has(:focus-visible, textarea:focus, input[type="number"]:focus)');
  }

  function positionPanel() {
    if (!panelImage || panel.hidden) return;
    const bounds = area.getBoundingClientRect();
    const {media, handle} = images.get(panelImage);
    const photo = media.getBoundingClientRect();
    const right = photo.right - bounds.left + 8;
    const left = photo.left - bounds.left - panel.offsetWidth - 8;
    const maxX = Math.max(8, bounds.width - panel.offsetWidth - 8);
    const maxY = Math.max(8, bounds.height - panel.offsetHeight - 8);
    let x = right <= maxX ? right : left;
    let y = photo.top - bounds.top;
    if (right > maxX && left < 8) {
      const below = photo.bottom - bounds.top + 8;
      const above = y - panel.offsetHeight - 8;
      const toolbarBottom = controls.getBoundingClientRect().bottom - bounds.top;
      if (below <= maxY || above >= toolbarBottom || bounds.width <= 520) {
        x = (photo.left + photo.width / 2) - bounds.left - panel.offsetWidth / 2;
        y = below <= maxY || above < toolbarBottom ? below : above;
      } else {
        const edge = handle.getBoundingClientRect();
        const overlapsHandle = candidate => !handle.hidden &&
          edge.left < bounds.left + candidate + panel.offsetWidth && edge.right > bounds.left + candidate &&
          edge.top < bounds.top + clamp(y, 8, maxY) + panel.offsetHeight &&
          edge.bottom > bounds.top + clamp(y, 8, maxY);
        if (overlapsHandle(8) !== overlapsHandle(maxX)) x = overlapsHandle(8) ? right : left;
        else x = maxX - right > left - 8 ? right : left;
      }
    }
    panel.style.left = clamp(x, 8, maxX) + 'px';
    panel.style.top = clamp(y, 8, maxY) + 'px';
  }

  function button(label, action, title = '') {
    const node = document.createElement('button');
    node.className = 'wb-tool-btn';
    node.type = 'button';
    node.textContent = label;
    if (title) node.title = title;
    node.addEventListener('click', action);
    return node;
  }

  function showPanel(item, force = false) {
    if (tool !== 'select' || space || gesture || area.hidden) return;
    if (panelImage !== item && !force && panelHasFocus()) return;
    clearTimeout(panelTimer);
    if (panelImage === item) return;
    panelImage = item;
    panel.innerHTML = `
      <h3></h3>
      <p class="wb-note-meta"></p>
      <p class="wb-note-caption"></p>
      <label>研究便签<textarea rows="2" maxlength="4000" placeholder="记录形制、纹饰或相似之处…"></textarea></label>
      <div class="wb-note-actions"></div>
      <details>
        <summary>尺寸、色调与裁切</summary>
        <div class="wb-sliders"></div>
        <div class="wb-crop-values"></div>
      </details>
      <div class="wb-note-footer"></div>`;
    panel.querySelector('h3').textContent = item.title || item.figure_number || '器物图像';
    const page = item.printed_page ? `第 ${item.printed_page} 页` : item.scan_index != null ? `扫描页 ${item.scan_index}` : '';
    const metadata = [item.short_title || item.manifest_title, page, item.figure_number].filter(Boolean);
    panel.querySelector('.wb-note-meta').textContent = [...new Set(metadata)].join(' · ');
    const caption = panel.querySelector('.wb-note-caption');
    caption.textContent = item.caption || '';
    caption.hidden = !item.caption;
    const field = panel.querySelector('textarea');
    textEditor(field, item, 'note');
    const actions = panel.querySelector('.wb-note-actions');
    function change(update) {
      const before = snapshot();
      update();
      updateImage(item);
      remember(before);
    }
    function layers(direction) {
      const sorted = items().slice().sort((first, second) => (first.z || 1) - (second.z || 1));
      sorted.splice(sorted.indexOf(item), 1);
      if (direction === 'front') sorted.push(item);
      else sorted.unshift(item);
      sorted.forEach((entry, index) => {
        entry.z = index + 1;
        images.get(entry).node.style.zIndex = entry.z;
      });
    }
    const flip = (label, name) => {
      const control = button(label, () => {
        change(() => { item[name] = !item[name]; });
        pressed(control, Boolean(item[name]));
      });
      pressed(control, Boolean(item[name]));
      return control;
    };
    actions.append(
      button('↶ 90°', () => change(() => { item.rotation = ((item.rotation || 0) + 270) % 360; }), '逆时针旋转 90°'),
      button('↷ 90°', () => change(() => { item.rotation = ((item.rotation || 0) + 90) % 360; }), '顺时针旋转 90°'),
      flip('水平镜像', 'flipX'),
      flip('垂直镜像', 'flipY'),
      flip('反相', 'invert'),
      button('置顶', () => change(() => layers('front'))),
      button('置底', () => change(() => layers('back')))
    );
    for (const [label, key, min, max, step] of [
      ['尺寸', 'scale', 10, 500, 1], ['角度', 'rotation', -180, 180, 1],
      ['透明度', 'opacity', 10, 100, 1], ['亮度', 'brightness', 35, 180, 1],
      ['对比度', 'contrast', 30, 220, 1]
    ]) {
      const row = panel.querySelector('.wb-sliders');
      const title = document.createElement('label');
      const input = document.createElement('input');
      const output = document.createElement('output');
      title.textContent = label;
      title.htmlFor = input.id = 'wb-image-' + key;
      input.type = 'range';
      input.min = min;
      input.max = max;
      input.step = step;
      const factor = key === 'scale' ? 100 : 1;
      function refresh() {
        let value = (item[key] ?? imageDefaults[key]) * factor;
        if (key === 'rotation') value = (value + 540) % 360 - 180;
        input.value = Math.round(value);
        output.textContent = input.value + (key === 'rotation' ? '°' : '%');
      }
      refresh();
      let before;
      input.oninput = () => {
        before ??= snapshot();
        item[key] = Number(input.value) / factor;
        output.textContent = input.value + (key === 'rotation' ? '°' : '%');
        updateImage(item);
        queueSave();
      };
      input.onchange = () => {
        if (before) remember(before);
        before = null;
      };
      if (key === 'rotation') actions.querySelectorAll('[title$="90°"]').forEach(control => control.addEventListener('click', refresh));
      row.append(title, input, output);
    }
    const cropFields = panel.querySelector('.wb-crop-values');
    ['上', '右', '下', '左'].forEach((side, index) => {
      const label = document.createElement('label');
      const input = document.createElement('input');
      label.textContent = side + ' %';
      input.type = 'number';
      input.min = 0;
      input.max = 95;
      input.title = '从' + side + '侧裁切的百分比';
      input.value = (item.crop || imageDefaults.crop)[index];
      input.onchange = () => {
        change(() => {
          const crop = [...(item.crop || imageDefaults.crop)];
          crop[index] = clamp(Number(input.value) || 0, 0, 95 - crop[(index + 2) % 4]);
          item.crop = crop;
          input.value = crop[index];
        });
      };
      label.append(input);
      cropFields.append(label);
    });
    panel.querySelector('details').addEventListener('toggle', positionPanel);
    const footer = panel.querySelector('.wb-note-footer');
    const reset = button('重置图片', () => {
      change(() => Object.assign(item, structuredClone(imageDefaults)));
      const expanded = panel.querySelector('details').open;
      hidePanel();
      showPanel(item, true);
      panel.querySelector('details').open = expanded;
      [...panel.querySelectorAll('button')].find(control => control.textContent === '重置图片').focus();
    });
    const remove = button('移出画布', () => {
      const before = snapshot();
      replaceItems(items().filter(entry => entry !== item));
      knownIds = itemIds();
      selection = null;
      render();
      remember(before);
      controls.querySelector('[data-tool="select"]').focus();
    });
    remove.classList.add('wb-remove');
    footer.append(button('定位原书', () => openSource(item)), reset, remove);
    panel.hidden = false;
    panel.scrollTop = 0;
    positionPanel();
  }

  function pressed(control, state) {
    control.classList.toggle('active', state);
    control.setAttribute('aria-pressed', state);
  }

  panel.addEventListener('pointerenter', () => clearTimeout(panelTimer));
  panel.addEventListener('pointerleave', event => {
    if (event.pointerType !== 'touch') scheduleHide();
  });
  panel.addEventListener('focusout', scheduleHide);

  function imagePoint(event, item, bound = false) {
    const {ink} = images.get(item);
    const {w, h} = imageSize(item, images.get(item));
    const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(ink.getScreenCTM().inverse());
    const convert = (value, size) => bound ? clamp(value / size, 0, 1) : value / size;
    return {x: convert(point.x, w), y: convert(point.y, h)};
  }

  function removeSelection() {
    if (!selection || selection.type === 'image' || gesture) return;
    const before = snapshot();
    const {type, item, data} = selection;
    if (type === 'note') {
      notes = notes.filter(note => note !== data);
      sticky.get(data).remove();
      sticky.delete(data);
    } else if (item) {
      item.marks = item.marks.filter(mark => mark !== data);
    } else {
      marks = marks.filter(mark => mark !== data);
    }
    select(null);
    remember(before);
  }

  function start(event, action) {
    gesture = {pointer: event.pointerId, start: {x: event.clientX, y: event.clientY}, ...action};
    area.setPointerCapture(event.pointerId);
    area.classList.add('is-gesturing');
    area.classList.toggle('is-panning', action.kind === 'pan');
    event.preventDefault();
  }

  area.addEventListener('pointerdown', event => {
    if (gesture || event.button !== 0 && event.button !== 1) return;
    const target = event.target;
    if (target.closest('.wb-toolbar, .wb-image-note, #wbBackToLibrary')) return;
    if (saveTimer) persist();
    const item = target.closest('.wb-image')?.item;
    const note = target.closest('.wb-sticky')?.note;
    const hit = target.closest('[data-ink]');
    const mark = hit && (item ? item.marks : marks)[Number(hit.dataset.ink)];
    const panning = tool === 'pan' || space || event.button === 1;
    if (panning) {
      hidePanel();
      start(event, {kind: 'pan', x: view.x, y: view.y});
      return;
    }
    if (target.closest('#wbRefLine')) {
      start(event, {kind: 'guide', y: guide});
      return;
    }
    if (tool === 'erase') {
      if (mark) {
        select({type: 'ink', data: mark, item});
        removeSelection();
      }
      return;
    }
    if (tool === 'note') {
      const before = snapshot();
      const entry = {id: uid(), ...boardPoint(event), text: ''};
      notes.push(entry);
      const field = addSticky(entry);
      setTool('select');
      field.focus({preventScroll: true});
      remember(before);
      event.preventDefault();
      return;
    }
    if (Object.hasOwn(colors, tool)) {
      const owner = attach.checked ? item : null;
      const point = owner ? imagePoint(event, owner, true) : boardPoint(event);
      const list = owner ? owner.marks : marks;
      const before = snapshot();
      const draft = {kind: tool, color: color.value,
        width: Number(thickness.value), points: tool === 'arrow' ? [point, point] : [point]};
      list.push(draft);
      start(event, {kind: 'draw', item: owner, mark: draft, list, before});
      drawInk(owner);
      return;
    }
    if (note && target.closest('textarea')) return;
    if (mark) {
      hidePanel();
      const endpoint = hit.dataset.endpoint;
      select({type: 'ink', data: mark, item});
      start(event, {kind: 'ink', item, mark, endpoint, points: structuredClone(mark.points), before: snapshot(),
        point: item ? imagePoint(event, item) : boardPoint(event)});
    } else if (item) {
      hidePanel();
      select({type: 'image', data: item});
      if (target.closest('.wb-resize')) {
        const entry = images.get(item);
        const {w, h} = imageSize(item, entry);
        const radians = (item.rotation || 0) * Math.PI / 180;
        start(event, {kind: 'resize', item, w, h, radians, scale: item.scale || 1,
          x: item.x ?? 42, y: item.y ?? 114, before: snapshot()});
      } else {
        start(event, {kind: 'move', item, x: item.x ?? 42, y: item.y ?? 114, before: snapshot()});
      }
    } else if (note) {
      hidePanel();
      select({type: 'note', data: note});
      start(event, {kind: 'sticky', note, x: note.x, y: note.y, before: snapshot()});
    } else {
      hidePanel();
      select(null);
    }
  });

  area.addEventListener('pointermove', event => {
    if (gesture?.pointer !== event.pointerId) return;
    const {kind, start, x, y, item, mark, note} = gesture;
    const dx = event.clientX - start.x;
    const dy = event.clientY - start.y;
    if (!gesture.moved && Math.hypot(dx, dy) < 2) return;
    gesture.moved = true;
    switch (kind) {
      case 'pan':
        view.x = x + dx;
        view.y = y + dy;
        updateView();
        break;
      case 'guide':
        guide = clamp(y + dy / view.zoom, (15 - view.y) / view.zoom, (area.clientHeight - 16 - view.y) / view.zoom);
        updateView();
        break;
      case 'draw': {
        const point = item ? imagePoint(event, item, true) : boardPoint(event);
        if (mark.kind === 'arrow') mark.points[1] = point;
        else {
          const last = mark.points.at(-1);
          const {w, h} = item ? imageSize(item, images.get(item)) : {w: 1, h: 1};
          if (Math.hypot((point.x - last.x) * w, (point.y - last.y) * h) * view.zoom < 1.5) break;
          mark.points.push(point);
        }
        drawInk(item);
        break;
      }
      case 'ink': {
        const point = item ? imagePoint(event, item, gesture.endpoint !== undefined) : boardPoint(event);
        if (gesture.endpoint !== undefined) mark.points[Number(gesture.endpoint)] = point;
        else mark.points = gesture.points.map(original => ({
          x: original.x + point.x - gesture.point.x, y: original.y + point.y - gesture.point.y
        }));
        drawInk(item);
        break;
      }
      case 'move':
        item.x = x + dx / view.zoom; item.y = y + dy / view.zoom;
        updateImage(item);
        break;
      case 'resize': {
        const {w, h, radians, scale} = gesture;
        const cosine = Math.cos(radians), sine = Math.sin(radians);
        const localX = dx * cosine + dy * sine;
        const localY = dy * cosine - dx * sine;
        item.scale = clamp(scale * (1 + (localX * w + localY * h) / (w * w + h * h) / view.zoom), .1, 5);
        const dw = w * (item.scale / scale - 1) / 2;
        const dh = h * (item.scale / scale - 1) / 2;
        item.x = x + dw * cosine - dh * sine - dw;
        item.y = y + dw * sine + dh * cosine - dh;
        updateImage(item);
        break;
      }
      case 'sticky': {
        note.x = x + dx / view.zoom; note.y = y + dy / view.zoom;
        const node = sticky.get(note);
        node.style.left = note.x + 'px'; node.style.top = note.y + 'px';
        break;
      }
    }
  });

  function endGesture(event) {
    if (gesture?.pointer !== event.pointerId) return;
    const action = gesture;
    gesture = null;
    area.classList.remove('is-gesturing', 'is-panning');
    if (area.hasPointerCapture(event.pointerId)) area.releasePointerCapture(event.pointerId);
    if (action.kind === 'draw') {
      if (event.type !== 'pointerup' || action.mark.kind === 'arrow' &&
          distance(action.mark.points[0], action.mark.points[1]) < (action.item ? .004 : 1)) {
        action.list.pop();
      }
      drawInk(action.item);
    }
    if (action.before) remember(action.before);
    else if (action.moved) queueSave();
    if (action.kind === 'move' && !action.moved && event.type === 'pointerup') showPanel(action.item);
  }

  for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) area.addEventListener(name, endGesture);

  area.addEventListener('wheel', event => {
    if (event.target.closest('.wb-image-note, .wb-toolbar, textarea')) return;
    event.preventDefault();
    if (gesture) return;
    const rect = area.getBoundingClientRect();
    const multiplier = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1;
    if (event.ctrlKey || event.metaKey || event.altKey) {
      zoomTo(Math.exp(-event.deltaY * multiplier * .0035), event.clientX - rect.left, event.clientY - rect.top);
    } else {
      view.x -= (event.shiftKey ? event.deltaY : event.deltaX) * multiplier;
      if (!event.shiftKey) view.y -= event.deltaY * multiplier;
      updateView();
      queueSave();
    }
  }, {passive: false});

  controls.addEventListener('click', event => {
    const target = event.target.closest('button[data-tool]');
    if (target && !gesture) setTool(target.dataset.tool);
  });
  attach.onchange = queueSave;
  get('wbUndoBtn').onclick = () => travel(undo, redo);
  get('wbRedoBtn').onclick = () => travel(redo, undo);
  get('wbDeleteBtn').onclick = removeSelection;
  get('wbBackToLibrary').onclick = () => close();
  get('wbZoomIn').onclick = () => zoomTo(1.2);
  get('wbZoomOut').onclick = () => zoomTo(1 / 1.2);
  get('wbFitBtn').onclick = fit;
  get('wbToggleGridBtn').onclick = () => { grid = !grid; updateView(); queueSave(); };
  get('wbToggleRefLineBtn').onclick = () => {
    guide = guide === null ? (area.clientHeight * .45 - view.y) / view.zoom : null;
    updateView();
    queueSave();
  };
  get('wbTileBtn').onclick = () => {
    const before = snapshot();
    const columns = Math.max(1, Math.floor(area.clientWidth / 320));
    const gap = 32;
    let x = 42, y = 114, rowHeight = 0;
    items().forEach((item, index) => {
      const entry = images.get(item);
      const box = entry.media.getBoundingClientRect();
      const width = box.width / view.zoom;
      const height = box.height / view.zoom;
      const {w, h} = imageSize(item, entry);
      item.x = x + (width - w) / 2;
      item.y = y + (height - h) / 2;
      x += width + gap;
      rowHeight = Math.max(rowHeight, height);
      if ((index + 1) % columns === 0) {
        x = 42; y += rowHeight + gap; rowHeight = 0;
      }
      updateImage(item);
    });
    remember(before);
    fit();
  };

  function releaseSpace() {
    space = false;
    if (!gesture) area.classList.remove('is-panning');
  }
  function deactivate() {
    if (gesture) endGesture({pointerId: gesture.pointer, type: 'pointercancel'});
    hidePanel();
    releaseSpace();
    if (saveTimer) persist();
  }

  modal.addEventListener('keydown', event => {
    const editing = event.target.matches('input, textarea, select, [contenteditable]');
    if (event.key === 'Tab') {
      const stops = [...modal.querySelectorAll('button, input, textarea, select, summary, [tabindex="0"]')]
        .filter(element => !element.disabled && element.getClientRects().length);
      if (event.shiftKey && event.target === stops[0] || !event.shiftKey && event.target === stops.at(-1)) {
        event.preventDefault();
        (event.shiftKey ? stops.at(-1) : stops[0]).focus();
      }
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      if (panelImage) {
        const node = images.get(panelImage).node;
        if (panel.contains(event.target)) node.focus({preventScroll: true});
        hidePanel();
      } else if (!area.hidden && tool !== 'select') setTool('select');
      else close();
      return;
    }
    if (area.hidden || editing) return;
    if (event.target.matches('.wb-image') && ['Enter', ' '].includes(event.key)) {
      event.preventDefault();
      showPanel(event.target.item, true);
      if (!panel.hidden) panel.querySelector('textarea').focus();
      return;
    }
    const key = event.key.toLowerCase();
    if (event.ctrlKey || event.metaKey) {
      if (key === 'z' || key === 'y') {
        event.preventDefault();
        if (key === 'y' || event.shiftKey) travel(redo, undo);
        else travel(undo, redo);
      }
      return;
    }
    if (gesture || event.altKey) return;
    if (key === ' ' && !event.target.closest('button, summary')) {
      event.preventDefault();
      space = true;
      hidePanel();
      area.classList.add('is-panning');
    }
    if (key === 'delete' || key === 'backspace') {
      event.preventDefault();
      removeSelection();
    }
    const shortcut = {v: 'select', h: 'pan', a: 'arrow', p: 'pen', m: 'highlight', n: 'note', e: 'erase'}[key];
    if (shortcut) setTool(shortcut);
  });
  window.addEventListener('keyup', event => { if (event.key === ' ') releaseSpace(); });
  window.addEventListener('blur', releaseSpace);
  window.addEventListener('resize', positionPanel);
  window.addEventListener('pagehide', () => { if (saveTimer) persist(); });

  return {render, deactivate, placement};
}
