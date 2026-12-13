"""End-to-end scan & summarize pipeline with real-time progress callbacks."""

from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from analyzer import EmailAnalysis, OllamaAnalyzer, heuristic_analyze
from config import AppConfig
from database import Database
from email_client import FetchedEmail, fetch_gmail_emails, fetch_imap_emails
from ocria_extractor import build_combined_markdown, extract_pdf, is_pdf_encrypted, summarize_ocria, try_decrypt_pdf

logger = logging.getLogger(__name__)

ProgressEmitter = Callable[[str, str, int, int], None]
"""(stage, message, done, total)"""

LLM_WORKERS = 3  # emails analysed concurrently (OCR itself is serialized inside ocria_extractor)


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")[:90] or "attachment.pdf"


def _unique_file(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / filename
    for idx in range(10_000):
        cand = target if idx == 0 else directory / f"{target.stem}_{idx}{target.suffix}"
        if not cand.exists():
            return cand
    raise FileExistsError(f"Could not allocate unique file for {filename}")


def _fin_rows(analysis: EmailAnalysis, event_date: str, pdf_id: str | None = None) -> list[dict[str, Any]]:
    return [{**f.model_dump(), "event_date": event_date, "pdf_id": pdf_id} for f in analysis.financial_items]


class ScanPipeline:
    """Orchestrates multi-account fetching, PDF decryption/OCR, AI analysis, and SQLite caching."""

    def __init__(self, cfg: AppConfig, db: Database) -> None:
        self.cfg = cfg
        self.db = db

    # ---- shared helpers ----------------------------------------------------
    def _ocr_opts(self, s: dict[str, Any]) -> dict[str, Any]:
        return {"ocr_backend": str(s.get("ocr_backend") or self.cfg.ocr_backend),
                "dpi": int(s.get("ocr_dpi") or self.cfg.ocr_dpi),
                "ocr_language": str(s.get("ocr_language") or "") or None}

    def _analyzer(self, s: dict[str, Any]) -> OllamaAnalyzer | None:
        """Return a ready analyzer if the LLM is enabled and Ollama answers, else None (heuristic mode)."""
        if not s.get("use_llm", True):
            return None
        an = OllamaAnalyzer(base_url=str(s.get("ollama_base_url") or self.cfg.ollama_base_url),
                            model=str(s.get("ollama_model") or self.cfg.ollama_model), api_key=self.cfg.ollama_api_key,
                            timeout=self.cfg.ollama_timeout, max_chars=self.cfg.llm_max_input_chars)
        return an if an.ping() else None

    @staticmethod
    def _analyze(analyzer: OllamaAnalyzer | None, *, list_unsubscribe: bool, **fields: Any) -> EmailAnalysis:
        if analyzer is not None:
            try:
                return analyzer.analyze(**fields)
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM failed on '%s', falling back to heuristic: %s", fields.get("subject"), exc)
        return heuristic_analyze(list_unsubscribe=list_unsubscribe, **fields)

    def _extract(self, pdf_path: Path, *, pdf_id: str, file_name: str, stem: str,
                 opts: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """OCR a decrypted PDF, persist its JSON, and return (db fields, LLM context, raw OCR data)."""
        data = extract_pdf(pdf_path.read_bytes(), filename=file_name, **opts)
        meta = summarize_ocria(data)
        json_path = _unique_file(self.cfg.extracted_dir, f"{pdf_id}_{stem}.json")
        json_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        fields = {
            "ocr_backend": meta.get("ocr_backend"), "page_count": meta.get("page_count"),
            "key_values_count": meta.get("key_values_count", 0), "tables_count": meta.get("tables_count", 0),
            "avg_confidence": meta.get("avg_confidence"), "status": "success",
            "extracted_json_path": json_path.relative_to(self.cfg.data_dir).as_posix(),
        }
        ctx = {"file_name": file_name, "markdown": build_combined_markdown(data), "key_values": data.get("key_values") or {}}
        return fields, ctx, data

    # ---- scan ----------------------------------------------------------------
    def run(self, *, emit: ProgressEmitter | None = None, account_ids: list[str] | None = None,
            force_rescan: bool = False) -> dict[str, Any]:
        def notify(stage: str, message: str, done: int = 0, total: int = 0) -> None:
            if emit:
                emit(stage, message, done, total)

        s = self.db.get_settings()
        accounts = [a for a in self.db.list_accounts() if a["enabled"] and (not account_ids or a["id"] in account_ids)]
        result: dict[str, Any] = {"accounts_scanned": len(accounts), "emails_fetched": 0, "emails_cached_skipped": 0,
                                  "emails_filtered": 0, "pdfs_processed": 0, "pdfs_decrypt_failed": 0,
                                  "used_llm": False, "errors": []}
        if not accounts:
            notify("done", "No enabled email accounts configured. Add an account in Settings.")
            return {**result, "errors": ["No enabled email accounts configured."]}

        if s.get("use_llm", True):
            notify("connecting", "Checking local Ollama AI service…", 0, len(accounts))
        analyzer = self._analyzer(s)
        result["used_llm"] = analyzer is not None
        fetch_opts = {"lookback_days": int(s.get("lookback_days", self.cfg.default_lookback_days)),
                      "unread_only": bool(s.get("unread_only", self.cfg.default_unread_only)),
                      "max_emails": int(s.get("max_emails_per_account", self.cfg.default_max_emails))}

        lock = threading.Lock()

        # Step 1: fetch all accounts in parallel (network-bound).
        def fetch(acc: dict[str, Any]) -> list[FetchedEmail]:
            label = acc["name"] or acc["email_address"]
            notify("fetching", f"Connecting to {label}…", 0, len(accounts))
            known = set() if force_rescan else self.db.cached_message_ids(acc["id"])
            kw = {**fetch_opts, "is_cached": lambda _aid, mid: mid in known,
                  "on_progress": lambda d, t: notify("fetching", f"Downloading {label}: {d}/{t} new messages…", d, t)}
            try:
                if acc["provider"] == "gmail":
                    fetched, _scanned, skipped = fetch_gmail_emails(acc, self.cfg.tokens_dir, **kw)
                else:
                    fetched, _scanned, skipped = fetch_imap_emails(acc, **kw)
                with lock:
                    result["emails_cached_skipped"] += skipped
                self.db.mark_account_scan(acc["id"])
                return fetched
            except Exception as exc:  # noqa: BLE001
                logger.exception("Account fetch failed: %s", label)
                result["errors"].append(f"{label}: {exc}")
                self.db.mark_account_scan(acc["id"], error=str(exc))
                return []

        with ThreadPoolExecutor(max_workers=min(4, len(accounts))) as pool:
            emails = [e for batch in pool.map(fetch, accounts) for e in batch]

        # Step 2: OCR PDFs + analyze + persist each new email (LLM calls overlap with OCR).
        total = len(emails)
        result["emails_fetched"] = total
        ocr_opts = self._ocr_opts(s)
        passwords = list(s.get("pdf_passwords") or [])
        progress = [0]

        def process(item: FetchedEmail) -> None:
            notify("analyzing", f"Processing: {item.subject[:50]}", progress[0], max(total, 1))
            email_id = uuid.uuid4().hex[:12]
            pdf_records, pdf_contexts = [], []
            for pdf in item.pdfs:
                rec, ctx = self._process_pdf_attachment(item, pdf.filename, pdf.payload, passwords, ocr_opts)
                pdf_records.append(rec)
                if ctx:
                    pdf_contexts.append(ctx)
            analysis = self._analyze(
                analyzer, list_unsubscribe=item.list_unsubscribe, sender_name=item.sender_name,
                sender_email=item.sender_email, subject=item.subject, received_date=item.received_date,
                body_text=item.body_text, pdf_contexts=pdf_contexts)

            ai_pdfs = {p.file_name: p for p in analysis.pdf_summaries}
            for rec in pdf_records:
                if ai := ai_pdfs.get(rec["file_name"]):
                    rec.update(summary=ai.summary, category=ai.category)
                elif rec["status"] == "success" and not rec.get("summary"):
                    rec.update(summary=analysis.summary, category=analysis.primary_category)

            event = item.received_date
            self.db.save_scanned_email(
                email_row={
                    "id": email_id, "account_id": item.account_id, "message_id": item.message_id,
                    "sender_name": item.sender_name, "sender_email": item.sender_email, "subject": item.subject,
                    "received_at": item.received_at, "received_date": event, "body_text": item.body_text,
                    "primary_category": analysis.primary_category, "is_filtered": analysis.is_spam_or_promo,
                    "filter_reason": analysis.filter_reason, "priority": analysis.priority,
                    "summary": analysis.summary, "raw_analysis": analysis.model_dump(mode="json"),
                },
                financial=_fin_rows(analysis, event, pdf_records[0]["id"] if len(pdf_records) == 1 else None),
                deliveries=[{**d.model_dump(), "event_date": event} for d in analysis.deliveries],
                important=[{**i.model_dump(), "sender": f"{item.sender_name} <{item.sender_email}>",
                            "subject": item.subject, "event_date": event} for i in analysis.important_items],
                pdfs=pdf_records,
            )
            with lock:
                progress[0] += 1
                result["emails_filtered"] += analysis.is_spam_or_promo
                result["pdfs_processed"] += len(pdf_records)
                result["pdfs_decrypt_failed"] += sum(1 for r in pdf_records if r["decrypt_failed"])
            notify("analyzing", f"Summarized {progress[0]}/{total}: {item.subject[:50]}", progress[0], max(total, 1))

        with ThreadPoolExecutor(max_workers=LLM_WORKERS if analyzer else 1) as pool:
            for fut in [pool.submit(process, e) for e in emails]:
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Failed to process email")
                    result["errors"].append(str(exc))

        notify("done", f"Done! {total} new email(s) summarized, {result['emails_cached_skipped']} cached skipped, "
                       f"{result['emails_filtered']} clutter filtered.", total, max(total, 1))
        return result

    def _process_pdf_attachment(self, item: FetchedEmail, filename: str, payload: bytes, passwords: list[str],
                                opts: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        pdf_id = uuid.uuid4().hex[:12]
        saved = _unique_file(self.cfg.attachments_dir / item.account_id, _safe_name(f"{item.received_date}_{filename}"))
        saved.write_bytes(payload)
        rec: dict[str, Any] = {
            "id": pdf_id, "file_name": filename, "file_path": saved.relative_to(self.cfg.data_dir).as_posix(),
            "size_bytes": len(payload), "was_encrypted": False, "unlocked_auto": False, "decrypt_failed": False,
            "ocr_backend": opts["ocr_backend"], "page_count": None, "key_values_count": 0, "tables_count": 0,
            "avg_confidence": None, "extracted_json_path": None, "summary": None, "category": "Other",
            "status": "failed", "error": None,
        }
        working = saved
        try:
            rec["was_encrypted"] = is_pdf_encrypted(saved)
            if rec["was_encrypted"]:
                unlocked, used_pw = try_decrypt_pdf(saved, passwords, self.cfg.temp_dir)
                if unlocked is None:
                    rec.update(decrypt_failed=True, status="encrypted_failed",
                               error="Encrypted PDF: no configured password unlocked it.",
                               summary="Password-protected PDF waiting for manual unlock.")
                    return rec, None
                rec["unlocked_auto"] = bool(used_pw)
                working = unlocked
            fields, ctx, _ = self._extract(working, pdf_id=pdf_id, file_name=filename, stem=saved.stem, opts=opts)
            rec.update(fields)
            return rec, ctx
        except Exception as exc:  # noqa: BLE001
            rec.update(status="failed", error=str(exc), summary=f"Extraction failed: {exc}")
            return rec, None
        finally:
            if working != saved:
                working.unlink(missing_ok=True)

    def unlock_pdf(self, pdf_id: str, password: str) -> dict[str, Any]:
        """Unlock a previously failed encrypted PDF, extract it, and update SQLite."""
        rec = self.db.get_pdf(pdf_id)
        if not rec:
            raise ValueError("PDF record not found.")
        pdf_abs = (self.cfg.data_dir / rec["file_path"]).resolve()
        if not pdf_abs.exists():
            raise ValueError("PDF file is missing on disk.")
        unlocked, _ = try_decrypt_pdf(pdf_abs, [password], self.cfg.temp_dir)
        if unlocked is None:
            raise ValueError("That password did not unlock the PDF.")

        s = self.db.get_settings()
        try:
            fields, ctx, ocria = self._extract(unlocked, pdf_id=pdf_id, file_name=rec["file_name"], stem=pdf_abs.stem,
                                        opts=self._ocr_opts(s))
        finally:
            if unlocked != pdf_abs:
                unlocked.unlink(missing_ok=True)

        analysis = self._analyze(
            self._analyzer(s), list_unsubscribe=False, sender_name=rec["sender_name"], sender_email=rec["sender_email"],
            subject=rec["email_subject"], received_date=rec["received_date"], body_text=rec["body_text"],
            pdf_contexts=[ctx])
        self.db.update_pdf_after_unlock(
            pdf_id, **fields, summary=analysis.summary, category=analysis.primary_category, error=None,
            financial_rows=_fin_rows(analysis, rec["received_date"]),
        )
        return {"ok": True, "summary": analysis.summary, "ocria": ocria}
