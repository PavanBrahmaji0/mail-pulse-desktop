"""AI & heuristic email + PDF content analyzer, categorizer, and spam filter.

Categorizes each email + attached PDFs into Financial Changes, Deliveries & Orders,
Important & Actionable Emails, or Spam / Promotional Clutter (filtered out).
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

Priority = Literal["High", "Medium", "Low"]
_CURRENCY = {"₹": "INR", "RS": "INR", "RS.": "INR", "RUPEES": "INR", "INR": "INR",
             "$": "USD", "USD": "USD", "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP"}


def _iso_date(v: Any) -> str | None:
    """Accept only strict, valid YYYY-MM-DD strings."""
    s = str(v or "").strip()
    try:
        return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) and date.fromisoformat(s) else None
    except ValueError:
        return None


IsoDate = Annotated[str | None, BeforeValidator(_iso_date), Field(description="YYYY-MM-DD or null.")]


class FinancialChange(BaseModel):
    vendor: str = Field(description="Bank, merchant, card issuer, or subscription service.")
    change_type: Literal["debit", "credit", "bill_due", "statement_balance", "subscription_change", "anomaly", "other"] = "other"
    amount: float | None = None
    currency: str | None = None
    due_date: IsoDate = None
    account_last_4: str | None = None
    is_anomaly: bool = Field(default=False, description="True if unusual/unexpected charge, duplicate charge, or subscription price hike.")
    urgency: Priority = "Low"
    summary: str

    @field_validator("currency", mode="before")
    @classmethod
    def _norm_currency(cls, v: Any) -> str | None:
        text = str(v or "").strip().upper()
        return _CURRENCY.get(text, text) or None

    @field_validator("account_last_4", mode="before")
    @classmethod
    def _norm_last4(cls, v: Any) -> str | None:
        digits = re.sub(r"\D", "", str(v or ""))
        return digits[-4:] if len(digits) >= 4 else None


class DeliveryUpdate(BaseModel):
    merchant: str
    item_summary: str
    status: Literal["ordered", "shipped", "in_transit", "out_for_delivery", "delivered", "delayed", "cancelled"] = "ordered"
    carrier: str | None = None
    tracking_number: str | None = None
    tracking_url: str | None = None
    expected_date: IsoDate = None


class ImportantUpdate(BaseModel):
    kind: Literal["deadline", "security_alert", "travel_booking", "appointment", "policy_notice", "action_required", "other"] = "other"
    priority: Priority = "Medium"
    deadline: IsoDate = None
    action_required: str | None = None
    takeaways: list[str] = Field(default_factory=list)


class PDFSummaryItem(BaseModel):
    file_name: str
    category: str = "Other"
    summary: str


class EmailAnalysis(BaseModel):
    is_spam_or_promo: bool = Field(
        default=False,
        description="True ONLY for marketing newsletters, spam, sales promos, or bulk social digests with no financial, order, security, or personal action relevance.",
    )
    filter_reason: str | None = None
    primary_category: Literal["financial", "deliveries", "important", "filtered", "other"] = "other"
    priority: Priority = "Low"
    summary: str = Field(description="1-2 concise sentences summarizing the email and any attached PDFs.")
    financial_items: list[FinancialChange] = Field(default_factory=list)
    deliveries: list[DeliveryUpdate] = Field(default_factory=list)
    important_items: list[ImportantUpdate] = Field(default_factory=list)
    pdf_summaries: list[PDFSummaryItem] = Field(default_factory=list)


def inline_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    defs: dict[str, Any] = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, list):
            return [resolve(i) for i in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            if name not in defs:
                raise KeyError(f"Unresolvable $ref {node['$ref']!r}")
            return {**resolve(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}}
        return {k: resolve(v) for k, v in node.items() if k != "$defs"}

    return resolve(schema)


SYSTEM_PROMPT = """You are MailPulse, a private local email & PDF intelligence assistant.
Given an email's metadata, body text, and any extracted PDF attachment text/key-values/tables,
produce ONLY a JSON object matching the schema.

Rules:
1. Filter clutter: set is_spam_or_promo=true and primary_category="filtered" ONLY for promotional offers,
   marketing newsletters, cold outreach, or bulk digests that contain NO real financial transactions,
   bills, order/delivery updates, security alerts, bookings, or personal action items.
2. Never filter emails with PDF invoices, statements, receipts, tickets, or security alerts.
3. financial_items: extract every relevant debit, credit, bill_due, statement_balance,
   subscription_change (price increase/renewal change), or anomaly (unusual/unrecognized charge).
