import copy
import json

import fitz
import pytest

from src.evidence_layout import read_page, streams, windows
from src.evidence_review import decide, focus, review, verify


def source(*texts):
    return dict(
        page=7,
        bounds=[0, 0, 600, 800],
        issues=[],
        rows=[
            dict(id=str(n), text=t, box=[30, n * 14, 260, n * 14 + 10], reading="native")
            for n, t in enumerate(texts, 1)
        ],
    )


def fact(src, raw):
    return verify(raw, next(windows(src)), src)


def test_local_anchor_repeated_number_and_split_field():
    src = source("墙高1.23米。", "瓦片宽", "1.23米，高0.08米。")
    one = fact(src, ["1", "Q", "墙", "", "高", "高", "1.23", "", "米", "O", ""])
    two = fact(src, ["2", "Q", "瓦片", "", "宽", "宽", "1.23", "", "米", "O", ""])
    assert {r["id"] for r in two["refs"] if r["role"] in ("value", "unit")} == {"3"}
    assert all(r["page"] == 7 for r in two["refs"])
    decide([one, two], {0: ["keep"], 1: ["keep"]})
    assert one["status"] == two["status"] == "Candidate"


@pytest.mark.parametrize("idx,wrong", [(0, "8"), (3, "西侧"), (6, "23"), (8, "尺"), (10, "疑似")])
def test_missing_role_cannot_be_filled_by_credible_but_incomplete_quote(idx, wrong):
    src = source("器身东侧厚1.23米")
    raw = ["1", "Q", "器身", "东侧", "厚", "厚", "1.23", "", "米", "O", ""]
    raw[idx] = wrong
    assert fact(src, raw)["status"] == "NeedsReview"


def test_cross_line_endpoints_inference_and_tampered_boxes():
    src = source("因而推测乙沟", "东端切破甲坑西", "南角。")
    raw = ["2", "R", "乙沟", "东端", "切破", "切破", "甲坑", "西南角", "", "I", "推测"]
    result = fact(src, raw)
    assert result["status"] == "Located"
    assert [r["quote"] for r in result["refs"] if r["role"] == "object_part"] == ["西", "南角"]
    raw[-1] = ""
    assert fact(src, raw)["status"] == "NeedsReview"
    raw[-1] = "推测"
    src["rows"][2]["box"][2] = 610
    assert fact(src, raw)["reason"] == "invalid_box"


def test_conflict_abstains_until_decisive_verdict():
    src = source("水沟切破土台。")
    a = fact(src, ["1", "R", "水沟", "", "切破", "切破", "土台", "", "", "O", ""])
    b = fact(src, ["1", "R", "土台", "", "切破", "切破", "水沟", "", "", "O", ""])
    for v in ({0: ["keep"], 1: ["keep"]}, {0: ["keep"]}, {0: ["keep"], 1: ["unsure"]}):
        decide([a, b], v)
        assert a["status"] == b["status"] == "NeedsReview"
    decide([a, b], {0: ["keep"], 1: ["reject"]})
    assert [a["status"], b["status"]] == ["Candidate", "Rejected"]
    src = source("甲宽1米。")
    a = fact(src, ["1", "Q", "甲", "", "宽", "宽", "1", "", "米", "O", ""])
    b = dict(a, predicate="高")
    decide([a, b], {0: ["keep"], 1: ["keep"]})
    assert a["reason"] == b["reason"] == "conflict"


def test_zero_router_flags_still_cover_pending():
    old = dict(
        facts=[dict(status="NeedsReview", evidence=[{"id": 7}]), dict(status="NeedsReview", packet="B")],
        outcomes=[dict(id="B", target_ids=["1", "2"])],
    )
    assert set(focus(old, [])) == {"1", "2", "7"}


def test_margins_ocr_and_unresolved_once():
    src = source(*(["甲"] * 25))
    src["rows"].extend(
        [dict(r, id="x" + r["id"], box=[300, r["box"][1], 500, r["box"][3]]) for r in src["rows"]]
    )
    src["rows"].append(dict(src["rows"][0], id="scan", reading="ocr"))
    owners = [i for w in windows(src, resolved=["3"]) for i in w["targets"]]
    assert len(owners) == len(set(owners)) == 50
    assert "3" not in owners and "scan" in owners
    win = next(windows(src, ["12"]))
    assert "13" in {r["id"] for r in win["lines"]}
    assert all(r["id"].isdigit() for r in win["lines"])


