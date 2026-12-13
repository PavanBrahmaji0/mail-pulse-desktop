"""Unit and API integration tests for MailPulse Desktop."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from pypdf import PdfWriter

import app as web_app
from analyzer import EmailAnalysis, OllamaAnalyzer, heuristic_analyze, inline_json_schema
from config import AppConfig
from database import Database
from email_client import FetchedEmail, FetchedPDF, html_to_text
from icon_gen import write_ico
from pipeline import ScanPipeline


def _make_cfg(tmp_path: Path) -> AppConfig:
    data = tmp_path / "data"
    return AppConfig(
        data_dir=data,
        db_path=data / "mailpulse.db",
        attachments_dir=data / "attachments",
        extracted_dir=data / "extracted",
        tokens_dir=data / "tokens",
        temp_dir=data / ".tmp",
        web_host="127.0.0.1",
        web_port=8765,
        ollama_base_url="http://localhost:11434/v1",
        ollama_model="qwen2.5",
        ollama_api_key="ollama",
        ollama_timeout=10.0,
        llm_max_input_chars=8000,
        ocr_backend="off",
        ocr_dpi=200,
        ocr_language=None,
        default_lookback_days=14,
        default_unread_only=False,
        default_max_emails=20,
        seed_pdf_passwords=["secretpdf"],
    )


def _make_pdf_bytes(tmp_path: Path, name: str, password: str | None = None) -> bytes:
    p = tmp_path / name
    w = PdfWriter()
    w.add_blank_page(300, 300)
    if password:
        w.encrypt(password)
    with p.open("wb") as fh:
        w.write(fh)
    return p.read_bytes()


def test_html_to_text_and_icon_gen(tmp_path: Path):
    html = "<html><head><style>body{color:red}</style></head><body><h1>Order Shipped</h1><p>Tracking ID: AWB12345678</p></body></html>"
    txt = html_to_text(html)
    assert "Order Shipped" in txt
    assert "AWB12345678" in txt
    assert "color:red" not in txt

    ico = write_ico(tmp_path / "app_icon.ico", sizes=(16, 32))
    assert ico.exists() and ico.stat().st_size > 100


def test_heuristic_categorization_and_spam_filter():
    # Spam / promo
    promo = heuristic_analyze(
        sender_name="Store Deals",
        sender_email="promo@deals.example",
        subject="50% OFF Black Friday Sale Ends Tonight!",
        received_date="2026-12-10",
        body_text="Click here to unsubscribe from our newsletter.",
        list_unsubscribe=True,
        pdf_contexts=[],
    )
    assert promo.is_spam_or_promo is True
    assert promo.primary_category == "filtered"

    # Delivery
    deliv = heuristic_analyze(
        sender_name="Amazon",
        sender_email="ship@amazon.in",
        subject="Your order has been shipped",
        received_date="2026-12-11",
        body_text="Tracking ID: AMZ987654321 Expected delivery: 2026-12-15 https://track.amazon.in/123",
        list_unsubscribe=False,
        pdf_contexts=[],
    )
    assert deliv.is_spam_or_promo is False
    assert deliv.primary_category == "deliveries"
    assert len(deliv.deliveries) == 1
    assert deliv.deliveries[0].tracking_number == "AMZ987654321"
    assert deliv.deliveries[0].expected_date == "2026-12-15"

    # Security Alert
    sec = heuristic_analyze(
        sender_name="Google",
        sender_email="no-reply@accounts.google.com",
        subject="Security alert: New sign-in on Windows",
        received_date="2026-12-12",
        body_text="We noticed a new sign-in to your account. Action required if this wasn't you.",
        list_unsubscribe=False,
        pdf_contexts=[],
    )
    assert sec.primary_category == "important"
    assert sec.important_items[0].kind == "security_alert"
    assert sec.important_items[0].priority == "High"


def test_ollama_schema_and_parse():
    schema = inline_json_schema(EmailAnalysis.model_json_schema())
    assert "$defs" not in json.dumps(schema)
    raw = """```json
    {
      "is_spam_or_promo": false,
      "primary_category": "financial",
      "priority": "High",
      "summary": "HDFC Credit Card bill of INR 12,400 due 2026-12-20.",
      "financial_items": [
        {
          "vendor": "HDFC Bank",
          "change_type": "bill_due",
          "amount": 12400.0,
          "currency": "₹",
          "due_date": "2026-12-20",
          "account_last_4": "XXXX9012",
          "is_anomaly": false,
          "urgency": "High",
          "summary": "Credit card bill due"
        }
      ],
      "deliveries": [],
      "important_items": [],
      "pdf_summaries": [{"file_name": "stmt.pdf", "category": "Financial", "summary": "Card statement"}]
    }
    ```"""
    parsed = OllamaAnalyzer._parse(raw)
    assert parsed.financial_items[0].currency == "INR"
    assert parsed.financial_items[0].account_last_4 == "9012"


def test_pipeline_caching_and_pdf_unlock(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.seed_from_config(cfg)
    db.update_settings({"use_llm": False})

    acc = db.upsert_account(
        {
            "name": "Personal IMAP",
            "provider": "imap",
            "email_address": "me@example.com",
            "imap_host": "imap.example.com",
            "imap_password": "app-pw",
        }
    )

    locked_pdf = _make_pdf_bytes(tmp_path, "locked.pdf", password="manual_only_pw")
    email_obj = FetchedEmail(
        account_id=acc["id"],
        message_id="<msg-1@example.com>",
        sender_name="HDFC Bank",
        sender_email="alerts@hdfcbank.net",
        subject="Your Credit Card Statement - Amount Due INR 8,500",
        received_at="2026-12-12T10:00:00+00:00",
        received_date="2026-12-12",
        body_text="Total Amount Due: INR 8,500.00. Due Date: 2026-12-22.",
        pdfs=[FetchedPDF(filename="statement.pdf", payload=locked_pdf)],
    )

    pipe = ScanPipeline(cfg, db)
    with patch("pipeline.fetch_imap_emails", return_value=([email_obj], 1, 0)):
        res = pipe.run()

    assert res["emails_fetched"] == 1
    assert res["pdfs_decrypt_failed"] == 1
    assert db.is_email_cached(acc["id"], "<msg-1@example.com>") is True

    dash = db.query_dashboard()
    assert dash["stats"]["financial_count"] == 1
    assert dash["stats"]["encrypted_pending"] == 1

    # Unlock PDF with manual password using mocked OCR extraction
    pdf_id = dash["pdfs"][0]["id"]
    fake_ocria = {
        "document": {"file_name": "statement.pdf", "page_count": 1, "size_bytes": 500},
        "key_values": {"Total Amount Due": "INR 8,500.00"},
        "tables": [],
        "form_fields": {},
        "pages": [{"page": 1, "headings": ["HDFC"], "markdown": "Total Amount Due INR 8,500.00", "text": "Total Amount Due INR 8,500.00"}],
        "processing": {"ocr_backend": "off", "dpi": 200, "seconds": 0.1},
    }
    with patch("pipeline.extract_pdf", return_value=fake_ocria):
        unlock_res = pipe.unlock_pdf(pdf_id, "manual_only_pw")

    assert unlock_res["ok"] is True
    dash2 = db.query_dashboard()
    assert dash2["stats"]["encrypted_pending"] == 0
    assert dash2["pdfs"][0]["status"] == "success"


def test_fastapi_routes(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.seed_from_config(cfg)

    with patch.object(web_app, "cfg", cfg), patch.object(web_app, "db", db):
        client = TestClient(web_app.app)
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/dashboard").status_code == 200

        r_acc = client.post(
            "/api/accounts",
            json={
                "name": "Work Gmail",
                "provider": "imap",
                "email_address": "work@gmail.com",
                "imap_password": "abcd",
            },
        )
        assert r_acc.status_code == 200
        aid = r_acc.json()["account"]["id"]

        r_set = client.put("/api/settings", json={"pdf_passwords": ["pw1", "pw2"], "lookback_days": 30})
        assert r_set.status_code == 200
        assert r_set.json()["settings"]["lookback_days"] == 30

        assert client.delete(f"/api/accounts/{aid}").status_code == 200