4. deliveries: extract order confirmations, shipping notices, tracking numbers, tracking URLs,
   carriers, status (ordered/shipped/in_transit/out_for_delivery/delivered/delayed/cancelled),
   and expected_date (YYYY-MM-DD or null).
5. important_items: extract deadlines, security/login alerts, travel/appointment bookings,
   policy/account notices, or messages needing a reply/follow-up, with bullet takeaways.
6. Dates must be strict YYYY-MM-DD or null. Today's date is {today}."""

_SCHEMA = inline_json_schema(EmailAnalysis.model_json_schema())


def normalize_base_url(url: str) -> str:
    """Use 127.0.0.1 instead of ``localhost``: on Windows, ``localhost`` tries IPv6 first and
    stalls ~2s per new connection when Ollama only listens on IPv4."""
    return re.sub(r"//localhost(?=[:/]|$)", "//127.0.0.1", url.strip().rstrip("/"))


def ollama_ping(base_url: str, timeout: float = 1.5) -> bool:
    """Cheap reachability check (no OpenAI client import)."""
    try:
        with urllib.request.urlopen(f"{normalize_base_url(base_url)}/models", timeout=timeout) as r:
            return r.status == 200
    except Exception as exc:  # noqa: BLE001
        logger.debug("Ollama ping failed at %s: %s", base_url, exc)
        return False


class OllamaAnalyzer:
    """Structured email + PDF analyzer using a local Ollama server."""

    def __init__(self, *, base_url: str, model: str, api_key: str = "ollama", timeout: float = 180.0, max_chars: int = 12000) -> None:
        self.model = model
        self.base_url = normalize_base_url(base_url)
        self.timeout = timeout
        self.api_key = api_key or "ollama"
        self.max_chars = max(2000, max_chars)
        self.schema = _SCHEMA
        self._client: Any = None
        self._schema_supported: bool | None = None

    @property
    def client(self) -> Any:
        if self._client is None:  # lazy: importing/creating the OpenAI client costs ~1s
            from openai import OpenAI

            self._client = OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout, max_retries=1)
        return self._client

    def ping(self, timeout: float = 1.5) -> bool:
        return ollama_ping(self.base_url, timeout)

    def analyze(self, *, sender_name: str, sender_email: str, subject: str, received_date: str,
                body_text: str, pdf_contexts: list[dict[str, Any]]) -> EmailAnalysis:
        pdf_section = "".join(
            f"\n--- PDF Attachment: {p['file_name']} ---\n"
            f"Key/Values: {json.dumps(dict(list((p.get('key_values') or {}).items())[:30]), ensure_ascii=False)}\n"
            f"Content:\n{(p.get('markdown') or '')[:4000]}\n"
            for p in pdf_contexts
        )
        combined = (
            f"From: {sender_name} <{sender_email}>\nDate: {received_date}\nSubject: {subject}\n\n"
            f"Email Body:\n{body_text[:6000]}\n{pdf_section}"
        )[: self.max_chars]
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT.format(today=date.today().isoformat())},
            {"role": "user", "content": combined + "\n\nReturn the JSON object now."},
        ]
        last_err: Exception | None = None
        for _ in range(2):
            raw = self._complete(messages)
            try:
                return self._parse(raw)
            except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                last_err = exc
                messages += [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": f"Invalid JSON ({str(exc)[:500]}). Return valid JSON matching schema."},
                ]
        raise RuntimeError(f"Ollama analysis failed: {last_err}")

    def _complete(self, messages: list[dict[str, str]]) -> str:
        from openai import BadRequestError

        local = list(messages)
        if self._schema_supported is False:
            fmt: dict[str, Any] = {"type": "json_object"}
            local[0] = {"role": "system", "content": messages[0]["content"] + "\n\nSchema:\n" + json.dumps(self.schema)}
        else:
            fmt = {"type": "json_schema", "json_schema": {"name": "email_analysis", "schema": self.schema, "strict": True}}
        try:
            resp = self.client.chat.completions.create(model=self.model, messages=local, temperature=0, response_format=fmt)
            self._schema_supported = self._schema_supported is not False
        except BadRequestError as exc:
            if self._schema_supported is not False and "format" in str(exc).lower():
                self._schema_supported = False
                return self._complete(messages)
            raise RuntimeError(f"LLM rejected request: {exc}") from exc
        content = (resp.choices[0].message.content if resp.choices else "") or ""
        if not content.strip():
            raise RuntimeError("Empty LLM response")
        return content

    @staticmethod
    def _parse(raw: str) -> EmailAnalysis:
        text = raw.strip()
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
        if fence:
            text = fence.group(1)
        elif not text.startswith("{"):
            s, e = text.find("{"), text.rfind("}")
            if s == -1 or e == -1:
                raise ValueError("No JSON object found")
            text = text[s : e + 1]
        return EmailAnalysis.model_validate_json(text)


