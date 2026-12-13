"""Local SQLite persistence & caching for MailPulse Desktop.

Stores email accounts, local settings (PDF passwords, OCR/LLM options), the scanned
email cache (prevents reprocessing), and structured summaries for Financial Alerts,
Deliveries & Tracking, Important Emails, and PDF Attachments.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from config import AppConfig

MASK = "••••••••"

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('imap', 'gmail')),
    email_address TEXT NOT NULL,
    imap_host TEXT,
    imap_port INTEGER DEFAULT 993,
    imap_username TEXT,
    imap_password TEXT,
    imap_folder TEXT DEFAULT 'INBOX',
    gmail_credentials_path TEXT,
    gmail_token_path TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_scanned_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emails (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    sender_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    received_at TEXT NOT NULL,
    received_date TEXT NOT NULL,
    body_text TEXT NOT NULL,
    primary_category TEXT NOT NULL,
    is_filtered INTEGER NOT NULL DEFAULT 0,
    filter_reason TEXT,
    priority TEXT NOT NULL DEFAULT 'Low',
    summary TEXT NOT NULL,
    raw_analysis_json TEXT,
    scanned_at TEXT NOT NULL,
    UNIQUE(account_id, message_id)
);

CREATE TABLE IF NOT EXISTS financial_items (
    id TEXT PRIMARY KEY,
    email_id TEXT NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    pdf_id TEXT,
    vendor TEXT NOT NULL,
    change_type TEXT NOT NULL,
    amount REAL,
    currency TEXT,
    due_date TEXT,
    event_date TEXT NOT NULL,
    account_last_4 TEXT,
    is_anomaly INTEGER NOT NULL DEFAULT 0,
    urgency TEXT NOT NULL DEFAULT 'Low',
    summary TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY,
    email_id TEXT NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    merchant TEXT NOT NULL,
    item_summary TEXT NOT NULL,
    status TEXT NOT NULL,
    carrier TEXT,
    tracking_number TEXT,
    tracking_url TEXT,
    expected_date TEXT,
    event_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS important_items (
    id TEXT PRIMARY KEY,
    email_id TEXT NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    priority TEXT NOT NULL,
    deadline TEXT,
    action_required TEXT,
    takeaways_json TEXT NOT NULL,
    event_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pdf_attachments (
    id TEXT PRIMARY KEY,
    email_id TEXT NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    file_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    was_encrypted INTEGER NOT NULL DEFAULT 0,
    unlocked_auto INTEGER NOT NULL DEFAULT 0,
    decrypt_failed INTEGER NOT NULL DEFAULT 0,
    ocr_backend TEXT,
    page_count INTEGER,
    key_values_count INTEGER DEFAULT 0,
    tables_count INTEGER DEFAULT 0,
    avg_confidence REAL,
    extracted_json_path TEXT,
    summary TEXT,
    category TEXT,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_emails_account_date ON emails(account_id, received_date);
CREATE INDEX IF NOT EXISTS idx_emails_category ON emails(primary_category, is_filtered);
CREATE INDEX IF NOT EXISTS idx_fin_date ON financial_items(event_date, account_id);
CREATE INDEX IF NOT EXISTS idx_fin_email ON financial_items(email_id);
CREATE INDEX IF NOT EXISTS idx_fin_pdf ON financial_items(pdf_id);
CREATE INDEX IF NOT EXISTS idx_deliv_date ON deliveries(event_date, account_id);
CREATE INDEX IF NOT EXISTS idx_deliv_email ON deliveries(email_id);
CREATE INDEX IF NOT EXISTS idx_imp_date ON important_items(event_date, account_id);
CREATE INDEX IF NOT EXISTS idx_imp_email ON important_items(email_id);
CREATE INDEX IF NOT EXISTS idx_pdf_email ON pdf_attachments(email_id);
"""

ACCOUNT_FIELDS = ("name", "provider", "email_address", "imap_host", "imap_port", "imap_username", "imap_password",
                  "imap_folder", "gmail_credentials_path", "gmail_token_path", "enabled")
ACCOUNT_DEFAULTS = {"imap_host": "imap.gmail.com", "imap_port": 993, "imap_password": "", "imap_folder": "INBOX",
                    "gmail_credentials_path": "", "gmail_token_path": ""}
