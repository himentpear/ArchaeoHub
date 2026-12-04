"""Source-linked sample review with a per-library OpenAI-compatible provider."""

import json
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from jsonschema import ValidationError

from src.db.models import Manifest
from src.db.session import get_session
from src.ingest.page_pipeline import atomic_json
from src.local_document_review import (
    DECISIONS, FAMILIES, FAMILY_LABELS, SYSTEM_PROMPT, collect_followups, validate_decisions,
)
from src.model_api import OpenAIEndpoint
from src.settings import load_settings
from src.toc_structure import _select_nodes, collect_snapshot

DEFAULTS = {
    "mode": "local_only", "base_url": "http://10.129.242.220:3000/v1",
    "model": "deepseek-v4-pro", "format": "json_object", "max_calls": 3,
}
MODES = ("local_only", "hybrid", "provider_only")
LABELS = {"toc": "目录标题", **FAMILY_LABELS}
REVIEW_QUESTIONS = {
    "toc": "本批只判断 quote 能否作为章节标题。参考版面类型、编号与上下文。图注文字完整也不能作为章节标题。",
    "ocr": ("本批只判断规范化是否忠于原始 OCR。quote 是原始 OCR，normalized 是规范化 OCR。"
            "两字段文字完全相同时，规范化没有改变文字，必须判为 supported。"),
    "figure": "本批只判断图注是否支持给定的器号。共用图注不能证明图中每个视图的独立对应关系。",
    "attributes": "本批只判断原句是否支持给定器号的该项属性。句中同时出现多个器号时，核对实际指代。",
    "table": "本批只判断原始单元格文字能否在给定表头下解释。缺少单位或表头范围时需人工核对。",
}
SYNTHETIC = [{"id": "1", "family": "ocr", "quote": "第①层为灰色土。", "normalized": "第①层为灰色土。"}]
MISSING_FIGURE = re.compile(r"(图(?:版)?[一二三四五六七八九十百〇零0-9]+)\s*(?:未|没有)(?:在(?:原文|文本|证据)中)?出现")
FIGURE_TITLE = re.compile(r"^图(?:版)?[一二三四五六七八九十百〇零0-9]+[\s.．、：:]")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _config(data):
    mode, base, model, fmt, max_calls = (data[field] for field in DEFAULTS)
    if mode not in MODES or fmt not in ("json_object", "json_schema"):
        raise ValueError("请选择有效的复核模式和返回格式")
    if not isinstance(base, str) or not isinstance(model, str):
        raise ValueError("请填写 API 地址与模型名")
    base, model = base.strip().rstrip("/"), model.strip()
    parsed = urlsplit(base)
    if len(base) > 512 or not parsed.hostname or not model or len(model) > 200:
        raise ValueError("请填写有效的 API 地址与模型名")
    if any(character.isspace() for character in base) or "\\" in base:
        raise ValueError("API 地址包含无效字符")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("API 地址端口无效") from None
    if not parsed.path:
        base += "/v1"
    OpenAIEndpoint(base, model, response_format=fmt)
    if type(max_calls) is not int or not 1 <= max_calls <= 12:
        raise ValueError("每轮 API 调用上限为 1 至 12 次")
    return dict(zip(DEFAULTS, (mode, base, model, fmt, max_calls)))


def _provider(config, key):
    return OpenAIEndpoint(config["base_url"], config["model"], key, config["format"],
                          timeout=90, trust_env=False)


def _local():
    settings = load_settings()
    base = settings.get("LOCAL_LLM_BASE_URL") or settings.get("LOCAL_TOC_BASE_URL") or "http://127.0.0.1:18081/v1"
    if urlsplit(base).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("本地复核模型必须使用回环地址")
    return OpenAIEndpoint(
        base, settings.get("LOCAL_LLM_MODEL") or settings.get("LOCAL_TOC_MODEL") or "Qwen3-4B-Q4_K_M.gguf",
        settings.get("LOCAL_LLM_API_KEY") or settings.get("LOCAL_TOC_API_KEY"),
        settings.get("LOCAL_LLM_RESPONSE_FORMAT") or settings.get("LOCAL_TOC_RESPONSE_FORMAT") or "json_schema",
        timeout=150, trust_env=False,
    )


def _normalized(value):
    return "".join(unicodedata.normalize("NFKC", value).split())


def _snapshot(engine, library, manifest_id):
    inventory_path = library / "source-inventory.json"
    inventory = _read(inventory_path) if inventory_path.is_file() else {}
    outline = {
        (page, _normalized(title)) for _, title, page in inventory.get("pdf_outline", [])
    } if inventory.get("manifest_id") == manifest_id else set()
    with get_session(engine) as session:
        frame = collect_snapshot(session, manifest_id)
        titles, eligible = _select_nodes(frame, 6)
        groups = collect_followups(session, manifest_id)
    sources = [{
        **entry, "id": "toc:" + entry["block_id"], "family": "toc", "bbox": entry["xywh"],
        "outline_match": (entry["scan_index"], _normalized(entry["title"])) in outline
        and _normalized(entry["title"]) in _normalized(entry["source_text"]),
    } for entry in titles]
    sources.extend(entry for family in FAMILIES for entry in groups[family][:2])
    return {
        "source_digest": frame["source_digest"], "sources": sources,
        "coverage": {"toc": {"eligible": eligible, "selected": len(titles)},
                     **{family: {"eligible": len(groups[family]), "selected": min(len(groups[family]), 2)}
                        for family in FAMILIES}},
    }


