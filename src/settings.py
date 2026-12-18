"""External-only user settings; never serialize secrets into run manifests."""
import os
from pathlib import Path
import yaml

DEFAULT_SETTINGS = Path.home() / ".config/archaeology-digitization/.env"
DEFAULT_HEADING_RULES = Path(__file__).resolve().parent.parent / "configs" / "heading_rules.yaml"

ALL_SETTING_KEYS = (
    "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "ALLOW_CLOUD_FALLBACK",
    "MAX_CLOUD_CALLS_PER_DOCUMENT", "MAX_CLOUD_TOKENS_PER_DOCUMENT", "LOCAL_MODEL_PATH",
    "LOCAL_MODEL_THREADS", "MAX_LOCAL_BLOCKS_PER_DOCUMENT",
    "LOCAL_TOC_ENABLED", "LOCAL_TOC_MODEL_PATH", "MAX_LOCAL_TOC_NODES",
    "LOCAL_TOC_BATCH_SIZE", "MAX_LOCAL_TOC_BATCHES", "LOCAL_TOC_BATCH_TIMEOUT",
    "LOCAL_LLM_BASE_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_RESPONSE_FORMAT",
    "LOCAL_LLM_TIMEOUT", "LOCAL_TOC_BASE_URL", "LOCAL_TOC_MODEL", "LOCAL_TOC_API_KEY",
    "LOCAL_TOC_RESPONSE_FORMAT", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_RESPONSE_FORMAT",
    "OCR_BASE_URL", "OCR_MODEL", "OCR_API_KEY", "OCR_TIMEOUT", "OCR_MAX_TOKENS", "OCR_MAX_PIXELS",
    "OCR_LOCAL_RETRY",
    "OCR_REVIEW_BASE_URL", "OCR_REVIEW_MODEL", "OCR_REVIEW_API_KEY", "OCR_REVIEW_RESPONSE_FORMAT",
    "OCR_REVIEW_INPUT_MODE", "OCR_REVIEW_TIMEOUT", "OCR_REVIEW_ATTEMPTS", "OCR_REVIEW_BATCH_SIZE",
    "OCR_REVIEW_BATCH_CHARS", "OCR_REVIEW_MAX_TOKENS", "OCR_REVIEW_MODEL_REVISION",
    "GROUNDING_BASE_URL", "GROUNDING_MODEL", "GROUNDING_API_KEY", "GROUNDING_TIMEOUT",
    "GROUNDING_MODEL_REVISION", "GROUNDING_PROFILE", "LOCAL_BOUNDARY_MODE",
)

ALLOWED_SETTING_KEYS = frozenset(ALL_SETTING_KEYS)
SECRET_SETTING_KEYS = frozenset({
    "DEEPSEEK_API_KEY",
    "LOCAL_LLM_API_KEY",
    "LOCAL_TOC_API_KEY",
    "LLM_API_KEY",
    "OCR_API_KEY",
    "OCR_REVIEW_API_KEY",
    "GROUNDING_API_KEY",
})


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or not key.strip().replace("_", "").isalnum():
                raise ValueError("Invalid external settings format")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_settings(path: Path | None = None) -> dict:
    path = path or DEFAULT_SETTINGS
    values = _read_env_file(path)
    # Explicit process environment overrides file settings.
    for key in ALL_SETTING_KEYS:
        if key in os.environ:
            values[key] = os.environ[key]
    return values


def public_settings(path: Path | None = None, heading_rules_path: Path | None = None) -> dict:
    path = path or DEFAULT_SETTINGS
    rules_path = heading_rules_path or DEFAULT_HEADING_RULES
    merged = load_settings(path)
    non_secret = {
        key: merged.get(key, "")
        for key in ALL_SETTING_KEYS
        if key not in SECRET_SETTING_KEYS
    }
    secrets_set = {key: bool(merged.get(key)) for key in sorted(SECRET_SETTING_KEYS)}
    env_overrides = sorted(key for key in ALL_SETTING_KEYS if key in os.environ)
    rules_yaml = rules_path.read_text(encoding="utf-8") if rules_path.exists() else ""
    return {
        "path": str(path),
        "values": non_secret,
        "secrets_set": secrets_set,
        "env_overrides": env_overrides,
        "heading_rules_path": str(rules_path),
        "heading_rules_yaml": rules_yaml,
    }


def save_settings(
    updates: dict | None = None,
    clear_keys: list[str] | None = None,
    heading_rules_yaml: str | None = None,
    path: Path | None = None,
    heading_rules_path: Path | None = None,
) -> dict:
    path = path or DEFAULT_SETTINGS
    rules_path = heading_rules_path or DEFAULT_HEADING_RULES
    updates = updates or {}
    clear_keys = clear_keys or []
    if not isinstance(updates, dict):
        raise ValueError("Settings updates must be a JSON object")
    if not isinstance(clear_keys, list):
        raise ValueError("clear_keys must be a list")

    file_values = _read_env_file(path)

    for key in clear_keys:
        if key not in ALLOWED_SETTING_KEYS:
            raise ValueError(f"Unsupported setting key: {key}")
        file_values.pop(key, None)

    for key, raw_val in updates.items():
        if key not in ALLOWED_SETTING_KEYS:
            raise ValueError(f"Unsupported setting key: {key}")
        val = "" if raw_val is None else str(raw_val).strip()
        if "\n" in val or "\r" in val:
            raise ValueError(f"Invalid multiline value for {key}")
        if key in SECRET_SETTING_KEYS:
            if val:
                file_values[key] = val
        else:
            if val:
                file_values[key] = val
            else:
                file_values.pop(key, None)

    if heading_rules_yaml is not None:
        if not isinstance(heading_rules_yaml, str):
            raise ValueError("heading_rules_yaml must be a string")
        parsed = yaml.safe_load(heading_rules_yaml)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("heading_rules"), list):
            raise ValueError("heading_rules.yaml 必须为包含 heading_rules 列表的有效 YAML 对象")
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        rules_path.write_text(heading_rules_yaml, encoding="utf-8")

    path.parent.mkdir(parents=True, exist_ok=True)
    ordered_lines = [
        "# ArchaeoHub external settings (managed by Settings UI; never commit secrets)",
    ]
    seen = set()
    for key in ALL_SETTING_KEYS:
        if key in file_values:
            ordered_lines.append(f"{key}={file_values[key]}")
            seen.add(key)
    for key, val in file_values.items():
        if key not in seen:
            ordered_lines.append(f"{key}={val}")
    path.write_text("\n".join(ordered_lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return public_settings(path, rules_path)
