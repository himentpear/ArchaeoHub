# ArchaeoHub Windows 安装预览版

适用于 64 位 Windows，按当前账户安装，不需要管理员权限。版本：0.1.0-preview.1。

1. 安装 64 位 Python 3.11（本版实测版本）；确保安装时启用 py 启动器。Python 官方下载：https://www.python.org/downloads/windows/ 。
2. 下载并运行 ArchaeoHub-0.1.0-preview.1-Windows-x64-Setup.exe。它未做商业证书签名；可先用 Get-FileHash 核对 Release 上的 SHA-256。
3. 从开始菜单打开 ArchaeoHub。首次启动从 PyPI 安装依赖，需要联网；扫描件用 CPU RapidOCR，不依赖另开的 PaddleOCR 服务；主要提供正文行级识别，不承诺扫描表格结构识别。工作台优先使用 Edge 或 Chrome 的独立窗口，未安装时使用默认浏览器。不要关闭启动窗口，否则本地服务也会结束。
4. 将 PDF 拖入工作台，确认后开始导入。预览版带本地工作台、报告原页、总库和统一复审入口；不附带外部模型服务或云 API 配置。

程序默认使用本地回环地址。报告库默认位于 %LOCALAPPDATA%\ArchaeoHub\library，不随卸载删除；安装包不包含任何报告、正文缓存、正式数据库、模型权重或 API 密钥。先从 Windows「已安装的应用」卸载前请退出工作台和启动窗口。

这是研究预览版，不代表整卷 OCR 或器物拆分准确率通过验收，不能代替人工复审。未做外部单位环境兼容性或代码签名验证。

构建：在 Windows PowerShell 运行 packaging\Build-Windows.ps1 并指定全新的 -OutputDirectory；脚本使用 Windows 自带 .NET Framework 编译器。此标签是安装包对应的独立客户端快照，不改动 main。
