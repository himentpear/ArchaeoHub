from pathlib import Path

import pymupdf
import pytest


LOCAL_REPORT_PDF = Path(__file__).resolve().parents[1] / "docs/考古报告/1第一卷-已复.pdf"


@pytest.fixture
def local_report_pdf():
    if not LOCAL_REPORT_PDF.is_file():
        pytest.skip("Local archaeological report is not distributed with the repository")
    return LOCAL_REPORT_PDF


@pytest.fixture
def source_pdf(tmp_path):
    if LOCAL_REPORT_PDF.is_file():
        return LOCAL_REPORT_PDF

    path = tmp_path / "sample-report.pdf"
    with pymupdf.open() as document:
        for number in range(1, 6):
            page = document.new_page(width=300, height=400)
            page.insert_text((30, 100), f"Archaeological report sample, page {number}.")
        document.save(path)
    return path