# --------------------------------------------------------------------------- #
# Deterministic Heuristic Analyzer (fast & offline fallback)
# --------------------------------------------------------------------------- #
_MONEY_RE = re.compile(r"(?P<cur>₹|Rs\.?|INR|\$|USD|€|EUR|£|GBP)\s*(?P<num>[\d,]+(?:\.\d+)?)", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{2})[/-](\d{2})[/-](\d{4})\b")
_TRACKING_RE = re.compile(r"(?:tracking(?:\s*(?:id|no|number|#))?|awb)\s*[:#-]?\s*([A-Z0-9-]{8,28})", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_LAST4_RE = re.compile(r"(?:xx+|ending\s*(?:in|with)|card\s*no\.?)\s*[-*xX]*(\d{4})\b", re.IGNORECASE)
_DUE_RE = re.compile(r"due\s*(?:date|by|on)?[:\s-]+([^\n]{6,25})", re.IGNORECASE)
_EXPECTED_RE = re.compile(r"(?:expected|arriving|delivery\s*(?:date|by))[:\s-]+([^\n]{6,25})", re.IGNORECASE)
_DEADLINE_RE = re.compile(r"(?:deadline|before|by)[:\s-]+([^\n]{6,25})", re.IGNORECASE)

KW_FINANCIAL = ("statement", "credit card", "bill due", "amount due", "debited", "credited", "transaction", "invoice",
                "receipt", "payment", "subscription", "renewal", "emi", "bank", "upi", "neft", "rtgs", "balance", "tax", "itr")
KW_DELIVERY = ("order confirmed", "shipped", "dispatched", "out for delivery", "delivered", "tracking", "awb",
               "expected delivery", "shipment", "courier", "package", "amazon", "flipkart", "swiggy", "zomato",
               "bluedart", "delhivery", "fedex", "dhl")
KW_IMPORTANT = ("security alert", "new sign-in", "new login", "password", "2fa", "otp", "unauthorized", "deadline",
                "action required", "urgent", "verify your account", "flight", "pnr", "boarding", "appointment",
                "interview", "policy update", "terms of service", "passport")
KW_PROMO = ("unsubscribe", "view in browser", "limited time offer", "% off", "flat discount", "sale ends",
            "newsletter", "digest", "black friday", "promo code", "coupon")
# First match wins.
DELIVERY_STATUS = (("delivered", ("delivered",)), ("out_for_delivery", ("out for delivery",)), ("in_transit", ("in transit",)),
                   ("shipped", ("shipped", "dispatched")), ("delayed", ("delayed",)), ("cancelled", ("cancelled",)))
IMPORTANT_KIND = (
    ("security_alert", "High", ("security alert", "new sign-in", "new login", "unauthorized", "suspicious")),
    ("travel_booking", "Medium", ("flight", "pnr", "hotel", "itinerary", "booking")),
    ("appointment", "Medium", ("appointment", "interview", "passport")),
    ("deadline", "High", ("deadline", "due", "last date")),
    ("policy_notice", "Medium", ("policy", "terms of service", "notice")),
    ("action_required", "High", ("action required", "verify")),
)


def _has(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)


def _extract_money(text: str) -> tuple[float | None, str | None]:
    m = _MONEY_RE.search(text)
    if not m:
        return None, None
    raw_cur = m.group("cur").upper().rstrip(".")
    try:
        return float(m.group("num").replace(",", "")), _CURRENCY.get(raw_cur, raw_cur)
    except ValueError:
        return None, None


def _extract_date(text: str) -> str | None:
    m = _ISO_DATE_RE.search(text)
    if m and _iso_date(m.group(1)):
        return m.group(1)
    if m2 := _DMY_DATE_RE.search(text):
        try:
            return date(int(m2.group(3)), int(m2.group(2)), int(m2.group(1))).isoformat()
        except ValueError:
            pass
    return None


def _date_after(pattern: re.Pattern[str], text: str) -> str | None:
    m = pattern.search(text)
    return _extract_date(m.group(1)) if m else None


def heuristic_analyze(*, sender_name: str, sender_email: str, subject: str, received_date: str, body_text: str,
                      list_unsubscribe: bool, pdf_contexts: list[dict[str, Any]]) -> EmailAnalysis:
    """Rule-based categorization & extraction when Ollama is disabled or unavailable."""
    kv_all: dict[str, Any] = {}
    for p in pdf_contexts:
        kv_all.update(p.get("key_values") or {})
    combined = f"{subject}\n{body_text}\n" + "\n".join(p.get("markdown", "") for p in pdf_contexts)
    lower = combined.lower()

    has_pdfs = bool(pdf_contexts)
    is_fin, is_del, is_imp = _has(lower, KW_FINANCIAL), _has(lower, KW_DELIVERY), _has(lower, KW_IMPORTANT)
    if (list_unsubscribe or _has(lower, KW_PROMO)) and not (has_pdfs or is_fin or is_del or is_imp):
        return EmailAnalysis(
            is_spam_or_promo=True, filter_reason="Promotional or newsletter content", primary_category="filtered",
            priority="Low", summary=f"Filtered promotional/newsletter email from {sender_name}: {subject}",
        )

    financial: list[FinancialChange] = []
    deliveries: list[DeliveryUpdate] = []
    important: list[ImportantUpdate] = []
    amount, currency = _extract_money(combined)

    if is_fin or (has_pdfs and amount is not None):
        due = next((d for k, v in kv_all.items() if "due" in k.lower() and (d := _extract_date(str(v)))), None)
        due = due or _date_after(_DUE_RE, combined)
        is_anom = _has(lower, ("unusual", "suspicious", "anomal", "price increase", "rate change"))
        if is_anom:
            ctype = "anomaly" if _has(lower, ("unusual", "suspicious")) else "subscription_change"
        elif "credit card" in lower or "amount due" in lower or due:
            ctype = "bill_due"
        elif "credited" in lower or "refund" in lower:
            ctype = "credit"
        elif "statement" in lower and "balance" in lower:
            ctype = "statement_balance"
        else:
            ctype = "debit" if amount is not None else "other"
        soon = due and (date.fromisoformat(due) - date.today()).days <= 7
        last4 = _LAST4_RE.search(combined)
        financial.append(FinancialChange(
            vendor=sender_name or "Unknown", change_type=ctype, amount=amount, currency=currency, due_date=due,
            account_last_4=last4.group(1) if last4 else None, is_anomaly=is_anom,
            urgency="High" if is_anom or soon else ("Medium" if due else "Low"),
            summary=subject + (f" ({currency or ''} {amount:,.2f})" if amount is not None else ""),
        ))

    if is_del:
        trk = _TRACKING_RE.search(combined)
        urls = [u for u in _URL_RE.findall(body_text) if _has(u.lower(), ("track", "ship", "order", "deliv"))]
        deliveries.append(DeliveryUpdate(
            merchant=sender_name or "Merchant", item_summary=subject,
            status=next((s for s, kws in DELIVERY_STATUS if _has(lower, kws)), "ordered"),
            tracking_number=trk.group(1) if trk else None, tracking_url=urls[0] if urls else None,
            expected_date=_date_after(_EXPECTED_RE, combined),
        ))

    if is_imp:
        kind, prio = next(((k, p) for k, p, kws in IMPORTANT_KIND if _has(lower, kws)), ("other", "Medium"))
        important.append(ImportantUpdate(
            kind=kind, priority=prio, deadline=_date_after(_DEADLINE_RE, combined),
            action_required=subject if kind in ("security_alert", "action_required", "deadline") else None,
            takeaways=[ln.strip() for ln in body_text.splitlines() if ln.strip()][:3],
        ))

    primary = "financial" if financial else "deliveries" if deliveries else "important" if important else "other"
    high = any(i.priority == "High" for i in important) or any(f.urgency == "High" for f in financial)
    return EmailAnalysis(
        primary_category=primary,
        priority="High" if high else ("Medium" if financial or deliveries or important else "Low"),
        summary=f"{subject} — from {sender_name}." + (f" ({len(pdf_contexts)} PDF attached)" if pdf_contexts else ""),
        financial_items=financial, deliveries=deliveries, important_items=important,
        pdf_summaries=[
            PDFSummaryItem(file_name=p["file_name"], category=primary.capitalize(),
                           summary=f"Extracted {len(p.get('key_values') or {})} key/value fields via OCR.")
            for p in pdf_contexts
        ],
    )
