import pytest
from src.alignment.sequence_dp import PageObservation, PageSequenceAligner
from src.alto.parser import AltoIngestor
from src.ingest.digital_pdf_ingestor import DigitalPdfIngestor as PDF, ExtractedLine
from src.ingest.digital_pdf_ingestor import normalize_layer_markup

@pytest.mark.parametrize("sep", [":", "：", "∶", "︰"])
def test_plate_caption_preserves_original_specimen_code(sep):
    code = f"T19⑥{sep}301"
    assert AltoIngestor.extract_artifact_codes(f"5. 青白釉碗B型（{code}）") == [code]

@pytest.mark.parametrize("code", [
    "BY13T1①：3", "BY13T1③：4", "BY15上：42", "BY15下：10", "BY13上：3",
    "BY13T ① ∶ 20", "BY15 上 : 42", "BY15下︰10",
])
def test_longquan_specimen_preserves_the_complete_source_span(code):
    caption = f"5. 碗（{code}）"
    assert AltoIngestor.extract_protected_spans(caption) == [
        {"text": code, "type": "ARTIFACT_ID", "start": 5, "end": 5 + len(code)},
    ]


def test_specimen_extraction_does_not_match_inside_a_latin_code():
    assert AltoIngestor.extract_artifact_codes("ABY15上:42、XY13T1:4、BY13 或 口径3厘米") == []
    assert AltoIngestor.extract_artifact_codes("标本T3扩G3∶310、T19③c∶328、Y1：2") == [
        "T3扩G3∶310", "T19③c∶328", "Y1：2",
    ]


def test_first_page_of_plate_excerpt_needs_positive_evidence():
    header = ExtractedLine("图版2.2.1", 50, 45, 100, 12, 10)
    caption = ExtractedLine("5. 青白釉碗B型（T19⑥︰301）", 50, 450, 100, 12, 10)
    classify = PDF._detect_page_number_and_domain_hint
    assert classify(0, [caption, header], 800) == ("图版2.2.1", "plate")
    assert classify(0, [header], 800) == (None, "cover")


def test_longquan_color_plate_keeps_its_printed_label():
    header = ExtractedLine("彩版九", 380, 45, 60, 12, 10)
    caption = ExtractedLine("5、6. 一型VII式碗（BY13上：3）", 50, 660, 300, 12, 10)
    assert PDF._detect_page_number_and_domain_hint(419, [header, caption], 800) == ("彩版九", "plate")


def test_ocr_layer_markup_is_normalized_without_changing_other_notation():
    assert normalize_layer_markup("第 $ ^{①} $层，BY13T1①：3，面积 $^{2}$。") == \
        "第①层，BY13T1①：3，面积 $^{2}$。"


def test_ocr_header_label_overrides_margin_cutoff_without_discarding_title():
    ingestor = PDF(None)
    header = ExtractedLine("第二章 山头窑窑址群", 190, 75, 150, 12, 10, layout_label="header")
    section = ExtractedLine("第二节 对门山窑址（BY15）", 160, 120, 220, 16, 12, layout_label="paragraph_title")
    assert ingestor._group_lines_into_blocks([header, section], 500, 720) == [
        ("running_header", "margin_top", [header]),
        ("paragraph", "print_space", [section]),
    ]


def test_nonconsecutive_sample_keeps_the_observed_printed_pages():
    numbered_pages = [(74, "73", "body"), (78, "77", "body"), (80, "79", "body"),
                      (81, "80", "body"), (420, "彩版九", "plate")]
    observations = [
        PageObservation(scan_index=scan, pdf_page_index=scan - 1, ocr_page_label_raw=label,
                        layout_hint=domain, ocr_confidence=.98)
        for scan, label, domain in numbered_pages
    ]
    aligned, anomalies = PageSequenceAligner().align_sequence(observations)
    assert [(page.scan_index, page.original_page_label, page.page_domain) for page in aligned] == numbered_pages
    assert not any(issue.risk_type == "missing_page_gap" for issue in anomalies)