def _exchange(endpoint, sources, on_response=None):
    samples = []
    by_alias = {}
    for index, source in enumerate(sources, 1):
        alias = str(index)
        by_alias[alias] = source["id"]
        sample = {"id": alias, "family": LABELS[source["family"]], "quote": source["quote"][:180]}
        for key in ("title", "block_type", "rule_level", "context_before", "context_after",
                    "normalized", "code", "codes", "field", "value", "header"):
            if source.get(key) is not None:
                value = source[key]
                sample[key] = value[:180] if isinstance(value, str) else value
        samples.append(sample)
    count = len(samples)
    schema = {
        "type": "object", "additionalProperties": False, "required": ["decisions"],
        "properties": {"decisions": {"type": "array", "minItems": count, "maxItems": count, "items": {
            "type": "object", "additionalProperties": False, "required": ["id", "decision", "reason"],
            "properties": {"id": {"enum": list(by_alias)}, "decision": {"enum": list(DECISIONS)},
                           "reason": {"type": "string", "minLength": 1, "maxLength": 80}},
        }}},
    }
    answer = endpoint.complete([
        {"role": "system", "content": SYSTEM_PROMPT + (
            " " + REVIEW_QUESTIONS[sources[0]["family"]] +
            "仅输出 JSON 对象，格式为 {\"decisions\":[{\"id\":\"给定ID\","
            "\"decision\":\"supported\",\"reason\":\"简短理由\"}]}。"
        )},
        {"role": "user", "content": json.dumps(samples, ensure_ascii=False) + "\n/no_think"},
    ], schema=schema, max_tokens=800, on_response=on_response,
       extra={"reasoning_effort": "none"} if endpoint.model == "deepseek-v4-pro" else None)
    decisions = validate_decisions(answer["choices"][0]["message"]["content"], samples, schema)
    return {by_alias[item["id"]]: {"decision": item["decision"], "reason": item["reason"]} for item in decisions}


def _problem(error):
    if isinstance(error, (ValidationError, ValueError)):
        return "模型返回格式或证据编号未通过校验"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "请求超时"
    match = re.fullmatch(r"Model endpoint returned HTTP (\d{3})", str(error))
    if match:
        return "API 返回 HTTP " + match[1]
    return "请求失败，检查 API 地址或模型服务"


def _rule(item):
    source = item["source"]
    if source.get("outline_match"):
        return {"decision": "supported", "reason": "同一物理页的 PDF 书签与原文标题一致"}
    if (source["family"] == "toc" and source.get("block_type") == "caption"
            and FIGURE_TITLE.match(source["quote"])):
        return {"decision": "excluded", "reason": "版面判为图注且以图号开头，建议从目录候选排除"}
    local = item.get("local")
    if local and source["family"] == "ocr":
        match = MISSING_FIGURE.search(local["reason"])
        if match and all(match[1] in source.get(key, "") for key in ("quote", "normalized")):
            return {"decision": "verify_source", "reason": "原始与规范化 OCR 均含该图号，模型缺失理由作废，待人工核对"}
    return None


