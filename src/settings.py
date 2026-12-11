"""External-only user settings; never serialize secrets into run manifests."""
import os
from pathlib import Path

DEFAULT_SETTINGS=Path.home()/".config/archaeology-digitization/.env"


def load_settings(path: Path | None = None) -> dict:
    path=path or DEFAULT_SETTINGS
    values={}
    if path.exists():
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line=raw.strip()
            if not line or line.startswith("#"):
                continue
            key,separator,value=line.partition("=")
            if not separator or not key.strip().replace("_","").isalnum():
                raise ValueError("Invalid external settings format")
            values[key.strip()]=value.strip().strip('"').strip("'")
    # Explicit process environment overrides file settings.
    for key in ["DEEPSEEK_API_KEY","DEEPSEEK_BASE_URL","DEEPSEEK_MODEL","ALLOW_CLOUD_FALLBACK",
                "MAX_CLOUD_CALLS_PER_DOCUMENT","MAX_CLOUD_TOKENS_PER_DOCUMENT","LOCAL_MODEL_PATH",
                "LOCAL_MODEL_THREADS","MAX_LOCAL_BLOCKS_PER_DOCUMENT",
                "LOCAL_TOC_ENABLED","LOCAL_TOC_MODEL_PATH","MAX_LOCAL_TOC_NODES",
                "LOCAL_TOC_BATCH_SIZE","MAX_LOCAL_TOC_BATCHES","LOCAL_TOC_BATCH_TIMEOUT"]:
        if key in os.environ:values[key]=os.environ[key]
    for key in ["LOCAL_LLM_BASE_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_RESPONSE_FORMAT",
                "LOCAL_LLM_TIMEOUT", "LOCAL_TOC_BASE_URL", "LOCAL_TOC_MODEL", "LOCAL_TOC_API_KEY",
                "LOCAL_TOC_RESPONSE_FORMAT", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_RESPONSE_FORMAT",
                "OCR_BASE_URL", "OCR_MODEL", "OCR_API_KEY", "OCR_TIMEOUT", "OCR_MAX_TOKENS", "OCR_MAX_PIXELS",
                "OCR_LOCAL_RETRY"]:
        if key in os.environ:
            values[key] = os.environ[key]
    for key in ["OCR_REVIEW_BASE_URL", "OCR_REVIEW_MODEL", "OCR_REVIEW_API_KEY", "OCR_REVIEW_RESPONSE_FORMAT",
                "OCR_REVIEW_INPUT_MODE", "OCR_REVIEW_TIMEOUT", "OCR_REVIEW_ATTEMPTS", "OCR_REVIEW_BATCH_SIZE",
                "OCR_REVIEW_BATCH_CHARS", "OCR_REVIEW_MAX_TOKENS", "OCR_REVIEW_MODEL_REVISION"]:
        if key in os.environ:
            values[key] = os.environ[key]
    for key in ['GROUNDING_BASE_URL', 'GROUNDING_MODEL', 'GROUNDING_API_KEY', 'GROUNDING_TIMEOUT',
'GROUNDING_MODEL_REVISION', 'GROUNDING_PROFILE', 'LOCAL_BOUNDARY_MODE']: 
        if key in os.environ:
            values[key] = os.environ[key]
    return values
