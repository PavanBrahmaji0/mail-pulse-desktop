"""MailPulse Desktop FastAPI server & REST/SSE API."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any

import liteparse
from fastapi import FastAPI, Form, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from analyzer import ollama_ping
from config import BASE_DIR, AppConfig, load_config
from database import MASK, Database
from email_client import test_gmail_account, test_imap_account
from ocria_extractor import get_ocria_model, pull_ocria_model
from pipeline import ScanPipeline

logger = logging.getLogger(__name__)

STATIC_DIR = BASE_DIR / "static"

cfg: AppConfig = load_config()
cfg.ensure_dirs()
db: Database = Database(cfg.db_path)
db.seed_from_config(cfg)

app = FastAPI(title="MailPulse Desktop")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_scan_lock = threading.Lock()
_scan_state: dict[str, Any] = {"status": "idle", "stage": "idle", "message": "Ready to scan", "done": 0, "total": 0,
                               "started_at": None, "finished_at": None, "result": None, "error": None, "seq": 0}
_ollama_cache: dict[str, Any] = {"url": None, "ok": False, "at": 0.0}
OLLAMA_TTL = 20.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _set_scan(**changes: Any) -> dict[str, Any]:
    with _scan_lock:
        _scan_state.update(changes, seq=_scan_state["seq"] + 1)
        return dict(_scan_state)


def _scan_snapshot() -> dict[str, Any]:
    with _scan_lock:
        return dict(_scan_state)


def _ollama_ok(url: str, force: bool = False) -> bool:
    """Cached Ollama reachability so health checks stay instant."""
    c = _ollama_cache
    if force or c["url"] != url or time.monotonic() - c["at"] > OLLAMA_TTL:
        c.update(url=url, ok=ollama_ping(url, timeout=1.0), at=time.monotonic())
    return c["ok"]


class AccountPayload(BaseModel):
    name: str
    provider: str = "imap"
    email_address: str
    imap_host: str | None = "imap.gmail.com"
    imap_port: int = 993
    imap_username: str | None = None
    imap_password: str | None = None
    imap_folder: str = "INBOX"
    gmail_credentials_path: str | None = None
    gmail_token_path: str | None = None
    enabled: bool = True


class SettingsPayload(BaseModel):
    pdf_passwords: list[str] | None = None
    ocr_backend: str | None = None
    ocr_dpi: int | None = None
    ocr_language: str | None = None
    ollama_base_url: str | None = None
    ollama_model: str | None = None
    lookback_days: int | None = None
    unread_only: bool | None = None
    max_emails_per_account: int | None = None
    use_llm: bool | None = None


class ScanRequest(BaseModel):
    account_ids: list[str] | None = None
    force_rescan: bool = False


def _masked(acc: dict[str, Any]) -> dict[str, Any]:
    return {**acc, "imap_password": MASK if acc.get("imap_password") else ""}


def _must(value: Any, what: str) -> Any:
    if not value:
        raise HTTPException(404, f"{what} not found.")
    return value


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/ping")
def ping() -> dict[str, bool]:
    return {"ok": True}


@app.get("/api/health")
def health(refresh: bool = False) -> dict[str, Any]:
    s = db.get_settings()
    total, enabled = db.account_counts()
    model = get_ocria_model()
    return {
        "ok": True,
        "liteparse_version": getattr(liteparse, "__version__", None),
        "ocria_nano_installed": bool(model and model.get("complete")),
        "ocria_model": model,
        "ollama_available": _ollama_ok(str(s.get("ollama_base_url") or cfg.ollama_base_url), force=refresh),
        "ollama_model": s.get("ollama_model") or cfg.ollama_model,
        "accounts_count": total,
        "enabled_accounts_count": enabled,
        "scan": _scan_snapshot(),
    }


@app.post("/api/models/pull")
async def pull_model() -> dict[str, Any]:
    try:
        model = await run_in_threadpool(pull_ocria_model)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Failed to pull ocria-nano: {exc}") from exc
    return {"ok": bool(model.get("complete")), "model": model}


@app.get("/api/dashboard")
def dashboard(account_id: str | None = None, category: str | None = None, date_from: str | None = None,
              date_to: str | None = None, q: str | None = None) -> dict[str, Any]:
    data = db.query_dashboard(account_id=account_id or None, category=category or None,
                              date_from=date_from or None, date_to=date_to or None, q=q or None)
    return {**data, "accounts": db.list_accounts(mask_secrets=True)}


# ---- Accounts ------------------------------------------------------------
@app.get("/api/accounts")
def list_accounts() -> dict[str, Any]:
    return {"accounts": db.list_accounts(mask_secrets=True)}


@app.post("/api/accounts")
def create_account(payload: AccountPayload) -> dict[str, Any]:
    if payload.provider not in ("imap", "gmail"):
        raise HTTPException(400, "provider must be 'imap' or 'gmail'")
    return {"account": _masked(db.upsert_account(payload.model_dump()))}


@app.put("/api/accounts/{account_id}")
def update_account(account_id: str, payload: AccountPayload) -> dict[str, Any]:
    _must(db.get_account(account_id), "Account")
    return {"account": _masked(db.upsert_account(payload.model_dump(), account_id=account_id))}


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: str) -> dict[str, Any]:
    _must(db.delete_account(account_id), "Account")
    return {"ok": True}


@app.post("/api/accounts/{account_id}/test")
async def test_account(account_id: str) -> dict[str, Any]:
    acc = _must(db.get_account(account_id), "Account")
    try:
        if acc["provider"] == "gmail":
            msg = await run_in_threadpool(test_gmail_account, acc, cfg.tokens_dir)
        else:
            msg = await run_in_threadpool(test_imap_account, acc)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "message": msg}


# ---- Settings ------------------------------------------------------------
@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    return {"settings": db.get_settings()}


@app.put("/api/settings")
def put_settings(payload: SettingsPayload) -> dict[str, Any]:
    _ollama_cache["at"] = 0.0  # URL/model may have changed: re-check on next health call
    return {"settings": db.update_settings(payload.model_dump(exclude_none=True))}


@app.post("/api/cache/clear")
def clear_cache() -> dict[str, Any]:
    db.clear_cache()
    return {"ok": True}


# ---- Scan & real-time progress -----------------------------------------
@app.post("/api/scan")
def start_scan(payload: ScanRequest | None = None) -> dict[str, Any]:
    req = payload or ScanRequest()
    with _scan_lock:
        if _scan_state["status"] == "running":
            return {"already_running": True, "scan": dict(_scan_state)}
        _scan_state.update(status="running", stage="starting", message="Starting email scan…", done=0, total=0,
                           started_at=_now(), finished_at=None, result=None, error=None, seq=_scan_state["seq"] + 1)

    def worker() -> None:
        try:
            res = ScanPipeline(cfg, db).run(
                emit=lambda stage, message, done, total: _set_scan(stage=stage, message=message, done=done, total=total),
                account_ids=req.account_ids, force_rescan=req.force_rescan)
            _set_scan(status="completed", stage="done", result=res, finished_at=_now())
        except Exception as exc:  # noqa: BLE001
            logger.exception("Scan pipeline crashed")
            _set_scan(status="failed", stage="error", message=str(exc), error=str(exc), finished_at=_now())

    threading.Thread(target=worker, daemon=True).start()
    return {"started": True, "scan": _scan_snapshot()}


@app.get("/api/scan/status")
def scan_status() -> dict[str, Any]:
    return _scan_snapshot()


@app.get("/api/scan/events")
async def scan_events() -> StreamingResponse:
    async def gen():
        last_seq = -1
        while True:
            snap = _scan_snapshot()
            if snap["seq"] != last_seq:
                last_seq = snap["seq"]
                yield f"data: {json.dumps(snap)}\n\n"
                if snap["status"] != "running":
                    break
            await asyncio.sleep(0.25)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ---- Emails & PDF inspector ----------------------------------------------
@app.get("/api/emails/{email_id}")
def get_email_detail(email_id: str) -> dict[str, Any]:
    d = _must(db.get_email(email_id), "Email")
    d["raw_analysis"] = json.loads(d.pop("raw_analysis_json", None) or "{}")
    return d


def _data_file(rel: str | None) -> Any:
    """Resolve a stored relative path, refusing anything outside data/."""
    if not rel:
        return None
    path = (cfg.data_dir / rel).resolve()
    if not path.is_relative_to(cfg.data_dir.resolve()):
        raise HTTPException(403, "Invalid file path.")
    return path if path.exists() else None


@app.get("/api/pdfs/{pdf_id}/detail")
def get_pdf_detail(pdf_id: str) -> dict[str, Any]:
    rec = _must(db.get_pdf(pdf_id), "PDF attachment")
    rec.pop("body_text", None)
    jpath = _data_file(rec.get("extracted_json_path"))
    return {"pdf": rec, "ocria": json.loads(jpath.read_text(encoding="utf-8")) if jpath else None}


@app.get("/api/pdfs/{pdf_id}/file")
def get_pdf_file(pdf_id: str) -> FileResponse:
    rec = _must(db.get_pdf(pdf_id), "PDF")
    path = _must(_data_file(rec["file_path"]), "PDF file")
    return FileResponse(path, media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{rec["file_name"]}"'})


@app.post("/api/pdfs/{pdf_id}/unlock")
async def unlock_pdf_endpoint(pdf_id: str, password: str = Form(...)) -> dict[str, Any]:
    try:
        return await run_in_threadpool(ScanPipeline(cfg, db).unlock_pdf, pdf_id, password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/shortcut/create")
def create_desktop_shortcut() -> dict[str, Any]:
    if sys.platform != "win32":
        raise HTTPException(400, "Windows Desktop shortcut creation is only supported on Windows.")
    script = _must((BASE_DIR / "create_shortcut.ps1").exists() and BASE_DIR / "create_shortcut.ps1", "create_shortcut.ps1")
    proc = subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                          capture_output=True, text=True, timeout=20)
    out = proc.stdout.strip()
    if proc.returncode != 0:
        raise HTTPException(500, proc.stderr.strip() or out or "Failed to create shortcut.")
    return {"ok": True, "message": out or "Desktop shortcut created."}


if __name__ == "__main__":
    import uvicorn

    print(f"MailPulse Desktop running at http://{cfg.web_host}:{cfg.web_port}")
    uvicorn.run(app, host=cfg.web_host, port=cfg.web_port)
