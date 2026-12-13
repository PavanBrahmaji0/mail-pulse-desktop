"""Multi-account IMAP and Gmail OAuth2 email & PDF attachment fetcher.

Only messages that are not already in the local cache are downloaded in full: Message-IDs
are checked first (one IMAP round trip / Gmail metadata call), then new bodies are fetched.
"""

from __future__ import annotations

import base64
import email
import email.utils
import imaplib
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)

MAX_BODY = 25000
IMAP_BATCH = 10
IsCached = Callable[[str, str], bool]
OnProgress = Callable[[int, int], None]


@dataclass
class FetchedPDF:
    """Raw PDF attachment bytes extracted from an email."""

    filename: str
    payload: bytes


@dataclass
class FetchedEmail:
    """Normalized email message + body text + PDF attachments."""

    account_id: str
    message_id: str
    sender_name: str
    sender_email: str
    subject: str
    received_at: str  # ISO timestamp
    received_date: str  # YYYY-MM-DD
    body_text: str
    list_unsubscribe: bool = False
    pdfs: list[FetchedPDF] = field(default_factory=list)


class _HTMLTextExtractor(HTMLParser):
    """Lightweight stdlib HTML -> readable text converter."""

    _SKIP = {"script", "style", "head", "noscript", "svg"}
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table", "section"}

    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK and not self._skip:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK and not self._skip:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._chunks.append(data)

    def get_text(self) -> str:
        text = re.sub(r"[ \t]+", " ", "".join(self._chunks))
        text = re.sub(r" *\n *", "\n", text)
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def html_to_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        parser.close()
        return parser.get_text()
    except Exception:  # noqa: BLE001
        return re.sub(r"<[^>]+>", " ", html)


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:  # noqa: BLE001
        return value.strip()


def split_sender(value: str | None) -> tuple[str, str]:
    name, addr = email.utils.parseaddr(decode_mime_header(value))
    addr = addr.lower()
    return (name or (addr.split("@", 1)[0] if addr else "Unknown")), addr


def parse_email_datetime(value: str | None) -> tuple[str, str]:
    """Return ``(iso_timestamp, YYYY-MM-DD)``."""
    dt = None
    try:
        dt = email.utils.parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError, IndexError):
        pass
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds"), dt.date().isoformat()


def _decode_bytes(payload: bytes | None, charset: str | None) -> str:
    if not payload:
        return ""
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data.encode("ascii") + b"=" * (-len(data) % 4))


def _is_pdf(filename: str, mime: str) -> bool:
    return filename.lower().endswith(".pdf") or mime == "application/pdf"


def _add_pdf(pdfs: list[FetchedPDF], filename: str, raw: Any) -> None:
    if isinstance(raw, bytes) and raw.lstrip().startswith(b"%PDF"):
        pdfs.append(FetchedPDF(filename=filename or "attachment.pdf", payload=raw))


def _body(plain: list[str], html: list[str]) -> str:
    body = "\n\n".join(plain).strip() or (html_to_text("\n\n".join(html)) if html else "")
    return body[:MAX_BODY]


def _make_email(account_id: str, mid: str, header: Callable[[str], str | None], body: str,
                pdfs: list[FetchedPDF]) -> FetchedEmail:
    sender_name, sender_email = split_sender(header("from"))
    received_at, received_date = parse_email_datetime(header("date"))
    return FetchedEmail(
        account_id=account_id, message_id=mid, sender_name=sender_name, sender_email=sender_email,
        subject=decode_mime_header(header("subject")) or "(No Subject)", received_at=received_at,
        received_date=received_date, body_text=body, list_unsubscribe=bool(header("list-unsubscribe")), pdfs=pdfs,
    )


