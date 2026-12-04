from src.ingest.layout_text_probe import row_order
from src.ingest.document_format import (
    classify_headings,
    column_evidence,
    observe_layout,
    plan_sections,
    recurring_headers,
    sample_sections,
    sections_from_outline,
    validate_holdouts,
)


def block(text, label, box):
    return {"text": text, "label": label, "bbox": box}


def test_holdouts_are_excluded_and_unconfirmed_ranges_abstain():
    sections = sections_from_outline(
        [{"level": 1, "title": "第一章 调查", "page": 4},
         {"level": 1, "title": "彩版", "page": 9}], 12,
    )
    assert sections[0] == {"start": 1, "end": 3, "role": "unclassified", "titles": []}
    assert sample_sections(sections, {1, 5, 9, 12}, 5) == [2, 3, 4, 8, 10]
    assert plan_sections(sections, [])[1]["column_suggestion"] is None


def test_recurring_header_does_not_remove_bookmarked_title():
    chapter = "第二章 山头窑窑址群"
    outline = [{"title": chapter, "page": 4, "level": 1}]
    learned = [
        observe_layout(page, [block(chapter, "header", [30, 11, 67, 13])], (100, 100), outline, {})
        for page in [5, 7]
    ]
    headers = recurring_headers(learned)
    actual = [
        observe_layout(page, [block(chapter, "paragraph_title", [30, 11, 67, 14])],
                       (100, 100), outline, {})
        for page in [4, 8]
    ]
    assert classify_headings(actual[0], headers)[0]["decision"] == "heading_candidate"
    assert classify_headings(actual[1], headers)[0]["decision"] == "header"
    checks = validate_holdouts(actual, {"8": {f"heading:{chapter}": "header"}}, headers, [])
    assert checks[0]["match"] is True
    assert checks[0]["baseline"] == "heading_candidate"


def test_columns_require_a_prose_gutter_and_captions_require_layout_evidence():
    prose = "考古遗址发掘报告正文观察一段完整文字"
    gutter = [
        block(prose, "text", [.10, .25, .47, .42]),
        block(prose, "text", [.53, .27, .88, .46]),
    ]
    assert column_evidence(gutter)["columns"] == 2
    assert column_evidence([gutter[0], block(prose, "text", [.53, .55, .88, .78])])["columns"] is None
    o = observe_layout(4, [
        block("图一器物见正文。", "text", [5, 20, 80, 24]),
        block("", "image", [10, 29, 91, 70]),
        block("图一O六 标本", "figure_title", [30, 73, 65, 77]),
        block("彩版二", "header", [10, 5, 20, 8]),
    ], (100, 100), [], {})
    assert [(item["identifier"], item["position"]) for item in o["captions"]] == [
        ("图一〇六", "below"), ("彩版二", "page_header")
    ]



def test_title_glyphs_on_same_row_are_read_left_to_right():
    left = ([40, 32, 48, 39], "目")
    right = ([51, 30, 59, 39], "录")
    assert row_order([right, left]) == [left, right]