class DocumentReviewService:
    def __init__(self, engine, library: Path):
        self.engine, self.library = engine, library
        self.directory = library / "document-review"
        self.settings_path = self.directory / "settings.json"
        self._lock = Lock()
        self._workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-review")
        self._active = None
        self._key = ""

    def close(self):
        self._workers.shutdown(wait=True)

    def _saved(self):
        return _config({**DEFAULTS, **(_read(self.settings_path) if self.settings_path.is_file() else {})})

    def configuration(self):
        with self._lock:
            return {**self._saved(), "has_key": bool(self._key)}

    def save(self, body):
        with self._lock:
            current = self._saved()
            config = _config({**current, **{field: body[field] for field in DEFAULTS if field in body}})
            key = body.get("api_key", "")
            if not isinstance(key, str) or len(key) > 2048:
                raise ValueError("API Key 格式无效")
            key = key.strip()
            if key and (not key.isascii() or any(not 33 <= ord(ch) <= 126 for ch in key)):
                raise ValueError("API Key 格式无效")
            if body.get("clear_key") is True:
                key = ""
            elif not key and current["base_url"] == config["base_url"]:
                key = self._key
            atomic_json(self.settings_path, config)
            self._key = key
            return {**config, "has_key": bool(key)}

    def test(self, *, completion=False):
        with self._lock:
            endpoint = _provider(self._saved(), self._key)
        try:
            if completion:
                decision = _exchange(endpoint, SYNTHETIC)["1"]
                if decision["decision"] != "supported":
                    return {"ok": False, "message": "接口已响应，模型未通过固定文字样本校验"}
                return {"ok": True, "message": "合成样本推理与结构校验通过", "model": endpoint.model}
            headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
            response = httpx.get(endpoint.base_url + "/models", headers=headers, timeout=10, trust_env=False)
            if response.status_code != 200:
                return {"ok": False, "status_code": response.status_code,
                        "message": f"模型列表返回 HTTP {response.status_code}"}
            models = [entry["id"] for entry in response.json()["data"][:200]
                      if isinstance(entry.get("id"), str)]
            return {"ok": True, "status_code": 200, "models": models, "message": "模型列表可用"}
        except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError, ValidationError, KeyError, TypeError) as error:
            return {"ok": False, "message": _problem(error)}

    def get(self, identifier):
        try:
            path = self.directory / str(UUID(identifier)) / "result.json"
        except (ValueError, TypeError, AttributeError):
            raise LookupError("Review run not found") from None
        if not path.is_file():
            raise LookupError("Review run not found")
        with self._lock:
            result = _read(path)
            if result["status"] == "running" and self._active != result["id"]:
                result["status"] = "interrupted"
        return result

    def _recent_path(self, manifest_id):
        return self.directory / "recent" / (sha256(manifest_id.encode()).hexdigest() + ".json")

    def recent(self, manifest_id):
        path = self._recent_path(manifest_id)
        return self.get(_read(path)["id"]) if path.is_file() else None

    def start(self, manifest_id, allow_provider):
        if not isinstance(manifest_id, str) or not manifest_id:
            raise ValueError("请选择复核报告")
        with get_session(self.engine) as session:
            if session.get(Manifest, manifest_id) is None:
                raise LookupError("Review manifest not found")
        with self._lock:
            config = self._saved()
            if config["mode"] != "local_only" and (allow_provider is not True or not self._key):
                raise ValueError("请配置 API Key 并确认允许发送本轮摘录")
            if self._active:
                raise ValueError("已有抽样复核正在运行")
            result = {"id": str(uuid4()), "manifest_id": manifest_id, "status": "running",
                      "mode": config["mode"], "provider_calls": 0, "approval": "pending_human_review"}
            directory = self.directory / result["id"]
            atomic_json(directory / "result.json", result)
            atomic_json(self._recent_path(manifest_id), {"id": result["id"]})
            self._active = result["id"]
            self._workers.submit(self._run, directory, result, config, self._key)
            return result

    def _run(self, directory, initial, config, key):
        result = dict(initial)
        try:
            frame = _snapshot(self.engine, self.library, initial["manifest_id"])
            atomic_json(directory / "source.json", frame)
            entries = [{"source": source} for source in frame["sources"]]
            mode = config["mode"]
            result.update(coverage=frame["coverage"], items=entries, errors=[])
            local = _local() if mode != "provider_only" else None
            provider = _provider(config, key) if mode != "local_only" else None
            if local:
                result["local_model"] = local.identity
            if provider:
                result["provider_model"] = provider.identity

            def exchange(endpoint, label, items):
                raw_path = directory / f"{label}-{items[0]['source']['family']}-{entries.index(items[0])}.json"
                try:
                    decisions = _exchange(endpoint, [item["source"] for item in items],
                                          lambda response: atomic_json(raw_path, response))
                    for item in items:
                        item[label] = decisions[item["source"]["id"]]
                except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError, ValidationError, KeyError, TypeError) as error:
                    for item in items:
                        item[label + "_error"] = _problem(error)
                    result["errors"].append({"stage": label, "message": _problem(error)})

            for family in LABELS:
                batch = [item for item in entries if item["source"]["family"] == family]
                if not batch:
                    continue
                if local:
                    exchange(local, "local", batch)
                for item in batch:
                    rule = _rule(item)
                    if rule:
                        item["rule"] = rule
                if not provider:
                    continue
                selected = batch if mode == "provider_only" else [
                    item for item in batch if "rule" not in item and item.get("local", {}).get("decision")
                    in {"verify_source", "insufficient"}
                ]
                if selected and result["provider_calls"] < config["max_calls"]:
                    result["provider_calls"] += 1
                    exchange(provider, "provider", selected)
                elif selected:
                    for item in selected:
                        item["provider_error"] = "已达到本轮服务商调用上限"
            for item in entries:
                item["suggestion"] = item.get("rule") or item.get("provider") or item.get("local") or {
                    "decision": "verify_source", "reason": "本轮无有效模型意见，待人工核对",
                }
            current = _snapshot(self.engine, self.library, initial["manifest_id"])
            result["status"] = ("stale" if current != frame else
                                "partial" if any("local_error" in item or "provider_error" in item for item in entries)
                                else "completed")
        except Exception as error:
            result.update(status="failed", errors=[{"stage": "run", "message": type(error).__name__}])
        finally:
            try:
                atomic_json(directory / "result.json", result)
            finally:
                with self._lock:
                    self._active = None