PRIORITY_ORDER = "CASE {} WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 ELSE 2 END"
JOIN_ACC = "JOIN emails e ON e.id = {0}.email_id JOIN accounts a ON a.id = {0}.account_id"
ACC_COLS = "a.name AS account_name, a.email_address AS account_email"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _insert_many(conn: sqlite3.Connection, table: str, rows: Iterable[dict[str, Any]]) -> None:
    rows = list(rows)
    if rows:
        cols = list(rows[0])
        conn.executemany(
            f"INSERT INTO {table}({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [tuple(r[c] for c in cols) for r in rows],
        )


def _account(row: sqlite3.Row | None, mask: bool = False) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    d["has_password"] = bool(d.get("imap_password"))
    if mask and d["has_password"]:
        d["imap_password"] = MASK
    return d


class Database:
    """Thread-safe SQLite wrapper (one shared connection, serialized by a lock)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA synchronous = NORMAL")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield the shared connection inside a transaction (commit on success, rollback on error)."""
        with self._lock, self._conn:
            yield self._conn

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.connect() as c:
            return [dict(r) for r in c.execute(sql, tuple(params))]

    def _one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self.connect() as c:
            return c.execute(sql, tuple(params)).fetchone()

    def seed_from_config(self, cfg: AppConfig) -> None:
        """Seed initial settings and (if configured) a starter account from .env."""
        defaults = {
            "pdf_passwords": cfg.seed_pdf_passwords, "ocr_backend": cfg.ocr_backend, "ocr_dpi": cfg.ocr_dpi,
            "ocr_language": cfg.ocr_language or "", "ollama_base_url": cfg.ollama_base_url,
            "ollama_model": cfg.ollama_model, "lookback_days": cfg.default_lookback_days,
            "unread_only": cfg.default_unread_only, "max_emails_per_account": cfg.default_max_emails, "use_llm": True,
        }
        with self.connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                [(k, json.dumps(v), _now_iso()) for k, v in defaults.items()],
            )
            if conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                return
        user, pw = cfg.seed_imap_user, cfg.seed_imap_password
        if cfg.seed_fetch_method == "imap" and user and pw and user != "you@example.com" and pw != "xxxx-xxxx-xxxx-xxxx":
            self.upsert_account({"name": f"Primary ({user})", "provider": "imap", "email_address": user,
                                 "imap_host": cfg.seed_imap_host, "imap_port": cfg.seed_imap_port,
                                 "imap_username": user, "imap_password": pw, "imap_folder": cfg.seed_imap_folder})
        elif cfg.seed_fetch_method == "gmail" and Path(cfg.seed_gmail_credentials_file).exists():
            self.upsert_account({"name": "Gmail Primary", "provider": "gmail", "email_address": "me",
                                 "gmail_credentials_path": cfg.seed_gmail_credentials_file,
                                 "gmail_token_path": cfg.seed_gmail_token_file})

    # ---- settings ---------------------------------------------------------
    def get_settings(self) -> dict[str, Any]:
        return {r["key"]: json.loads(r["value_json"]) for r in self._all("SELECT key, value_json FROM app_settings")}

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                [(k, json.dumps(v), _now_iso()) for k, v in updates.items()],
            )
        return self.get_settings()

    # ---- accounts ---------------------------------------------------------
    def list_accounts(self, *, mask_secrets: bool = False) -> list[dict[str, Any]]:
        with self.connect() as c:
            return [_account(r, mask_secrets) for r in c.execute("SELECT * FROM accounts ORDER BY created_at")]  # type: ignore[misc]

    def account_counts(self) -> tuple[int, int]:
        row = self._one("SELECT COUNT(*), COALESCE(SUM(enabled), 0) FROM accounts")
        return (row[0], row[1]) if row else (0, 0)

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        return _account(self._one("SELECT * FROM accounts WHERE id = ?", (account_id,)))

    def upsert_account(self, data: dict[str, Any], account_id: str | None = None) -> dict[str, Any]:
        existing = self.get_account(account_id) if account_id else None
        row = {**(existing or {}), **{k: v for k, v in data.items() if k in ACCOUNT_FIELDS and v is not None}}
        if existing and data.get("imap_password") in (None, "", MASK):
            row["imap_password"] = existing["imap_password"]
        for k, default in ACCOUNT_DEFAULTS.items():
            row[k] = row.get(k) or default
        row["imap_username"] = row.get("imap_username") or row["email_address"]
        row["imap_port"] = int(row["imap_port"])
        row["enabled"] = 1 if row.get("enabled", True) else 0
        values = {k: row[k] for k in ACCOUNT_FIELDS}
        aid = account_id if existing else (account_id or _new_id())
        with self.connect() as conn:
            if existing:
                conn.execute(f"UPDATE accounts SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                             (*values.values(), aid))
            else:
                _insert_many(conn, "accounts", [{"id": aid, **values, "created_at": _now_iso()}])
        acc = self.get_account(aid)  # type: ignore[arg-type]
        assert acc is not None
        return acc

    def delete_account(self, account_id: str) -> bool:
        with self.connect() as conn:
            return conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,)).rowcount > 0

    def mark_account_scan(self, account_id: str, error: str | None = None) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE accounts SET last_scanned_at = ?, last_error = ? WHERE id = ?",
                         (_now_iso(), error, account_id))

    # ---- email caching & persistence --------------------------------------
    def is_email_cached(self, account_id: str, message_id: str) -> bool:
        return self._one("SELECT 1 FROM emails WHERE account_id = ? AND message_id = ?", (account_id, message_id)) is not None

    def cached_message_ids(self, account_id: str) -> set[str]:
        with self.connect() as c:
            return {r[0] for r in c.execute("SELECT message_id FROM emails WHERE account_id = ?", (account_id,))}

    def save_scanned_email(self, *, email_row: dict[str, Any], financial: list[dict[str, Any]],
                           deliveries: list[dict[str, Any]], important: list[dict[str, Any]],
                           pdfs: list[dict[str, Any]]) -> str:
        """Insert (or replace on re-scan) an email and all its extracted child rows in one transaction."""
        eid = email_row.get("id") or _new_id()
        now = _now_iso()
        aid = email_row["account_id"]
        email = {k: v for k, v in email_row.items() if k != "raw_analysis"}
        email.update(id=eid, is_filtered=int(bool(email.get("is_filtered"))), priority=email.get("priority", "Low"),
                     filter_reason=email.get("filter_reason"), scanned_at=now,
                     raw_analysis_json=json.dumps(email_row.get("raw_analysis") or {}, ensure_ascii=False))
        link = {"email_id": eid, "account_id": aid}
        with self.connect() as conn:
            conn.execute("DELETE FROM emails WHERE account_id = ? AND message_id = ?", (aid, email_row["message_id"]))
            _insert_many(conn, "emails", [email])
            _insert_many(conn, "financial_items", ({"id": _new_id(), **f, **link} for f in financial))
            _insert_many(conn, "deliveries", ({"id": _new_id(), **d, **link} for d in deliveries))
            _insert_many(conn, "important_items", (
                {"id": _new_id(), **{k: v for k, v in i.items() if k != "takeaways"}, **link,
                 "takeaways_json": json.dumps(i.get("takeaways") or [], ensure_ascii=False)} for i in important))
            _insert_many(conn, "pdf_attachments", ({**p, **link, "created_at": now} for p in pdfs))
        return eid

    def get_email(self, email_id: str) -> dict[str, Any] | None:
        row = self._one(f"SELECT e.*, {ACC_COLS} FROM emails e JOIN accounts a ON a.id = e.account_id WHERE e.id = ?",
                        (email_id,))
        return dict(row) if row else None

    def get_pdf(self, pdf_id: str) -> dict[str, Any] | None:
        row = self._one(
            f"SELECT p.*, e.subject AS email_subject, e.sender_name, e.sender_email, e.received_date, e.body_text, "
            f"{ACC_COLS} FROM pdf_attachments p {JOIN_ACC.format('p')} WHERE p.id = ?", (pdf_id,))
        return dict(row) if row else None

    def update_pdf_after_unlock(self, pdf_id: str, *, financial_rows: list[dict[str, Any]], **fields: Any) -> None:
        with self.connect() as conn:
            row = conn.execute("SELECT email_id, account_id FROM pdf_attachments WHERE id = ?", (pdf_id,)).fetchone()
            if not row:
                return
            fields.update(unlocked_auto=0, decrypt_failed=0)
            conn.execute(f"UPDATE pdf_attachments SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                         (*fields.values(), pdf_id))
            conn.execute("DELETE FROM financial_items WHERE pdf_id = ?", (pdf_id,))
            _insert_many(conn, "financial_items", (
                {"id": _new_id(), **f, "pdf_id": pdf_id, "email_id": row["email_id"], "account_id": row["account_id"]}
                for f in financial_rows))

    def clear_cache(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM emails")
            conn.execute("UPDATE accounts SET last_scanned_at = NULL, last_error = NULL")

    # ---- dashboard queries ------------------------------------------------
    def query_dashboard(self, *, account_id: str | None = None, category: str | None = None,
                        date_from: str | None = None, date_to: str | None = None, q: str | None = None) -> dict[str, Any]:
        """Return filtered data for all dashboard tabs + summary metrics."""
        needle = f"%{q.strip()}%" if q and q.strip() else None

        def where(alias: str, date_col: str, search_cols: tuple[str, ...], *extra: str) -> tuple[str, list[Any]]:
            clauses, params = list(extra), []
            for cond, val in ((f"{alias}.account_id = ?", account_id), (f"{date_col} >= ?", date_from),
                              (f"{date_col} <= ?", date_to)):
                if val:
                    clauses.append(cond)
                    params.append(val)
            if needle:
                clauses.append("(" + " OR ".join(f"{c} LIKE ?" for c in search_cols) + ")")
                params += [needle] * len(search_cols)
            return ("WHERE " + " AND ".join(clauses)) if clauses else "", params

        skip = {"financial": {"deliveries", "important"}, "deliveries": {"financial", "important"},
                "important": {"financial", "deliveries"},
                "filtered": {"financial", "deliveries", "important", "pdfs"}}.get(category or "", set())

        def section(name: str, sql: str, alias: str, date_col: str, cols: tuple[str, ...], order: str) -> list[dict]:
            if name in skip:
                return []
            w, p = where(alias, date_col, cols)
            return self._all(f"{sql} {JOIN_ACC.format(alias)} {w} ORDER BY {order}", p)

        email_search = ("e.subject", "e.sender_name", "e.summary")
        w, p = where("e", "e.received_date", email_search)
        counts = self._one(f"SELECT COUNT(*), COALESCE(SUM(is_filtered), 0) FROM emails e {w}", p)
        total, filtered_n = (counts[0], counts[1]) if counts else (0, 0)
        w, p = where("e", "e.received_date", email_search, "e.is_filtered = 1")
        filtered = self._all(
            f"SELECT e.id, e.received_date, e.sender_name, e.sender_email, e.subject, e.filter_reason, {ACC_COLS} "
            f"FROM emails e JOIN accounts a ON a.id = e.account_id {w} ORDER BY e.received_at DESC LIMIT 100", p)

        fin = section("financial", f"SELECT f.*, e.subject AS email_subject, e.sender_name, {ACC_COLS} FROM financial_items f",
                      "f", "f.event_date", ("f.vendor", "f.summary", "e.subject"),
                      f"f.event_date DESC, {PRIORITY_ORDER.format('f.urgency')}")
        dels = section("deliveries", f"SELECT d.*, e.subject AS email_subject, {ACC_COLS} FROM deliveries d",
                       "d", "d.event_date", ("d.merchant", "d.item_summary", "d.tracking_number", "e.subject"),
                       "d.event_date DESC")
        imp = section("important", f"SELECT i.*, e.summary AS email_summary, {ACC_COLS} FROM important_items i",
                      "i", "i.event_date", ("i.sender", "i.subject", "i.action_required"),
                      f"{PRIORITY_ORDER.format('i.priority')}, i.event_date DESC")
        pdfs = section("pdfs", f"SELECT p.*, e.subject AS email_subject, e.sender_name, e.sender_email, e.received_date, "
                       f"{ACC_COLS} FROM pdf_attachments p", "p", "e.received_date",
                       ("p.file_name", "p.summary", "e.subject", "e.sender_name"), "e.received_date DESC, p.created_at DESC")
        for i in imp:
            i["takeaways"] = json.loads(i.pop("takeaways_json", None) or "[]")

        totals: dict[str, dict[str, float]] = {}
        for f in fin:
            if f["amount"] is None:
                continue
            ctype = f["change_type"]
            kind = "due" if ctype in ("bill_due", "due", "statement_balance") else "credit" if ctype in ("credit", "refund") else "debit"
            bucket = totals.setdefault(f["currency"] or "INR", {"due": 0.0, "debit": 0.0, "credit": 0.0})
            bucket[kind] += float(f["amount"])

        return {
            "stats": {
                "emails_scanned": total, "relevant_emails": total - filtered_n, "filtered_clutter": filtered_n,
                "financial_count": len(fin), "deliveries_count": len(dels), "important_count": len(imp),
                "pdf_count": len(pdfs), "encrypted_pending": sum(1 for x in pdfs if x["decrypt_failed"]),
                "anomalies_count": sum(1 for x in fin if x["is_anomaly"]),
            },
            "totals_by_currency": totals,
            "financial": fin, "deliveries": dels, "important": imp, "pdfs": pdfs, "filtered_emails": filtered,
        }
