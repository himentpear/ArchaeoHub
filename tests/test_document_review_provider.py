import json
from threading import Event

import pytest

from src.db.models import AltoLine, Canvas
from src.db.session import get_session
from src import document_review_service as review
from test_ocr_review import library


@pytest.mark.parametrize(
    "mode,expected_local,expected_provider",
    [
        ("local_only", [["heading", "caption"], ["ocr", "doubt"]], []),
        ("hybrid", [["heading", "caption"], ["ocr", "doubt"]], [["doubt"]]),
        ("provider_only", [], [["heading", "caption"]]),
    ],
)
def test_review_routing_preserves_evidence(library, monkeypatch, mode, expected_local, expected_provider):
    engine, directory, ids = library
    with get_session(engine) as session:
        manifest_id = session.get(Canvas, ids["canvas"]).manifest_id
        original = session.get(AltoLine, ids["line"]).raw_ocr
    sources = [
        {"id": "heading", "family": "toc", "quote": "二、堆积与产品", "outline_match": True},
        {"id": "caption", "family": "toc", "quote": "图一六 各类产品图", "block_type": "caption"},
        {"id": "ocr", "family": "ocr", "quote": "参见图二二", "normalized": "参见图二二"},
        {"id": "doubt", "family": "ocr", "quote": "残缺文字"},
    ]
    monkeypatch.setattr(review, "_snapshot", lambda *_: {"sources": sources, "coverage": {}})
    monkeypatch.setattr(review, "_local", lambda: review.OpenAIEndpoint("http://127.0.0.1:18081/v1", "local"))
    calls = {"local": [], "provider": []}
    def complete(endpoint, batch, archive):
        name = "local" if endpoint.model == "local" else "provider"
        calls[name].append([e["id"] for e in batch])
        archive({"mock": name})
        return {source["id"]: {"decision": "verify_source", "reason": "图二二未在文本中出现" if
                               source["id"] == "ocr" else "需核实"} for source in batch}
    monkeypatch.setattr(review, "_exchange", complete)
    service = review.DocumentReviewService(engine, directory)
    try:
        settings = service.save({"mode": mode, "api_key": "test-only", "max_calls": 1})
        assert settings["has_key"] and "api_key" not in settings
        assert "test-only" not in service.settings_path.read_text(encoding="utf-8")
        if mode != "local_only":
            with pytest.raises(ValueError, match="确认"):
                service.start(manifest_id, False)
        run = service.start(manifest_id, mode != "local_only")
    finally:
        service.close()
    result = service.get(run["id"])
    assert service.recent(manifest_id) == result
    assert result["provider_calls"] == len(expected_provider)
    assert calls == {"local": expected_local, "provider": expected_provider}
    assert result["status"] == ("partial" if mode == "provider_only" else "completed")
    assert result["approval"] == "pending_human_review"
    assert result["items"][0]["suggestion"]["decision"] == "supported"
    assert result["items"][1]["suggestion"]["decision"] == "excluded"
    if mode != "provider_only":
        assert "模型缺失理由作废" in result["items"][2]["rule"]["reason"]
    assert [item["source"] for item in result["items"]] == sources
    with get_session(engine) as session:
        assert session.get(AltoLine, ids["line"]).raw_ocr == original


def test_key_is_bound_to_the_saved_address_and_not_reloaded(tmp_path):
    service = review.DocumentReviewService(None, tmp_path)
    try:
        assert service.save({"api_key": "test-only"})["has_key"]
        assert service.save({"model": "alternate", "base_url": "http://10.129.242.220:3000/"})["has_key"]
        assert not service.save({"base_url": "http://127.0.0.1:9999"})["has_key"]
        assert service.save({"api_key": "other-key"})["has_key"]
        assert not service.save({"clear_key": True})["has_key"]
        assert service.save({"api_key": "other-key"})["has_key"]
    finally:
        service.close()
    replacement = review.DocumentReviewService(None, tmp_path)
    try:
        assert not replacement.configuration()["has_key"]
        assert replacement.configuration()["base_url"] == "http://127.0.0.1:9999/v1"
    finally:
        replacement.close()


def test_malformed_provider_output_remains_pending(library, monkeypatch):
    engine, directory, ids = library
    with get_session(engine) as session:
        manifest_id = session.get(Canvas, ids["canvas"]).manifest_id
    snapshot = {"sources": [{"id": "ocr", "family": "ocr", "quote": "原文"}], "coverage": {}}
    monkeypatch.setattr(review, "_snapshot", lambda *_: snapshot)
    running = Event()
    finish = Event()

    def malformed(*_args, **_kwargs):
        running.set()
        assert finish.wait(5)
        return {"choices": [{"message": {"content": json.dumps({"decisions": [
            {"id": "unrequested", "decision": "supported", "reason": "无关"}
        ]})}}]}
    monkeypatch.setattr(review.OpenAIEndpoint, "complete", malformed)
    service = review.DocumentReviewService(engine, directory)
    try:
        service.save({"mode": "provider_only", "api_key": "test-only"})
        run = service.start(manifest_id, True)
        assert running.wait(5)
        assert service.get(run["id"])["status"] == "running"
        with pytest.raises(ValueError, match="正在运行"):
            service.start(manifest_id, True)
    finally:
        finish.set()
        service.close()
    result = service.get(run["id"])
    assert result["status"] == "partial"
    assert "provider" not in result["items"][0]
    assert result["items"][0]["suggestion"]["decision"] == "verify_source"
