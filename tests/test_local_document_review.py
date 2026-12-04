"""Source preservation and bounded local document review regressions."""

import json

from src.db.models import AltoLine, Canvas, ReviewTask
from src.db.session import get_session
from src.local_document_review import run_local_followups
from test_ocr_review import library


def test_local_followup_archives_model_output_without_rewriting_ocr(library):
    engine, directory, identifiers = library
    with get_session(engine) as session:
        page = session.get(Canvas, identifiers["canvas"])
        manifest_id = page.manifest_id
        line = session.get(AltoLine, identifiers["line"])
        line.raw_ocr = "第 $ ^{①} $层"
        line.normalized_ocr = line.content_text = "第①层"

    class Model:
        base_url = "http://127.0.0.1:18081/v1"
        calls = 0

        def complete(self, messages, *, schema, max_tokens, on_response):
            self.calls += 1
            ids = schema["properties"]["decisions"]["items"]["properties"]["id"]["enum"]
            decisions = [{"id": alias, "decision": "supported", "reason": "保留原始转写"} for alias in ids]
            answer = {"choices": [{"message": {"content": json.dumps({"decisions": decisions})}}]}
            on_response(answer)
            return answer

    model = Model()
    first = run_local_followups(engine, manifest_id, directory / "review", model, model_identity={"name": "fixture"})
    second = run_local_followups(engine, manifest_id, directory / "review", model, model_identity={"name": "fixture"})
    assert first["proposals"] and second["cached"] and model.calls == len(first["raw_responses"])
    assert all((directory / "review" / response).is_file() for response in first["raw_responses"])
    with get_session(engine) as session:
        line = session.get(AltoLine, identifiers["line"])
        assert (line.raw_ocr, line.content_text, line.approved_text) == ("第 $ ^{①} $层", "第①层", None)
        for proposal in first["proposals"]:
            assert not proposal["applied"]
            assert session.get(ReviewTask, proposal["review_task_id"]).status == "pending"