def test_physical_table_row_is_not_a_header():
    src = source("编号甲", "宽5米", "编号乙", "宽6米")
    for j, r in enumerate(src["rows"]):
        r.update(table=str(j // 2), column=j % 2)
    assert len(list(streams(src))) == 2
    raw = ["2", "Q", "编号乙", "", "宽", "宽", "5", "", "米", "O", ""]
    assert fact(src, raw)["reason"] == "missing_literal:subject"
    raw[2] = "编号甲"
    assert fact(src, raw)["reason"] == "unproven_header"


def test_blind_input_and_no_writes():
    src = source("桥北端宽2米。")
    calls = []

    def call(stage, system, data, limit):
        calls.append(stage)
        if stage == "judge":
            return dict(status="Completed", data={"verdicts": [[0, "桥北端宽2米", "keep", None]]})
        if stage == "second":
            assert "首轮隐藏标记" not in json.dumps(data, ensure_ascii=False)
        row = ["1", "Q", "桥", "北端", "宽", "宽", "2", "", "米", "O", ""]
        if stage == "first":
            row[-1] = "首轮隐藏标记"
        return dict(status="Completed", data={"windows": [dict(id=0, check=[], facts=[row])]})

    old = copy.deepcopy(src)
    result = review(src, call)
    assert src == old and calls == ["first", "second", "judge"]
    assert result["counts"] == {"Candidate": 1, "NeedsReview": 1}
    assert result["final"][0]["refs"]


@pytest.mark.parametrize(
    "reply,status",
    [
        (dict(status="Failed", data={}), "Failed"),
        (dict(status="Completed", data={}), "NeedsReview"),
        (dict(status="Completed", data={"windows": [dict(id=0, check=[], facts=[])]}), "NoFindings"),
    ],
)
def test_success_is_not_failure(reply, status):
    res = review(source("图像"), lambda *args: reply)
    assert res["first"]["outcomes"][0]["status"] == status
    assert res["final"] == []


def test_real_pdf_geometry():
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 85), "沟底宽", fontname="china-ss")
        page.insert_text((40, 101), "4米。", fontname="china-ss")
        page.insert_text((325, 85), "右栏", fontname="china-ss")
        src = read_page(page)
    assert len(src["rows"]) == 3
    assert sorted(map(len, streams(src))) == [1, 2]


def test_vertical_order_is_read_separately_and_keeps_original_wording():
    src = source("乙台基在甲道路的下方。")

    def call(stage, system, data, limit):
        if stage in ("first", "second"):
            return {
                "status": "Completed",
                "data": {
                    "windows": [
                        {
                            "id": 0,
                            "check": [],
                            "facts": [["1", "R", "乙台基", "", "叠压", "在", "甲道路", "", "", "O", ""]],
                        }
                    ]
                },
            }
        if stage == "orient":
            assert "facts" not in data
            return {
                "data": {
                    "vertical": [
                        {
                            "id": "1",
                            "topic": "乙台基",
                            "reference": "甲道路",
                            "where": "在甲道路的下方",
                            "side": "below",
                        }
                    ]
                }
            }
        if stage == "judge":
            return {"data": {"verdicts": [[0, "仅识别两端", "unsure"]]}}
        return {"data": {"verdicts": [[0, "乙在下", "reject"], [1, "keep", "甲在上"]]}}

    result = review(src, call)
    a, b = result["final"]
    assert a["status"] == "Rejected" and b["status"] == "Candidate"
    assert b["subject"] == "甲道路" and b["value"] == "乙台基"
    assert b["raw_predicate"] == "在甲道路的下方"


def test_grader_never_counts_pending_or_rewritten_quotes():
    from scripts.evaluate_evidence import eligible

    src = source("石块厚3厘米")
    f = fact(src, ["1", "Q", "石块", "", "厚", "厚", "3", "", "厘米", "O", ""])
    result = {"source": src, "final": [f]}
    assert eligible(src, result) == []
    f["status"] = "Candidate"
    assert len(eligible(src, result)) == 1
    f["refs"][0]["quote"] = "薄"
    with pytest.raises(ValueError, match="Broken reference"):
        eligible(src, result)


def test_budget_stops_before_request_and_never_saves_key(tmp_path):
    from scripts.review_evidence import Caller, Meter

    meter = Meter(tmp_path / "ledger.json", 800)
    client = Caller("example", "never-save-this-string", meter, tmp_path)
    assert client("first", "test", {}, 1000)["reason"] == "budget"
    assert not meter.entries
    charge = meter.reserve("example", "first", 700)
    assert meter.reserve("another", "first", 200) is None
    meter.finish(charge, {"status": "Completed", "usage": {"total_tokens": 40}})
    assert meter.reserve("another", "first", 200)
    assert "never-save-this-string" not in meter.path.read_text()


