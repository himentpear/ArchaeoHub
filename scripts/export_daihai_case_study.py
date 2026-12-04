"""Export the checked Daihai result as a portable static case study."""
import argparse
import csv
import json
from pathlib import Path
import shutil
import sqlite3
from zipfile import ZIP_DEFLATED, ZipFile


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def export(benchmark, output):
    checked = read(benchmark / "correction-verification.json")
    library_check = read(benchmark / "library-verification.json")
    table_check = read(benchmark / "table-verification.json")
    publication = read(benchmark / "publication.json")
    provenance = read(benchmark / "correction-provenance.json")
    if not (checked["passed"] and library_check["passed"] and table_check["status"] == "passed"
            and publication["status"] == "complete"):
        raise ValueError("The case study requires a verified, published local library.")
    library = benchmark / "library"
    job = publication["id"]
    inventory = read(library / "table-jobs" / f"{job}-inventory.json")
    mid = checked["manifest_id"]
    uri = (library / "library.db").resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        pages = [dict(zip(("scan", "printed", "role"), row)) for row in db.execute(
            "select scan_index,printed_page_label,page_domain from canvases "
            "where manifest_id=? order by scan_index", (mid,))]
        figures = [dict(zip(("scan", "number", "region"), row)) for row in db.execute(
            "select c.scan_index,f.figure_number,printf('%d,%d,%d,%d',f.crop_x,f.crop_y,f.crop_w,f.crop_h) "
            "from plates_figures f join canvases c on f.canvas_id=c.id "
            "where f.manifest_id=? order by c.scan_index,f.figure_number", (mid,))]
    exports = output / "tables"
    exports.mkdir(parents=True, exist_ok=True)
    tables = []
    for index, item in enumerate(sorted(inventory, key=lambda row: (row["pages"], row["label"])), 1):
        directory = library / "exports" / "tables" / publication["runs"][mid] / item["id"]
        csv_src = directory / "records.csv"
        stem = f"table-{index:02d}"
        csv_rel = f"tables/{stem}.csv"
        xlsx_rel = f"tables/{stem}.xlsx"
        shutil.copyfile(csv_src, output / csv_rel)
        shutil.copyfile(directory / "table.xlsx", output / xlsx_rel)
        with csv_src.open(encoding="utf-8-sig", newline="") as handle:
            columns, *rows = csv.reader(handle)
        source_table = read(directory / "table.json")
        geometry = [{"page": f["scan_index"], "bbox": list(map(lambda n: round(n, 1), f["bbox"]))}
                    for f in source_table["fragments"]]
        if len(rows) != item["records"]:
            raise ValueError(f"Export row count does not match the checked inventory for {stem}")
        tables.append({"id": stem, "label": item["label"] or f"第 {item['pages'][0]} 页表格",
                       "title": source_table["title"], "pages": item["pages"], "regions": geometry,
                       "records": item["records"], "issues": item["issues"], "csv": csv_rel,
                       "xlsx": xlsx_rel, "columns": columns[:-2], "rows": [row[:-2] for row in rows]})
    recovered = [{key: figure[key] for key in ("page", "label")} for figure in checked["recovered_figures"]]
    data = {
        "release": "2026-12-04",
        "report": "岱海考古 3 · 仰韶文化遗址发掘报告集",
        "source_sha256": provenance["source_sha256"],
        "summary": {"pages": len(pages), "tables": len(tables), "records": sum(t["records"] for t in tables),
                    "figure_index_entries": len(figures), "plate_groups": checked["plates_by_group"]},
        "checks": {"pages": checked["pages"], "chapters": checked["chapter_start_pages"],
                   "recovered_figures": recovered, "regression_tables": {
                       page: {key: item[key] for key in ("label", "total", "total_row")}
                       for page, item in checked["tables"].items()},
                   "blank_cell_coordinates": checked["tables"]["79"]["recovered_blank_cells"],
                   "longquan_holdout": checked["longquan_holdout"],
                   "database_integrity": table_check["database_integrity"],
                   "unreadable_cell_tables": table_check["issue_counts"].get("unreadable_cell", 0),
                   "character_accuracy": table_check["character_accuracy"]},
        "pages": pages, "figures": figures, "tables": tables,
    }
    expected = (publication["deployed_pages"], publication["tables"], publication["records"])
    if (len(pages), len(tables), sum(t["records"] for t in tables)) != expected:
        raise ValueError("Export totals do not match the local deployment.")
    write(output / "data.json", data)
    readme = [
        "# 岱海考古 3 · 扫描校正案例", "",
        f"2026 年 12 月 4 日发布。全卷 **{len(pages)} 页、{len(tables)} 张表、{data['summary']['records']} 条表格记录**。", "",
        "[在线案例页](https://himentpear.github.io/ArchaeoHub/case-studies/daihai/) · "
        "[结构化数据](data.json) · [全套表格下载](daihai-tables.zip)", "",
        "## 已核验的更正", "",
        "- 第 6、8 页归入目录，第 343 页归为扫描来源说明。16 页彩版和 54 页图版编号连续。",
        "- 图七四、图一三七、图一八九、彩版一〇已补入图题索引。",
        "- 第 132 页只保留「表一一」，合计 297。第 79 页恢复 16 个空格，合计 16。",
        "- 馆藏完整性与全部表格导出通过校验。9 张表仍含待复核字迹，逐字准确率尚未测量。", "",
        "## 全卷表格", "", "| 表号 | 物理页 | 记录 | 下载 |", "| --- | --- | ---: | --- |",
    ]
    for table in tables:
        page = "、".join(map(str, table["pages"]))
        label = table["label"].replace("|", r"\|")
        readme.append(f"| {label} | {page} | {table['records']} | [CSV]({table['csv']}) · [Excel]({table['xlsx']}) |")
    readme += ["", "## 更新数据", "",
               "将已经校验完成的本地基准目录传给下列命令，生成版本化的页序、图题目录和表格导出。", "",
               "```sh", "python scripts/export_daihai_case_study.py <已通过复验的基准目录>", "```", "",
               f"来源 PDF SHA-256 `{provenance['source_sha256']}`。页码以 PDF 物理页为准，区域坐标采用馆藏 IIIF 画布坐标。", ""]
    (output / "README.md").write_text("\n".join(readme), encoding="utf-8")
    with ZipFile(output / "daihai-tables.zip", "w", compression=ZIP_DEFLATED) as archive:
        archive.write(output / "data.json", "data.json")
        for item in tables:
            for key in ("csv", "xlsx"):
                archive.write(output / item[key], item[key])
    print(f"Published export: {len(pages)} pages, {len(figures)} figure entries, {len(tables)} tables, {expected[2]} records")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("benchmark", type=Path)
    cli.add_argument("--output", type=Path, default=Path("docs/case-studies/daihai"))
    options = cli.parse_args()
    export(options.benchmark, options.output)
