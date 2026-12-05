# 考古文献自动处理与本地部署

## 安装

在仓库根目录运行，推荐 Python 3.11—3.13：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-models.txt --only-binary=llama-cpp-python
```

基础流程使用 PyMuPDF 提取可用的原生文字，扫描页和图表文字通过独立 API 调用 PaddleOCR-VL v1.6。本机使用 CPU。语言模型补充抽取属于可选阶段，其结果需要原文证据校验。PyMuPDF 软件分发需确认相应许可要求。

## PaddleOCR-VL v1.6

OCR运行于独立的 Python 3.11 环境，底层使用 `PaddleOCRVL(pipeline_version="v1.6")`，同时保存原生 JSON 与 Markdown 导出。

```powershell
py -3.11 -m venv data/processed/models/graphics-runtime
data/processed/models/graphics-runtime/Scripts/python.exe -m pip install -r requirements-graphics.txt
data/processed/models/graphics-runtime/Scripts/python.exe scripts/serve_ocr.py --port 18082 --device cpu
```

服务提供 `POST /v1/chat/completions`，支持单张 base64 `image_url`，返回包含识别块、原图坐标、Markdown及模型来源的 JSON。当前模型名为 `PaddleOCR-VL-1.6-0.9B`，模型信息与运行状态可从本机查看。[模型列表](http://127.0.0.1:18082/v1/models)

默认 API 地址为 `http://127.0.0.1:18082/v1`，调用超时1800秒，生成上限8192 token，单个识别区域像素上限1003520。本机采用单批次串行推理。可通过以下配置项调整。

```dotenv
OCR_BASE_URL=http://127.0.0.1:18082/v1
OCR_MODEL=PaddleOCR-VL-1.6-0.9B
OCR_TIMEOUT=1800
OCR_MAX_TOKENS=8192
OCR_MAX_PIXELS=1003520
OCR_API_KEY=
```

扫描页识别结果写入对应运行目录的 `ocr-vl/<页图名>/`。图表流程先定位并校正区域，再用 v1.6 识别整表和图中文字，结果写入区域目录的 `paddleocr-vl/`。`result.json` 保留模型信息与原生结果，`document.md` 及配套图片可直接查看。独立服务的原生导出与重试缓存位于 `data/processed/models/ocr-vl-cache/`。

v1.6提供块级坐标。整表结构与已有网格一致时使用单元格定位，存在结构歧义时使用整表范围并记录待核查状态。识别器的置信度缺省会明确标记。修改模型或生成参数会生成新的缓存标识，历史识别可通过原有运行记录回溯。

已有文献需要重新处理才能生成 v1.6 结果。表格可用 `process_graphics.py` 在暂存库运行，新文献通过 `process_document.py` 进入完整流程。`process_document_cuda.py` 调用GPU模式的同一OCR服务，设备由服务端配置。

