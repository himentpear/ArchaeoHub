# 岱海考古 3 · 扫描校正案例

2026 年 12 月 4 日发布。全卷 **343 页、34 张表、379 条表格记录**。

[在线案例页](https://himentpear.github.io/ArchaeoHub/case-studies/daihai/) · [结构化数据](data.json) · [全套表格下载](daihai-tables.zip)

## 已核验的更正

- 第 6、8 页归入目录，第 343 页归为扫描来源说明。16 页彩版和 54 页图版编号连续。
- 图七四、图一三七、图一八九、彩版一〇已补入图题索引。
- 第 132 页只保留「表一一」，合计 297。第 79 页恢复 16 个空格，合计 16。
- 馆藏完整性与全部表格导出通过校验。9 张表仍含待复核字迹，逐字准确率尚未测量。

## 全卷表格

| 表号 | 物理页 | 记录 | 下载 |
| --- | --- | ---: | --- |
| 表一 | 14 | 10 | [CSV](tables/table-01.csv) · [Excel](tables/table-01.xlsx) |
| 表二 | 25 | 9 | [CSV](tables/table-02.csv) · [Excel](tables/table-02.xlsx) |
| 表三 | 38 | 10 | [CSV](tables/table-03.csv) · [Excel](tables/table-03.xlsx) |
| 表四 | 49 | 11 | [CSV](tables/table-04.csv) · [Excel](tables/table-04.xlsx) |
| 表五 | 54 | 10 | [CSV](tables/table-05.csv) · [Excel](tables/table-05.xlsx) |
| 表六 | 59 | 13 | [CSV](tables/table-06.csv) · [Excel](tables/table-06.xlsx) |
| 表七 | 79 | 10 | [CSV](tables/table-07.csv) · [Excel](tables/table-07.xlsx) |
| 表八 | 87 | 12 | [CSV](tables/table-08.csv) · [Excel](tables/table-08.xlsx) |
| 表九 | 96 | 10 | [CSV](tables/table-09.csv) · [Excel](tables/table-09.xlsx) |
| 表一〇 | 131 | 25 | [CSV](tables/table-10.csv) · [Excel](tables/table-10.xlsx) |
| 表一一 | 132 | 25 | [CSV](tables/table-11.csv) · [Excel](tables/table-11.xlsx) |
| 表一二 | 145 | 24 | [CSV](tables/table-12.csv) · [Excel](tables/table-12.xlsx) |
| 表一三 | 160 | 8 | [CSV](tables/table-13.csv) · [Excel](tables/table-13.xlsx) |
| 表一四 | 169 | 9 | [CSV](tables/table-14.csv) · [Excel](tables/table-14.xlsx) |
| 表一五 | 170 | 13 | [CSV](tables/table-15.csv) · [Excel](tables/table-15.xlsx) |
| 表一七 | 178 | 5 | [CSV](tables/table-16.csv) · [Excel](tables/table-16.xlsx) |
| 表一六 | 178 | 6 | [CSV](tables/table-17.csv) · [Excel](tables/table-17.xlsx) |
| 表一八 | 201 | 13 | [CSV](tables/table-18.csv) · [Excel](tables/table-18.xlsx) |
| 表一九 | 203 | 8 | [CSV](tables/table-19.csv) · [Excel](tables/table-19.xlsx) |
| 表二〇 | 205 | 8 | [CSV](tables/table-20.csv) · [Excel](tables/table-20.xlsx) |
| 表二一 | 205 | 15 | [CSV](tables/table-21.csv) · [Excel](tables/table-21.xlsx) |
| 表二二 | 206 | 13 | [CSV](tables/table-22.csv) · [Excel](tables/table-22.xlsx) |
| 表二三 | 227 | 7 | [CSV](tables/table-23.csv) · [Excel](tables/table-23.xlsx) |
| 表二四 | 229 | 7 | [CSV](tables/table-24.csv) · [Excel](tables/table-24.xlsx) |
| 表二五 | 232 | 7 | [CSV](tables/table-25.csv) · [Excel](tables/table-25.xlsx) |
| 表二七 | 233 | 13 | [CSV](tables/table-26.csv) · [Excel](tables/table-26.xlsx) |
| 表二六 | 233 | 8 | [CSV](tables/table-27.csv) · [Excel](tables/table-27.xlsx) |
| 表二八 | 245 | 9 | [CSV](tables/table-28.csv) · [Excel](tables/table-28.xlsx) |
| 图二〇四 | 246 | 3 | [CSV](tables/table-29.csv) · [Excel](tables/table-29.xlsx) |
| 附表一 | 263 | 17 | [CSV](tables/table-30.csv) · [Excel](tables/table-30.xlsx) |
| 附表二 | 264 | 7 | [CSV](tables/table-31.csv) · [Excel](tables/table-31.xlsx) |
| 附表二 | 264 | 7 | [CSV](tables/table-32.csv) · [Excel](tables/table-32.xlsx) |
| 第 265 页表格 | 265 | 19 | [CSV](tables/table-33.csv) · [Excel](tables/table-33.xlsx) |
| 第 266 页表格 | 266 | 8 | [CSV](tables/table-34.csv) · [Excel](tables/table-34.xlsx) |

## 更新数据

将已经校验完成的本地基准目录传给下列命令，生成版本化的页序、图题目录和表格导出。

```sh
python scripts/export_daihai_case_study.py <已通过复验的基准目录>
```

来源 PDF SHA-256 `8afc68b30fe8c07160accca0ddc1cb24b14f024b33f31b34124a3aed209e928d`。页码以 PDF 物理页为准，区域坐标采用馆藏 IIIF 画布坐标。