def _extract_imap_body_and_pdfs(msg: Message) -> tuple[str, list[FetchedPDF]]:
    plain: list[str] = []
    html: list[str] = []
    pdfs: list[FetchedPDF] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        ctype = part.get_content_type().lower()
        filename = decode_mime_header(part.get_filename())
        if _is_pdf(filename, ctype):
            _add_pdf(pdfs, filename, part.get_payload(decode=True))
        elif part.get_content_disposition() != "attachment" and ctype in ("text/plain", "text/html"):
            txt = _decode_bytes(part.get_payload(decode=True), part.get_content_charset())
            if txt.strip():
                (plain if ctype == "text/plain" else html).append(txt.strip())
    return _body(plain, html), pdfs


# --------------------------------------------------------------------------- #
# IMAP Account Fetcher
# --------------------------------------------------------------------------- #
@contextmanager
def _imap(account: dict[str, Any], timeout: int) -> Iterator[tuple[imaplib.IMAP4_SSL, str, str]]:
    host = account.get("imap_host") or "imap.gmail.com"
    user = account.get("imap_username") or account.get("email_address") or ""
    pw = account.get("imap_password") or ""
    folder = account.get("imap_folder") or "INBOX"
    if not user or not pw:
        raise ValueError("IMAP username and password are required.")
    conn = imaplib.IMAP4_SSL(host, int(account.get("imap_port") or 993), timeout=timeout)
    try:
        conn.login(user, pw)
        status, data = conn.select(folder, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not open IMAP folder '{folder}'")
        yield conn, host, f"{folder}: {data[0].decode() if data and data[0] else '?'} messages"
    finally:
        for fn in (conn.close, conn.logout):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass


def test_imap_account(account: dict[str, Any]) -> str:
    with _imap(account, timeout=15) as (_, host, info):
        return f"Connected to {host} ({info})"


def _imap_fetch(conn: imaplib.IMAP4_SSL, seqs: list[bytes], query: str) -> dict[bytes, bytes]:
    """Fetch many messages in one round trip -> {sequence number: payload}."""
    st, data = conn.fetch(b",".join(seqs).decode(), query)
    if st != "OK":
        return {}
    return {part[0].split(None, 1)[0]: part[1] for part in data or [] if isinstance(part, tuple)}


def fetch_imap_emails(account: dict[str, Any], *, lookback_days: int, unread_only: bool, max_emails: int,
                      is_cached: IsCached, on_progress: OnProgress | None = None) -> tuple[list[FetchedEmail], int, int]:
    """Return ``(new_emails, scanned_count, skipped_cached_count)``."""
    terms = (["UNSEEN"] if unread_only else []) + (
        ["SINCE", (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%d-%b-%Y")]
        if lookback_days > 0 else [])
    criteria = " ".join(terms) or "ALL"
    fetched: list[FetchedEmail] = []

    with _imap(account, timeout=25) as (conn, _, _):
        status, data = conn.search(None, criteria)
        if status != "OK":
            raise RuntimeError(f"IMAP search failed for {criteria!r}")
        seqs = list(reversed(data[0].split() if data and data[0] else []))  # newest first
        seqs = seqs[:max_emails] if max_emails > 0 else seqs
        if not seqs:
            return [], 0, 0

        headers = _imap_fetch(conn, seqs, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        mids = {s: (email.message_from_bytes(headers.get(s, b"")).get("Message-ID") or "").strip()
                or f"imap-uid-{s.decode(errors='ignore')}" for s in seqs}
        new = [s for s in seqs if not is_cached(account["id"], mids[s])]

        for start in range(0, len(new), IMAP_BATCH):
            batch = new[start : start + IMAP_BATCH]
            if on_progress:
                on_progress(min(start + len(batch), len(new)), len(new))
            for seq, raw in _imap_fetch(conn, batch, "(BODY.PEEK[])").items():
                msg = email.message_from_bytes(raw)
                body, pdfs = _extract_imap_body_and_pdfs(msg)
                fetched.append(_make_email(account["id"], mids.get(seq) or f"imap-uid-{seq.decode()}", msg.get, body, pdfs))

    return fetched, len(seqs), len(seqs) - len(new)


# --------------------------------------------------------------------------- #
# Gmail OAuth2 Account Fetcher
# --------------------------------------------------------------------------- #
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def _build_gmail_service(account: dict[str, Any], tokens_dir: Path) -> Any:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError("Gmail API packages missing. Run: pip install google-api-python-client google-auth-oauthlib") from exc

    cred_path = Path(account.get("gmail_credentials_path") or "./credentials.json")
    token_path = Path(account.get("gmail_token_path") or tokens_dir / f"{account['id']}_token.json")
    token_path.parent.mkdir(parents=True, exist_ok=True)

    creds: Any = Credentials.from_authorized_user_file(str(token_path), GMAIL_SCOPES) if token_path.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not cred_path.exists():
                raise FileNotFoundError(f"Gmail OAuth credentials file not found: {cred_path}")
            creds = InstalledAppFlow.from_client_secrets_file(str(cred_path), GMAIL_SCOPES).run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def test_gmail_account(account: dict[str, Any], tokens_dir: Path) -> str:
    profile = _build_gmail_service(account, tokens_dir).users().getProfile(userId="me").execute()
    return f"Connected to Gmail ({profile.get('emailAddress', 'me')})"


def _gmail_parts(msgs: Any, gid: str, payload: dict[str, Any]) -> tuple[str, list[FetchedPDF]]:
    plain: list[str] = []
    html: list[str] = []
    pdfs: list[FetchedPDF] = []
    stack = [payload]
    while stack:
        part = stack.pop()
        stack.extend(reversed(part.get("parts", [])))
        mime = (part.get("mimeType") or "").lower()
        filename = part.get("filename") or ""
        body = part.get("body", {})
        data = body.get("data")
        if _is_pdf(filename, mime):
            if not data and body.get("attachmentId"):
                data = msgs.attachments().get(userId="me", messageId=gid, id=body["attachmentId"]).execute().get("data")
            if data:
                _add_pdf(pdfs, filename, _b64(data))
        elif data and mime in ("text/plain", "text/html"):
            txt = _b64(data).decode("utf-8", errors="replace").strip()
            if txt:
                (plain if mime == "text/plain" else html).append(txt)
    return _body(plain, html), pdfs


def fetch_gmail_emails(account: dict[str, Any], tokens_dir: Path, *, lookback_days: int, unread_only: bool,
                       max_emails: int, is_cached: IsCached,
                       on_progress: OnProgress | None = None) -> tuple[list[FetchedEmail], int, int]:
    msgs = _build_gmail_service(account, tokens_dir).users().messages()
    query = " ".join((["is:unread"] if unread_only else []) + ([f"newer_than:{lookback_days}d"] if lookback_days > 0 else []))

    ids: list[str] = []
    page_token: str | None = None
    while True:
        resp = msgs.list(userId="me", q=query, pageToken=page_token, maxResults=min(100, max_emails or 100)).execute()
        ids += [m["id"] for m in resp.get("messages", [])]
        page_token = resp.get("nextPageToken")
        if not page_token or (max_emails > 0 and len(ids) >= max_emails):
            break
    ids = ids[:max_emails] if max_emails > 0 else ids

    fetched: list[FetchedEmail] = []
    skipped = 0
    for idx, gid in enumerate(ids, start=1):
        if on_progress:
            on_progress(idx, len(ids))
        meta = msgs.get(userId="me", id=gid, format="metadata", metadataHeaders=["Message-ID"]).execute()
        mid = next((h.get("value", "").strip() for h in meta.get("payload", {}).get("headers", [])
                    if h["name"].lower() == "message-id"), "") or f"gmail-id-{gid}"
        if is_cached(account["id"], mid):
            skipped += 1
            continue
        payload = msgs.get(userId="me", id=gid, format="full").execute().get("payload", {})
        headers = {h["name"].lower(): h.get("value", "") for h in payload.get("headers", [])}
        body, pdfs = _gmail_parts(msgs, gid, payload)
        fetched.append(_make_email(account["id"], mid, headers.get, body, pdfs))
    return fetched, len(ids), skipped