2026年11月15日实机核验通过125项测试。《观台磁州窑址》物理页535的最新一轮结果包含2张表、103个单元格，首轮CPU处理926.52秒，缓存重试33.12秒。表头文字的跨格归属与数值仍需人工核查，样例以待审候选保存。暂存阅览已指向该模型样例库。[打开暂存阅览](http://127.0.0.1:18002)

样例的 JSON、Markdown 和运行统计位于 `data/processed/benchmarks/paddleocr-vl-20261115/`。完整模型输出可直接查看。[第一张表的Markdown](../data/processed/benchmarks/paddleocr-vl-20261115/graphics-cache/bc17cc30c1327f0555b7/00535-00/paddleocr-vl/document.md)

## 外部配置

默认读取 `~/.config/archaeology-digitization/.env`，位于 Git 仓库之外。当前机器的路径是 `C:/Users/jisub/.config/archaeology-digitization/.env`。也可用 `process_document.py --settings <外部路径>` 指定其他文件。不要把密钥作为命令行参数传入。

```dotenv
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-flash
ALLOW_CLOUD_FALLBACK=false
MAX_CLOUD_CALLS_PER_DOCUMENT=20
MAX_CLOUD_TOKENS_PER_DOCUMENT=50000
LOCAL_MODEL_PATH=D:/path/to/model.gguf
LOCAL_MODEL_THREADS=4
LOCAL_LLM_BASE_URL=http://127.0.0.1:18081/v1
LOCAL_LLM_MODEL=Qwen3-4B-Q4_K_M.gguf
LOCAL_LLM_RESPONSE_FORMAT=json_schema
LOCAL_LLM_TIMEOUT=150
MAX_LOCAL_BLOCKS_PER_DOCUMENT=30
```

语言模型富化阶段的第三方兼容服务需填写其实际地址及模型名。填好凭据后，将 `ALLOW_CLOUD_FALLBACK` 设为 `true`。配置中允许的环境变量可覆盖文件值。代码、运行元数据和用量报告不保存密钥。

## OCR结果复审 API

复审通过 `src/ocr_review.py` 和 `src/ocr_review_service.py` 接入文献库。来源适配器读取正文行或表格物理单元格，记录当前文字、原始OCR、原图哈希、位置及修订版本，再调用配置的 OpenAI 兼容模型服务。

```mermaid
flowchart LR
    A[PaddleOCR-VL识别结果] --> B[正文行与表格来源适配]
    B --> C[OpenAI兼容API复审]
    C --> D[JSON Schema与来源覆盖校验]
    D --> E[逐行或逐格审校任务]
    E --> F[现有审校接口与修订记录]
```

模型端提供 `POST /v1/chat/completions`。复审模型使用以下独立配置，地址和模型名填写实际服务值。API key 写入上述外部 `.env` 或进程环境。

```dotenv
OCR_REVIEW_BASE_URL=http://127.0.0.1:18081/v1
OCR_REVIEW_MODEL=Qwen3-4B-Q4_K_M.gguf
OCR_REVIEW_API_KEY=
OCR_REVIEW_INPUT_MODE=text
OCR_REVIEW_RESPONSE_FORMAT=json_schema
OCR_REVIEW_TIMEOUT=600
OCR_REVIEW_ATTEMPTS=2
OCR_REVIEW_BATCH_SIZE=6
OCR_REVIEW_BATCH_CHARS=1000
OCR_REVIEW_MAX_TOKENS=1800
OCR_REVIEW_MODEL_REVISION=
```

`vision` 模式发送对应原图裁片及坐标变换，适用于支持图像输入的复审模型。`text` 模式执行文字一致性检查，结果记录 `vision_used=false`。结构化响应格式支持 `json_schema`、`json_object` 和 `llama_json`，服务端对三种模式均执行JSON Schema和原文引用校验。更新复审服务后可填写 `OCR_REVIEW_MODEL_REVISION` 标识模型版本。

文献库继续提供本地接口，当前部署端口为18000。

| 接口 | 用途 |
| --- | --- |
| `GET /api/ocr_review` | 查询复审配置状态和支持的来源类型 |
| `POST /api/ocr_review` | 提交后台复审，返回任务ID和排队状态 |
| `GET /api/ocr_review?id=JOB_ID` | 查询进度、建议、来源和审校任务ID |

正文页的提交格式如下。页面ID及修订号可从 `GET /api/pages?manifest=MANIFEST_ID` 获取。

```json
{
  "target_type": "canvas",
  "target_id": "页面ID",
  "expected_revision": 1
}
```

复审表格时将 `target_type` 设为 `graphic_object`，`target_id` 使用表格ID，`expected_revision` 使用 `GET /api/graphics?id=TABLE_ID` 返回的 `revision`。

任务按完整来源分批处理，长文字按偏移切段，并核对模型返回的 `checked_sources` 是否覆盖全部请求。建议包含 `source_id`、`source_kind`、`quote`、`replacement`、`proposed_text`、字符范围、原图位置、问题类型及模型置信值。器号和受保护数值的变更标记为 `protected_change`。原文引用或覆盖范围校验失败时，任务记录失败及原因。

建议以 `applied=false` 写入结果文件，并按正文行或表格单元格生成 `ocr_model_review` 审校任务。`result.review_tasks` 提供来源ID和对应任务ID。正文更正使用既有 `POST /api/review`，带入任务ID、来源 `line_id`、当前页面版本、审校人和依据。表格更正使用 `POST /api/graphic_review` 的 `correct_cell` 操作，带入表格版本、来源 `cell_id`、审校人和依据。更正沿用原有Revision、索引更新及导出逻辑。

进度、来源快照及有效批次缓存保存在文献库 `ocr-review/`、`ocr-review/sources/` 和 `ocr-review/batch-cache/`。相同来源与配置复用任务ID，失败后重新提交会复用已完成的批次。来源文字、图像或修订变化时，查询结果标记为 `stale`。提交复审任务时读取配置文件，模型切换通过配置完成。

## 统一复审工作台

打开 [复审工作台](http://127.0.0.1:18000/#review)，或点击阅览室顶部的同名入口。默认队列展示OCR与表格事项，可按报告、来源和状态筛选，其他类型可从“复审类型”切换查看。左侧选择任务，中间核对原页与结构表，右侧查看建议、填写更正和审校结论。

- “新增人工复审”按报告与PDF物理页选择正文或表格。重复打开同一来源会复用待审的人工任务。
- 表格可切换“原页”和“结构表”，点击结构表单元格选择更正位置。“定位”高亮对应原页区域，定位粒度在图下显示。
- “发起AI复审”使用独立的OpenAI兼容复审配置，展示后台进度和失败重试。完成后点击“查看AI建议”，建议会进入同一个待审队列。历史表格语义建议显示模型与本次覆盖的单元格数量。
- “载入建议”将带替换文字的建议填入人工更正栏。对照原图后填写审校人与依据，再点击“保存并通过”或“拒绝建议”。系统检测和人工事项可使用“排除此项”。
- “打开原页阅览”携带任务、审校人与依据。专用审校入口支持脚注关联、器物属性和表格结构等操作，返回工作台时刷新关联来源。

保存更正与关闭任务在同一数据库事务中执行，并记录修订历史。来源和待审依据发生变化时，提交会要求刷新。切换时提示处理未保存草稿。若导出同步失败，界面显示“审校已保存，导出同步待处理”。

“AI接入配置”提供外部配置文件位置和模板。填写前述 `OCR_REVIEW_BASE_URL`、`OCR_REVIEW_MODEL` 等参数后，点击“检查配置”。2026年11月20日本机已接通Qwen3-4B的文字模式复审，真实来源任务完成4批、23段覆盖校验，生成13项待审建议。受控解码约束每项建议的来源编号和逐字引用，服务端继续检查重复来源、替换文字及来源修订。人工保存流程通过隔离测试库验证。

接口包括 `GET /api/review_workbench`、`GET /api/review_workbench?id=TASK_ID`、`POST /api/review_workbench/create` 和 `POST /api/review_workbench/resolve`。队列参数支持 `manifest`、`scope`、`status`、`origin`、`q`、`offset` 和 `limit`。

## 本地器物视觉定位

Grounding DINO tiny运行于独立CPU环境，通过 `http://127.0.0.1:18083/v1/chat/completions` 提供OpenAI格式的图像定位接口。模型固定到官方仓库revision，下载后记录权重SHA-256。

```powershell
data/processed/models/graphics-runtime/Scripts/python.exe -m venv data/processed/models/grounding-runtime
data/processed/models/grounding-runtime/Scripts/python.exe -m pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cpu
data/processed/models/grounding-runtime/Scripts/python.exe -m pip install -r requirements-grounding.txt
data/processed/models/grounding-runtime/Scripts/python.exe scripts/download_grounding_model.py
data/processed/models/grounding-runtime/Scripts/python.exe scripts/serve_grounding.py --port 18083
```

外部配置使用 `GROUNDING_BASE_URL=http://127.0.0.1:18083/v1`、`GROUNDING_MODEL=grounding-dino-tiny` 和 `GROUNDING_TIMEOUT=240`，需要认证的服务可配置 `GROUNDING_API_KEY`。`GROUNDING_MODEL_REVISION`记录部署权重版本。`scripts/start_table_services.py`同时恢复该服务。

打开图像的“单器物精确切分”，点击“AI定位器物”，选择候选后核对裁框和器号，再保存切片。检测得分由定位模型提供。定位结果保留原图哈希、范围、模型和缓存标识，按当前来源复用。候选进入复审工作台的“图件裁片／AI建议”，通过“核对器物裁框”打开同一编辑器。应用接口为 `GET/POST /api/artifact_grounding`。

阅览服务的 `LOCAL_BOUNDARY_MODE` 支持以下三种模式。可以给不同试验库的启动进程设置不同值进行对照。

| 值 | 处理方式 |
|---|---|
| `guarded`（默认） | 根据已有 OCR 几何识别文字区域，过滤文字候选以及跨器物且夹带文字的大框。 |
| `layout` | 复用与原页图像哈希匹配的逐页 OCR 检查点，限制模型只看图像区域。缺少有效区域时沿用基础边界规则。 |
| `refine` | 在版面分区的基础上，最多选择两个靠近器物候选的文字块，调用 `OCR_BASE_URL` 的本地 OCR 服务复跑。保留文字多边形与两遍转写，转写一致时才用多边形替代粗文字框。分歧可在裁片编辑器中核对。 |

2026年11月20日的真实图版调用耗时5.78秒，产生7个待审裁框。定位召回率、器号对应关系和OCR字符准确率仍需独立人工标注评测。

本机 Grounding DINO 默认使用 `recall` 配置，将候选框阈值由 0.25 调整为 0.15。覆盖图版选区至少 80% 且内部已有至少三个独立小框的候选会被过滤。候选仍需对照原图复核。可在外部配置文件中填写 `GROUNDING_PROFILE=baseline` 恢复原阈值，或填写 `GROUNDING_PROFILE=tiled` 比较整图与重叠分块的结果。当前配置参与缓存判定，切换后会按新配置重新推理。

机评脚本使用人工标注的器物视图框，以 IoU ≥ 0.50 一对一匹配，分别记录命中、漏检、未匹配候选和耗时。输入 JSON 为数组，每项包含 `name`、`image`、`scope` 和 `boxes`，其中 `boxes` 是视图编号与 `[x,y,宽,高]` 的映射。如需复现阅览服务的坐标系，可用 `size` 指定缩放后的宽高。

```powershell
.venv\Scripts\python.exe scripts/evaluate_artifact_grounding.py reports/grounding_tuning_annotations.json --profiles baseline lower line tiled recall --output reports/grounding_tuning_trials.json
```

## 整册格式诊断

新报告可在入库前运行独立的诊断入口。脚本普查每一 PDF 物理页的尺寸、旋转、内置页标签和原生文字层，根据书签提出初始页段。抽样核对页眉、目录、栏数、图表编号和图注位置，所有建议保留原页证据。

```powershell
.venv\Scripts\python.exe scripts/plan_document_format.py "D:\path\report.pdf" --output data/processed/benchmarks/format-trial --layout-runtime data/processed/models/graphics-runtime/Scripts/python.exe --sample-budget 20
```

扫描页可使用 PP-DocLayoutV3 加 RapidOCR 的本机抽样路径。已有 PaddleOCR-VL 结果时，可追加 `--ocr-source <运行目录>`，按原 PDF、物理页和页图哈希复用。`--holdout-pages 35,61,77` 指定排除在归纳样本之外的验证页。对照原图后，可通过 `--validation-labels <JSON>` 提供标注，例如 `{"77":{"columns":1}}`。`--review-model` 使用本机配置的 LLM，最多复核两个证据含糊的书签起点。

`format-plan.md` 提供页段摘要。`format-plan.json` 包含全书普查、来源与逐页依据。`validation.json` 报告留出页检查、证据不足和页段栏数预测。当前入口采用诊断模式，供人工核查和部署验收。

## 单轮本地 LLM 文献复核

对已有规则索引的隔离文献库，运行 `scripts/review_local_document.py`，传入 `--library`、`--manifest` 和 `--model`。默认通过本机 `18081` 服务复核最多 6 个目录节点，每类正文 OCR、图注、器物属性和表格证据最多 2 条。用 `--toc-budget` 和 `--per-family` 调整本轮预算。

文献库的 `llm-round/` 目录包含证据快照、原始模型响应、校验后的建议、覆盖范围和运行清单。目录建议通过本地模型目录视图查看，其他建议进入复审工作台的「全部」分类。规则目录继续作为默认展示。审校人可以在来源专用入口应用修改，并在复审工作台记录裁决。


## 单份文献

```powershell
.venv\Scripts\python.exe scripts/process_document.py "D:\path\report.pdf"
```

输入不需要书名、遗址名或预先标注的正文起始页。默认输出到 `data/processed/library/`：

- `library.db`：独立文献库，不覆盖之前的 `data/processed/humanities_lab.db`。
- `<源哈希-配置哈希>/job.json`：状态、已完成页数和错误类型。
- `pages/*.json`：逐页提取缓存、引擎、耗时及原始文字框。
- `images/*.jpg`：原页渲染；`figures/*.jpg`：图版候选。
- `manifest.json`、`bundles/*.json`、`alto/*.xml`：IIIF、页面数据和 ALTO 4 输出。
- `tables/*.json`：表格候选、单元格文字/坐标及待审标识。
- `quality.json`：质量报告与审校任务。
- `model_stage.json`、`model_cache/`：可选语言模型阶段的结果、缓存和有界 API 用量。

相同文件、相同提取配置使用同一运行目录。失败后重新运行原命令会校验并复用逐页缓存。数据库写入在最终事务内完成，避免留下半卷索引。已经入库的文献再次运行会复用已有记录并重新导出，不清库、不重复导入。

`--max-pages N` 仅用于抽样，其配置哈希与全卷不同，因此会成为独立测试记录。`--stop-after N` 可模拟提取阶段中断；去掉该参数再次运行即可续跑。代码和配置规则改变后，正式重建应先做数据库备份，在新库验证结果，不要把已人工校对的数据直接覆盖。

## 全量实机测试

完整考古报告 PDF 不随 Git 仓库分发。运行真实文献集成测试前，将本地原件放入 `docs/考古报告/`；对应文件名与哈希可在探查报告中核对。数据库、页图缓存和模型权重也不会随代码推送。

```powershell
.venv\Scripts\python.exe scripts/benchmark_corpus.py --output data/processed/library
.venv\Scripts\python.exe scripts/verify_library.py
.venv\Scripts\python.exe -m pytest tests -q
```

批处理将目录中全部 PDF 送入同一条通用流程，使用文件名作为临时显示名，不使用报告专属页码偏移或正文模板。`corpus_results.json` 记录逐份状态和运行时间。`verify_library.py` 检查所有已入库文献的页数、原文件哈希、外键、文字框范围、图像与导出文件，但**不把这些结构检查当作 OCR 或实体语义准确率**。

## 本地语言模型

本地语言模型通过独立 HTTP 服务运行，实体、属性和目录阶段使用 OpenAI 兼容的 `POST /v1/chat/completions`。在一个终端启动推理服务，再在另一个终端启动阅览室或处理任务。

```powershell
.venv\Scripts\python.exe scripts/serve_model.py --model data/processed/models/Qwen3-4B-Q4_K_M.gguf --port 18081
.venv\Scripts\python.exe scripts/serve_library.py --library data/processed/library --port 18000
```

本机部署地址为 [阅览室](http://127.0.0.1:18000) 和 [模型列表](http://127.0.0.1:18081/v1/models)。`serve_model.py` 默认使用4线程、8192上下文及本机回环地址，可通过参数设置模型、端口、线程和上下文。

`LOCAL_LLM_RESPONSE_FORMAT` 可设为 `json_schema`、`llama_json` 或 `json_object`。默认的 `json_schema` 使用 OpenAI 格式，由推理服务入口转换为底层 Schema 约束。应用端继续校验结构与逐字证据。兼容服务可配置 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` 和 `LLM_RESPONSE_FORMAT`，已有 DeepSeek 配置也可读取。模型服务只接受已部署的模型名，换用其他权重后应同步更新模型别名和配置。

```powershell
.venv\Scripts\python.exe scripts/download_local_model.py
# 需要更高质量时对比 4B 的 4-bit 量化版本
.venv\Scripts\python.exe scripts/download_local_model.py --repo Qwen/Qwen3-4B-GGUF --file Qwen3-4B-Q4_K_M.gguf
.venv\Scripts\python.exe scripts/enrich_models.py --library data/processed/library
```

下载使用官方模型仓库固定 revision，完成后校验 LFS SHA-256，模型文件不纳入 Git。0.6B 是速度基线，实际抽样已发现实体漏提与类型判断错误，不能把“能输出 JSON”视为质量通过。4B 或 API 仍需要相同来源约束及样本评测。

模型阶段只处理有领域线索的有限数量文本块，配置控制每份文献的上限。其余候选在 `remaining_candidates` 中明确记录；规则结果依然保留。模型实体区分候选与已审结果，保留类型、逐字原文位置及来源锚点。重跑模型阶段使用缓存，避免重复调用。

## 器物属性增量补填

已有编号索引可继续补充器类、型式、材质、明确年代、纹饰和尺寸：

```powershell
.venv\Scripts\python.exe scripts/enrich_artifacts.py --dry-run
.venv\Scripts\python.exe scripts/enrich_artifacts.py
```

命令先备份数据库，随后按标本绑定属性，生成有出处的字段候选。无冲突值以待审状态填入器物字段；冲突和既有人工填写不会被自动覆盖。可选模型阶段通过 `--models --max-model-units 5` 显式开启。

操作与审校方式详见 [器物属性工作流](artifact_attribute_workflow.md)。

## 阅览与审校

```powershell
.venv\Scripts\python.exe scripts/serve_library.py --library data/processed/library
```

打开 [本地阅览室](http://127.0.0.1:8000)。可切换文献、跳页、检索中文和器物编号、点击文字行高亮原页，查看审校任务及导出文件。

审校保存要求审校人、依据和当前页面版本；过期版本返回冲突，避免覆盖其他人的修改。原始 `raw_ocr` 保留，校对文本另存；编号/尺寸等受保护内容的修改要求详细说明。文字、全文检索、注释、索引与导出随审校更新，并记录 Revision。

服务默认仅监听本机。当前提供原尺寸图像及像素区域裁切，IIIF Image API 宣告 level0，不宣称完整 level2 能力。默认地址为 `http://127.0.0.1:8000/iiif`；使用其他端口时，生成阶段也需通过 `--base-url` 设置一致地址。

## 编号核查与比对标注

检索结果以线图作为主图，正文、图注、表格、脚注和标题带来源标签。历史段落中的编号型图注还会结合括号内器号识别。标签仍依赖既有版面与图注证据，可通过原页核验。

“编号问题”分页展示同号记录中的器类、出土单位、层位或属性候选冲突，可按当前检索词和卷次筛选。在器物的“属性、编号与证据”或问题清单中打开“校订编号”，填写校订号、同号消歧标记、审校人和依据。相同消歧标记用于跨卷关联。

校订保存于器物元数据，界面和 `artifacts.json` 同时提供原书编号与校订编号。搜索支持两种编号，保存同步刷新跨卷缓存并导出器物数据。修订带版本检查与历史记录，可撤销最近一次修改。当前编辑粒度为一个器物档案，同档案内的多件器物仍需后续拆分工具。

自由比对画布每张卡片提供“箭头”“撤销箭头”和“删除箭头”。启用箭头后拖动画线，拖动端点调整位置。坐标绑定图像，随缩放、镜像和卡片尺寸变化同步。比对卡片及箭头保存在当前浏览器的本地存储中。

图版详情现在直接显示裁切区。用“画框裁切”拖出新框，切换到“选择／拖拽”后可点击候选框和编号、移动裁框或拖动四角缩放。已保存裁片可以拖回图上调整，或拖入比对区继续比对。切片保存后会保留原图坐标、修订记录和已确认的图注条目。

点候选框内部或图下候选列表可载入裁框。图上的编号徽标与右侧图注同步高亮，可从右侧直接定位图注条目，在器号唯一时打开器物档案。把右侧当前裁片预览或已保存裁片拖到“拖到这里，打开比对台”，即可在比对台使用该图。当前裁片可以先加入比对，正式入库仍由“保存裁片”完成。

当整图 OCR 漏掉图注中已有的编号时，系统会放大器物轮廓下方的小区域复读。比例尺校验横线、两端刻线、零点和带单位的终点读数。比对画布仅在裁片旁绘制校准刻度，刻度随裁片缩放。

图注续行以“（1/2）”等页段标记起首时，仍会读取其后的分项编号。整图区漏检的标签也会从独立小字形复读，包括处于分离视图之间的号码；只有能与图注和附近线稿位置对应的唯一读数才会补入。

如果同图分项图注从 1 连续编号，只有 1 未读出，其他编号均与唯一轮廓和排列顺序吻合时，工作台会检查是否只剩一个位于序列首位的线稿轮廓。符合条件时会显示“1?”和“版面反推，待核对”。有多个候选或其他编号有歧义时，保留未判定状态。

图像类型按当前裁框判断。明显色彩支持照片，浅底低饱和轮廓支持线图。灰阶特征和目录类型可补足判断，证据不足时由审校人选择。混排图版可以为每个裁片分别指定类型。

图中编号优先读取原文文字层或照片下方的编号图注。嵌进线图的编号用本地 OCR 在重叠窗口中识别。候选编号须出现在同一图版的分项图注中，并与裁框下沿及横向位置吻合。位置接近或编号未识别时，可以在同图的编号列表手动指定。保存后保留图版 ID、图注编号、原文内容与可用的原文行 ID。

在线图上运行 AI 定位时，默认配置还会从有效编号向上查找线条轮廓。补检校验裁框与编号距离、轮廓连通性和图像类型，并与视觉模型候选去重。同一器物的上下视图有可见连接线时，可以补出上方视图。绿色虚线表示编号补检候选，仍须人工选择和保存。

保存时校验原图和裁片版本。确认的裁片在检索主图中优先展示，器物导出记录包含 `image_regions`。

结构化表格详情中的“与正文核对”按明确器号绑定行，使用有出处的正文尺寸与表格同名尺寸比较。单位换算复用属性工作流，编号歧义和缺少单位时保留待核查状态。探方与遗迹统计表还按完整单位编号关联同一报告体系内的正文，证据保留逐字引用、页码、字符偏移和原图位置。展开单位后可跳转原文，器物、层位与数值对应关系交由审校确认。接口为 `GET /api/table_alignment?id=<图表ID>`。

## Agent试验

PAI Agent SDK 在独立环境中运行，使用本机模型 API 与检索工具完成器号核查。

```powershell
.venv\Scripts\python.exe -m venv data/processed/models/agent-runtime
data/processed/models/agent-runtime/Scripts/python.exe -m pip install -r requirements-agent.txt
data/processed/models/agent-runtime/Scripts/python.exe scripts/check_artifact_agent.py --query "T20D2∶314"
```

器物卡片提供“Agent核查（试验）”。任务先调用检索工具，再通过 Schema 约束选择差异类型和来源对，界面使用已检索原文生成核查条目。任务限3次模型请求、2次工具调用和240秒总时限，结果及来源存入文献库的 `agent_runs/`。关闭窗口后可通过同一器物档案重新连接正在运行的任务。

Agent任务绑定当前器物档案及报告体系，同号消歧后的记录各自检索。运行期间原文或编号版本变化会提示重跑。条目为待审候选，实机试跑仍出现来源配对与差异类型误报，需核验原文。

本地视觉Grounding已接入器物切片编辑器和复审工作台。轮廓分割、定位召回率及OCR换模准确率仍需后续模型与独立标注评测。表格部署记录见 [2026-11-15 部署记录](../reports/phased_deployment_2026-11-15.md)。

## 备份恢复

```powershell
.venv\Scripts\python.exe scripts/backup_library.py "D:\backup\library-2026-10-30.db"
```

脚本通过 SQLite backup API 生成一致快照并验证完整性，拒绝覆盖已有备份。数据库、运行目录中的原页/图版和外部配置应分别备份；密钥按用户自己的凭据备份方式保存。恢复时先停服务，将备份复制到新的库目录，并恢复对应运行文件，再以 `--library` 指向该目录启动验证。

2026年11月20日部署时发现旧WAL日志与主库不匹配。已保存原数据库、WAL及SHM副本，校验完整主库后隔离旧日志，恢复35,240项原有任务和10,975条修订记录。恢复证据位于 `data/processed/services/db-recovery-20261120/`，部署后的数据库备份为 `data/processed/library/backups/final-deployment-20261120.db`。阅览服务启动时执行SQLite快速完整性检查。

## 当前边界

新扫描文献已加入独立的本地模型目录审查阶段，默认有界处理候选，结果以待审预览保存；缺少权重时保留规则目录，目录阶段不使用云端回退。配置、手动审查命令和目录来源切换见 [本地目录工作流](local_toc_workflow.md)，真实模型试跑见 [2026-11-06 部署记录](../reports/local_toc_deployment_2026-11-06.md)。

图版连接区域与扫描表格网格是候选结果，存在拆分/合并错误，需要抽查；未可靠定位的图版有明确待审标识。无框表格、罕见字、模糊标本号和复杂跨页关系不能以自动成功掩盖。API 不可用、预算耗尽或结果未通过证据校验时，保留本地结果并进入审校，不伪造补全。
