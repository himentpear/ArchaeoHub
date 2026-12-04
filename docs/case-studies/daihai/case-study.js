const roles = {cover: "封面", front_matter: "卷首", toc: "目录", body: "正文",
  plate: "图版", appendix: "附录", source_note: "扫描来源说明"};
const input = document.querySelector("#filter");
const results = document.querySelector("#results");
const count = document.querySelector("#count");
const buttons = [...document.querySelectorAll("[data-view]")];

function element(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

function link(label, href) {
  const node = element("a", label);
  node.href = href;
  return node;
}

function grid(headers, rows) {
  const wrapper = element("div");
  wrapper.className = "table-scroll";
  const table = element("table");
  const header = table.createTHead().insertRow();
  for (const value of headers) {
    const cell = element("th", value);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const row of rows) {
    const item = body.insertRow();
    for (const value of row) item.insertCell().textContent = value ?? "";
  }
  wrapper.append(table);
  return wrapper;
}

function tableDetail(table) {
  const panel = element("details");
  panel.id = table.id;
  const title = element("summary", table.label);
  const meta = element("span", "物理页 " + table.pages.join("、") + " · " + table.records + " 条");
  meta.className = "meta";
  title.append(meta);
  panel.append(title);
  panel.addEventListener("toggle", () => {
    if (!panel.open || panel.querySelector(".detail")) return;
    const body = element("div");
    body.className = "detail";
    if (table.title) body.append(element("p", table.title));
    const links = element("p");
    links.className = "links";
    links.append(link("CSV", table.csv), link("Excel", table.xlsx));
    body.append(links, grid(table.columns, table.rows));
    panel.append(body);
  });
  return panel;
}

async function main() {
  const response = await fetch("data.json");
  if (!response.ok) throw new Error("数据请求失败");
  const data = await response.json();
  const s = data.summary;
  const metrics = document.querySelector("#metrics");
  for (const [label, value] of [["物理页", s.pages], ["图版页", Object.values(s.plate_groups).reduce((a, b) => a + b, 0)],
    ["表格", s.tables], ["表格记录", s.records]]) {
    const metric = element("div");
    metric.append(element("dt", label), element("dd", value));
    metrics.append(metric);
  }
  let view = "tables";
  const hints = {tables: "输入表号或物理页", pages: "输入物理页、印刷页码或页型", figures: "输入图题编号或物理页"};
  const matches = (values) => {
    const terms = input.value.trim().toLowerCase().replaceAll("○", "〇").split(/\s+/);
    const text = values.join(" ").toLowerCase().replaceAll("○", "〇");
    return terms.every((term) => text.includes(term));
  };
  function render() {
    const rows = data[view].filter((item) => {
      if (view === "tables") return matches([item.label, item.title, ...item.pages]);
      if (view === "figures") return matches([item.scan, item.number]);
      return matches([item.scan, item.printed, roles[item.role]]);
    });
    count.textContent = rows.length + " 项";
    if (rows.length === 0) results.replaceChildren(element("p", "没有匹配记录。"));
    else if (view === "tables") results.replaceChildren(...rows.map(tableDetail));
    else if (view === "pages") results.replaceChildren(grid(["物理页", "印刷页码", "页型"],
      rows.map(p => [p.scan, p.printed, roles[p.role] ?? p.role])));
    else results.replaceChildren(grid(["物理页", "图题编号", "画布坐标"],
      rows.map(f => [f.scan, f.number, f.region])));
  }
  input.addEventListener("input", render);
  for (const button of buttons) button.addEventListener("click", () => {
    view = button.dataset.view;
    for (const item of buttons) item.setAttribute("aria-pressed", String(item === button));
    input.value = "";
    input.placeholder = hints[view];
    render();
  });
  render();
  const target = document.getElementById(location.hash.slice(1));
  if (target instanceof HTMLDetailsElement) {
    target.open = true;
    target.scrollIntoView();
  }
}

main().catch(() => {
  results.replaceChildren(element("p", "无法载入在线数据。"), link("下载全部表格", "daihai-tables.zip"));
}).finally(() => results.setAttribute("aria-busy", "false"));