def test_baseline_links_fragments_without_changing_original_boxes():
    src = source("前厅", "平面呈方", "形，长三米。", "旁栏")
    for r, box, y, block in zip(
        src["rows"],
        [[40, 10, 65, 22], [78, 9, 165, 34], [35, 29, 160, 40], [245, 8, 330, 30]],
        [20, 20, 36, 20],
        [1, 1, 2, 3],
    ):
        r.update(block=block, box=box, baseline=y, em=10)
    old = copy.deepcopy(src)
    assert sorted([[r["id"] for r in lane] for lane in streams(src)]) == [["1", "2", "3"], ["4"]]
    assert src == old


def test_decimal_reconciles_only_the_spelling_and_rejects_fraction_substrings():
    src = source("坑口宽约0∙16米。")
    raw = ["1", "Q", "坑", "口", "宽", "宽", "约0.16", "", "米", "O", "约"]
    f = fact(src, raw)
    assert f["status"] == "Located" and f["value"] == "0∙16" and f["normalized_value"] == "0.16"
    assert next(r for r in f["refs"] if r["role"] == "value")["quote"] == "0∙16"
    for bad in ("16", "0", "0.1", "0.61"):
        assert fact(src, raw[:6] + [bad] + raw[7:])["status"] == "NeedsReview"


def test_quantity_unit_slot_repair_keeps_raw_and_needs_source_unit():
    src = source("共出土石片15件。")
    raw = ["1", "Q", "石片", "", "出土数量", "出土", "15", "件", "", "O", ""]
    f = fact(src, raw)
    assert f["status"] == "Located" and f["raw"] == raw and f["unit"] == "件" and f["object_part"] == ""
    assert fact(src, raw[:7] + ["组"] + raw[8:])["status"] == "NeedsReview"
    assert (
        fact(source("甲距乙约3米。"), ["1", "R", "甲", "", "距", "距", "乙", "", "米", "O", "约"])[
            "status"
        ]
        == "NeedsReview"
    )


def test_matching_rechecks_nearest_and_rejects_invalid_judgment():
    from scripts.evaluate_evidence import score

    job = dict(
        source=[[["1", "坑长2米"]]],
        records=[[7, "1", "Q", "坑", "", "长", "长", "2", "", "米", "O", ""]],
        rows=1,
        sha="example",
        incomplete=0,
        case=dict(positive=[["坑", "长", "2米"]], negative=[["坑", "宽", "2米"]]),
    )

    def call(stage, system, data, limit):
        assert "positive" not in data and "negative" not in data
        if stage == "grade":
            return {"data": {"matches": [{"test": i, "nearest": 7} for i in range(2)]}}
        return {
            "data": {
                "decisions": [
                    dict(
                        id=p["id"],
                        basis="口径核查",
                        relation="same" if p["claim"][1] == "长" else "different",
                    )
                    for p in data["pairs"]
                ]
            }
        }

    for seed in [821, 822]:
        out = score(job, call, seed)
        assert out["positive"] == 1 and out["negative"] == 0 and out["matches"][1]["nearest"] == 7
    with pytest.raises(ValueError, match="Incomplete independent"):
        score(job, lambda s, *a: call(s, *a) if s == "grade" else {"data": {}}, 821)


def test_cached_replay_never_calls_network(tmp_path):
    from scripts.verify_evidence_run import Caller, OfflineOnly

    with pytest.raises(ValueError, match="Network disabled"):
        Caller("case", "", OfflineOnly(), tmp_path)("first", "prompt", {}, 50)


def test_viewer_handles_untrusted_page_text_and_missing_usage(tmp_path):
    from scripts.open_evidence_review import export
    from scripts.review_evidence import atomic_json, file_hash

    pdf = tmp_path / "input.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((42, 85), "Hello")
        doc.save(pdf)
    with fitz.open(pdf) as doc:
        src = read_page(doc[0])
    item = {"status": "NeedsReview", "raw": ["</script><script>bad()"], "refs": []}
    result = dict(
        source=src,
        first=dict(outcomes=[]),
        second=dict(outcomes=[]),
        counts={"NeedsReview": 1},
        final=[item],
        sha=file_hash(pdf),
        receipts=[dict(status="NeedsReview", reason="budget")],
    )
    atomic_json(tmp_path / "page_1/targeted.json", result)
    index, warnings = export(pdf, [1], tmp_path)
    assert index.exists() and warnings == [1]
    assert "</script><script>bad()" not in (tmp_path / "page_1.html").read_text("utf8")
