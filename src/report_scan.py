"""Single local report scan job per library, with bounded PDF uploads."""
from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from sqlalchemy import select
from src.db.models import Manifest
from src.db.session import get_session
from src.settings import load_settings

MAX_BYTES = 128 * 1024 * 1024
MAX_PAGES = 350


class UploadBusy(ValueError):
    pass


class ReportScanJobs:
    def __init__(self, engine, library, base_url, on_ingest):
        self.engine, self.library = engine, library
        self.base_url, self.on_ingest = base_url, on_ingest
        self._gate = threading.Lock()
        self._lock = threading.Lock()
        self._jobs = OrderedDict()

    def get(self, job_id):
        with self._lock:
            if job_id not in self._jobs:
                raise LookupError()
            return dict(self._jobs[job_id])

    def active(self):
        with self._lock:
            return next((dict(v) for v in self._jobs.values()
                         if v["status"] in {"queued", "checking", "scanning", "indexing"}), None)

    def _update(self, job_id, **values):
        with self._lock:
            self._jobs[job_id].update(values)

    def _existing(self, sha):
        with get_session(self.engine) as session:
            return session.execute(select(Manifest.id, Manifest.total_pages)
                                   .where(Manifest.source_pdf_sha256 == sha)
                                   .order_by(Manifest.id).limit(1)).first()

    def start(self, stream, length, encoded_name):
        if not 0 < length <= MAX_BYTES:
            raise ValueError("请选择不超过 128 MB 的 PDF。")
        name = unquote(encoded_name[:2500]).replace("\\", "/").rsplit("/", 1)[-1]
        if not name.lower().endswith(".pdf"):
            raise ValueError("仅支持 PDF 考古报告。")
        if not self._gate.acquire(blocking=False):
            raise UploadBusy("已有报告正在提交或扫描，请等它完成。")
        job_id = uuid4().hex
        folder = self.library / "report-uploads" / job_id
        stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name[:-4]).strip(" .")[:100] or "考古报告"
        if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\..*)?", stem, re.I):
            stem = "_" + stem
        pdf = folder / (stem + ".pdf")
        try:
            folder.mkdir(parents=True, exist_ok=False)
            digest = hashlib.sha256()
            first = stream.read(min(length, 1024))
            if not first.startswith(b"%PDF-"):
                raise ValueError("文件内容不是有效的 PDF。")
            digest.update(first)
            remaining = length - len(first)
            with pdf.open("xb") as output:
                output.write(first)
                while remaining:
                    data = stream.read(min(1024 * 1024, remaining))
                    if not data:
                        raise ValueError("文件传输中断，请重新选择。")
                    output.write(data)
                    digest.update(data)
                    remaining -= len(data)
            with self._lock:
                self._jobs[job_id] = dict(id=job_id, filename=name[:160], status="queued", pages=0, total=0)
                while len(self._jobs) > 24:
                    self._jobs.popitem(last=False)
            threading.Thread(target=self._run, args=(job_id, pdf, digest.hexdigest()),
                             name="report-scan", daemon=True).start()
            return self.get(job_id)
        except BaseException:
            self._gate.release()
            pdf.unlink(missing_ok=True)
            if folder.is_dir():
                folder.rmdir()
            raise

    def _run(self, job_id, pdf, sha):
        import pymupdf
        keep_pdf = False
        try:
            from src.pipeline import run_document
            self._update(job_id, status="checking")
            with pymupdf.open(pdf) as document:
                if document.needs_pass:
                    raise ValueError("该 PDF 有密码保护，请先解除保护。")
                total = document.page_count
                if not 1 <= total <= MAX_PAGES:
                    raise ValueError("PDF 页数须在 1 到 350 页之间，长报告可先分卷。")
            if existing := self._existing(sha):
                self._update(job_id, status="completed", reused=True, manifest_id=existing.id,
                             pages=existing.total_pages, total=existing.total_pages)
                return
            options = load_settings()
            endpoint = urlsplit(options.get("OCR_BASE_URL", "http://127.0.0.1:18082/v1"))
            if endpoint.scheme not in {"http", "https"} or endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
                # Born-digital pages may still be processed; image OCR can never use the external endpoint.
                options = {**options, "OCR_BASE_URL": "http://127.0.0.1:18082/v1", "OCR_API_KEY": "local-only"}
            # The install preview has no dedicated OCR server. Keep report OCR CPU-only.
            options = {**options, "OCR_ENGINE": "rapidocr-cpu", "OCR_LOCAL_RETRY": "0"}
            self._update(job_id, status="scanning", total=total)

            def progress(done, count, stage):
                self._update(job_id, status=stage, pages=done, total=count)

            result = run_document(pdf, self.library, base_url=self.base_url, skip_models=True,
                                  ocr_settings_override=options, on_progress=progress)
            keep_pdf = True
            self.on_ingest()
            self._update(job_id, status="completed", reused=False,
                         manifest_id=result["stats"]["manifest_id"], pages=total, total=total)
        except pymupdf.FileDataError:
            self._update(job_id, status="failed", error="PDF 损坏或无法读取，请换一份文件。")
        except ValueError as exc:
            # Do not expose external service errors or paths from the OCR stack.
            allowed = {"该 PDF 有密码保护，请先解除保护。", "PDF 页数须在 1 到 350 页之间，长报告可先分卷。"}
            self._update(job_id, status="failed", error=str(exc) if str(exc) in allowed else
                         "未能完成扫描或建索引。若是扫描件，请确认首次启动的本地 OCR 依赖已安装后重试。")
        except Exception:
            self._update(job_id, status="failed",
                         error="未能完成扫描或建索引。若是扫描件，请确认首次启动的本地 OCR 依赖已安装后重试。")
        finally:
            try:
                # Indexing commits before export; never remove a PDF referenced by the library.
                if not keep_pdf and self.get(job_id)["status"] == "failed":
                    keep_pdf = self._existing(sha) is not None
                    if keep_pdf:
                        self.on_ingest()
                if not keep_pdf:
                    pdf.unlink(missing_ok=True)
                    pdf.parent.rmdir()
            finally:
                self._gate.release()
