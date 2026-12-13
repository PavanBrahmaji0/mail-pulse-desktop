"""PDF decryption + LiteParse + OCRia-nano extraction engine."""

from __future__ import annotations

import io
import logging
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import liteparse
from liteparse import LiteParse, models
from pypdf import PdfReader, PdfWriter

logger = logging.getLogger(__name__)

OCRIA = "ocria-nano"
VALID_BACKENDS = {OCRIA, "tesseract", "off"}

_lock = threading.Lock()
_parsers: dict[tuple[str, int, str | None], LiteParse] = {}


_model_cache: list[dict[str, Any] | None] = []  # [] = not looked up yet


def get_ocria_model(refresh: bool = False) -> dict[str, Any] | None:
    """Installed ocria-nano model info (cached; listing models hits the disk)."""
    if refresh or not _model_cache:
        info = None
        try:
            m = next((m for m in models.list() if m.name.startswith(OCRIA)), None)
            if m:
                info = {"name": m.name, "version": m.version, "path": m.path, "size_bytes": m.size_bytes, "complete": m.complete}
        except Exception:  # noqa: BLE001
            pass
        _model_cache[:] = [info]
    return _model_cache[0]


def ocria_installed() -> bool:
    info = get_ocria_model()
    return bool(info and info.get("complete"))


def pull_ocria_model() -> dict[str, Any]:
    with _lock:
        models.pull(OCRIA, quiet=True)
        _parsers.clear()
    return get_ocria_model(refresh=True) or {"name": OCRIA, "complete": False}


def _resolve_backend(requested: str | None) -> tuple[bool, str | None]:
    choice = (requested or OCRIA).strip().lower()
    if choice not in VALID_BACKENDS:
        raise ValueError(f"Unsupported ocr_backend '{requested}'. Choose from: ocria-nano, tesseract, off.")
    if choice == "off":
        return False, None
    if choice == OCRIA and not ocria_installed():
        return True, "tesseract"
    return True, choice


def _parser(
    ocr_enabled: bool,
    backend: str | None,
    dpi: int,
    ocr_language: str | None,
    password: str | None,
) -> LiteParse:
    if password:
        return _make(ocr_enabled, backend, dpi, ocr_language, password)
    key = (backend or "off", dpi, ocr_language)
    if key not in _parsers:
        _parsers[key] = _make(ocr_enabled, backend, dpi, ocr_language, None)
    return _parsers[key]


def _make(
    ocr_enabled: bool,
    backend: str | None,
    dpi: int,
    ocr_language: str | None,
    password: str | None,
) -> LiteParse:
    kwargs: dict[str, Any] = {
        "ocr_enabled": ocr_enabled,
        "output_format": "markdown",
        "dpi": float(dpi),
        "extract_blocks": True,
        "extract_form_fields": True,
        "extract_document_metadata": True,
        "include_complexity": True,
        "continue_on_page_error": True,
        "password": password or None,
        "quiet": True,
    }
    if ocr_enabled and backend:
        kwargs["ocr_backend"] = backend
    if ocr_language:
        kwargs["ocr_language"] = ocr_language
    return LiteParse(**kwargs)


# --------------------------------------------------------------------------- #
# Decryption
# --------------------------------------------------------------------------- #
def is_pdf_encrypted(path: Path) -> bool:
    return bool(PdfReader(str(path)).is_encrypted)


def try_decrypt_pdf(path: Path, passwords: list[str], out_dir: Path) -> tuple[Path | None, str | None]:
    """Attempt to unlock ``path`` with each password in order (empty password first)."""
    data = path.read_bytes()
    for pw in dict.fromkeys(["", *passwords]):
        try:
            reader = PdfReader(io.BytesIO(data))
            if not reader.is_encrypted:
                return path, None
            if int(reader.decrypt(pw)) == 0:
                continue
            writer = PdfWriter(clone_from=reader)
            out_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f"{path.stem}_unlocked_", suffix=".pdf", dir=str(out_dir))
            with open(fd, "wb") as fh:
                writer.write(fh)
            return Path(tmp_name), pw
        except Exception:  # noqa: BLE001 - malformed/unsupported encryption: try next password
            continue
    return None, None


# --------------------------------------------------------------------------- #
# Key/value & table extraction
# --------------------------------------------------------------------------- #
_SEG_RE = re.compile(r"\S(?:.*?\S)?(?=\s{2,}|\s*$)")
_KEY_WORD = r"[A-Za-z][\w.&/()'#%-]*"
_INLINE_KV = re.compile(
    rf"(?:^|(?<=\s))(?P<key>{_KEY_WORD}(?:\s{_KEY_WORD}){{0,6}})\s?:\s*(?P<val>.*?)"
    rf"(?=\s+{_KEY_WORD}(?:\s{_KEY_WORD}){{0,6}}\s?:\s|$)"
)
_MONEY = r"(?:₹|Rs\.?|INR|\$|USD|€|EUR|£|GBP)\s*-?[\d,]+(?:\.\d+)?(?:\s*(?:Dr|Cr))?"
_LABEL_MONEY = re.compile(rf"^(?P<key>[A-Za-z][A-Za-z &/().'-]{{1,60}}?)\s+(?P<val>{_MONEY})$")
_LABEL_ONLY = re.compile(r"^[A-Za-z][A-Za-z0-9 &/().,'#-]{0,60}$")
_VALUE_LIKE = re.compile(r"[\d₹$€£@]|^[A-Z0-9][A-Z0-9 ./-]{2,}$")
_SKIP_KEYS = {"http", "https", "www", "mailto"}


def _segments(line: str) -> list[tuple[int, str]]:
    return [(m.start(), m.group(0)) for m in _SEG_RE.finditer(line)]


def _clean_key(key: str) -> str:
    return re.sub(r"\s+", " ", key).strip(" :-.*#|")


def _usable_key(key: str) -> bool:
    if not key or len(key) > 60 or key.lower() in _SKIP_KEYS:
        return False
    if len(key.split()) > 7:
        return False
    return bool(re.search(r"[A-Za-z]{2}", key))


class _KVCollector:
    def __init__(self) -> None:
        self.pairs: list[tuple[str, str, int]] = []
        self._open: dict[int, int] = {}

    def add(self, key: str, value: str, page: int, value_col: int | None) -> None:
        key, value = _clean_key(key), value.strip()
        if not _usable_key(key):
            return
        self.pairs.append((key, value, page))
        if value_col is not None:
            self._open[value_col] = len(self.pairs) - 1

    def continue_value(self, col: int, text: str) -> bool:
        for start, idx in self._open.items():
            if abs(start - col) <= 2:
                key, value, page = self.pairs[idx]
                self.pairs[idx] = (key, f"{value} {text}".strip() if value else text, page)
                return True
        return False

    def close_others(self, keep: set[int]) -> None:
        self._open = {c: i for c, i in self._open.items() if c in keep}

    def reset(self) -> None:
        self._open.clear()


def _kv_from_text(text: str, page: int, out: _KVCollector) -> None:
    for line in text.splitlines():
        if not line.strip():
            out.reset()
            continue
        segs = _segments(line)
        used_cols: set[int] = set()
        i = 0
        while i < len(segs):
            col, seg = segs[i]
            nxt = segs[i + 1] if i + 1 < len(segs) else None

            if seg.endswith(":") and _usable_key(_clean_key(seg[:-1])):
                if nxt and not nxt[1].endswith(":"):
                    out.add(seg[:-1], nxt[1], page, nxt[0])
                    used_cols.add(nxt[0])
                    i += 2
                else:
                    out.add(seg[:-1], "", page, nxt[0] if nxt else col + len(seg) + 2)
                    if nxt:
                        used_cols.add(nxt[0])
                    i += 1
                continue

            matches = [m for m in _INLINE_KV.finditer(seg) if m.group("val").strip()]
            if matches and not re.match(r"^\w+://", seg):
                for m in matches:
                    out.add(m.group("key"), m.group("val"), page, None)
                i += 1
                continue

            m = _LABEL_MONEY.match(seg)
            if m:
                out.add(m.group("key"), m.group("val"), page, None)
                i += 1
                continue

            if (
                nxt
                and _LABEL_ONLY.match(seg)
                and _VALUE_LIKE.search(nxt[1])
                and not nxt[1].endswith(":")
                and len(segs) <= 4
                and len(seg.split()) <= 6
            ):
                out.add(seg, nxt[1], page, nxt[0])
                used_cols.add(nxt[0])
                i += 2
                continue

            if out.continue_value(col, seg):
                used_cols.add(col)
            i += 1
        out.close_others(used_cols)


def _merge(pairs: list[tuple[str, str, int]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value, _page in pairs:
        if not value:
            continue
        if key in result:
            existing = result[key]
            if isinstance(existing, list):
                if value not in existing:
                    existing.append(value)
            elif existing != value:
                result[key] = [existing, value]
        else:
            result[key] = value
    return result


def _cell(c: Any) -> str:
    return re.sub(r"\s+", " ", (getattr(c, "text", "") or "")).strip()


def _table(block: Any, page: int) -> dict[str, Any] | None:
    rows = [[_cell(c) for c in r] for r in (block.rows or [])]
    header = [_cell(c) for c in (block.header or [])]
    rows = [r for r in rows if any(r)]
    if not header and rows:
        header, rows = rows[0], rows[1:]
    if not header and not rows:
        return None
    width = max([len(header)] + [len(r) for r in rows])
    cols: list[str] = []
    for idx in range(width):
        name = header[idx] if idx < len(header) and header[idx] else f"column_{idx + 1}"
        base, n = name, 2
        while name in cols:
            name, n = f"{base}_{n}", n + 1
        cols.append(name)
    records = [{cols[j]: (r[j] if j < len(r) else "") for j in range(width)} for r in rows]
    return {"page": page, "columns": cols, "row_count": len(records), "rows": records}


def _block_summary(block: Any) -> dict[str, Any]:
    bbox = getattr(block, "bbox", None)
    text = block.text.strip() if block.text else None
    if not text and block.lines:
        text = "\n".join(block.lines)
    return {
        "kind": block.kind,
        "level": block.level,
        "text": text,
        "row_count": len(block.rows) if block.rows is not None else None,
        "bbox": (
            {
                "x": round(bbox.x, 1),
                "y": round(bbox.y, 1),
                "width": round(bbox.width, 1),
                "height": round(bbox.height, 1),
            }
            if bbox is not None
            else None
        ),
    }


def _page_ocr_stats(page: Any) -> dict[str, Any]:
    items = page.text_items or []
    confs = [t.confidence for t in items if t.confidence is not None]
    return {
        "total_items": len(items),
        "ocr_items": len(confs),
        "avg_confidence": round(sum(confs) / len(confs), 3) if confs else None,
        "min_confidence": round(min(confs), 3) if confs else None,
    }


def _page_complexity(page: Any) -> dict[str, Any] | None:
    comp = getattr(page, "complexity", None)
    if comp is None:
        return None
    layout = getattr(comp, "layout", None)
    return {
        "needs_ocr": comp.needs_ocr,
        "reasons": list(comp.reasons or []),
        "native_text_length": comp.text_length,
        "full_page_image": comp.full_page_image,
        "layout": (
            {
                "column_count": layout.column_count,
                "ruled_table_count": layout.ruled_table_count,
                "is_complex": layout.is_complex,
                "reasons": list(layout.reasons or []),
            }
            if layout is not None
            else None
        ),
    }


def extract_pdf(
    data: bytes,
    filename: str = "document.pdf",
    password: str | None = None,
    *,
    ocr_backend: str = OCRIA,
    dpi: int = 300,
    ocr_language: str | None = None,
) -> dict[str, Any]:
    """Parse PDF bytes and return structured JSON (key_values, tables, pages, processing)."""
    if not 72 <= dpi <= 600:
        raise ValueError("DPI must be between 72 and 600.")
    ocr_enabled, active_backend = _resolve_backend(ocr_backend)
    clean_lang = (ocr_language or "").strip() or None

    started = time.perf_counter()
    with _lock:
        parser = _parser(ocr_enabled, active_backend, dpi, clean_lang, password)
        try:
            result = parser.parse(data)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "password" in msg.lower() or "encrypt" in msg.lower():
                raise ValueError("This PDF is password protected.") from exc
            raise ValueError(f"Could not parse PDF: {msg}") from exc
    elapsed = time.perf_counter() - started

    kv = _KVCollector()
    tables: list[dict[str, Any]] = []
    form_fields: dict[str, Any] = {}
    pages: list[dict[str, Any]] = []

    for page in result.pages:
        text = page.text or ""
        markdown = (page.markdown or "").strip()
        _kv_from_text(text, page.page_num, kv)
        headings: list[str] = []
        blocks: list[dict[str, Any]] = []
        for block in page.blocks or []:
            blocks.append(_block_summary(block))
            if block.kind in ("table", "merged_table"):
                t = _table(block, page.page_num)
                if t:
                    tables.append(t)
            elif block.kind == "heading" and block.text:
                headings.append(block.text.strip())
        for f in page.form_fields or []:
            value = f.value if f.value not in (None, "") else (f.checked if f.checked is not None else None)
            if value is not None or f.selected_options:
                form_fields[f.name or f.id] = f.selected_options or value
        pages.append(
            {
                "page": page.page_num,
                "label": page.page_label,
                "headings": headings,
                "text": "\n".join(line.rstrip() for line in text.splitlines()).strip("\n"),
                "markdown": markdown,
                "complexity": _page_complexity(page),
                "ocr_stats": _page_ocr_stats(page),
                "blocks": blocks,
            }
        )

    meta = result.doc_meta
    document = {
        "file_name": filename,
        "size_bytes": len(data),
        "page_count": result.total_pages or len(result.pages),
        "creator": result.creator,
        "producer": result.producer,
        "created": getattr(meta, "creation_date", None),
        "modified": getattr(meta, "mod_date", None),
        "pdf_version": getattr(meta, "file_version", None),
        "encrypted": getattr(meta, "is_encrypted", None),
    }
    model = get_ocria_model() if active_backend == OCRIA else None

    return {
        "document": {k: v for k, v in document.items() if v is not None},
        "key_values": _merge(kv.pairs),
        "tables": tables,
        "form_fields": form_fields,
        "pages": pages,
        "processing": {
            "engine": "LiteParse",
            "liteparse_version": getattr(liteparse, "__version__", None),
            "ocr_enabled": ocr_enabled,
            "ocr_backend": active_backend or "off",
            "model_version": model.get("version") if model else None,
            "dpi": dpi,
            "ocr_language": clean_lang or "default",
            "seconds": round(elapsed, 2),
            "page_errors": [str(e) for e in (result.page_errors or [])],
        },
    }


def build_combined_markdown(ocria_result: dict[str, Any]) -> str:
    chunks: list[str] = []
    for page in ocria_result.get("pages", []):
        body = (page.get("markdown") or page.get("text") or "").strip()
        if body:
            chunks.append(f"<!-- Page {page.get('page', '?')} -->\n{body}")
    return "\n\n".join(chunks).strip()


def summarize_ocria(ocria_result: dict[str, Any]) -> dict[str, Any]:
    pages = ocria_result.get("pages", [])
    confs = [
        p["ocr_stats"]["avg_confidence"]
        for p in pages
        if p.get("ocr_stats") and p["ocr_stats"].get("avg_confidence") is not None
    ]
    proc = ocria_result.get("processing", {})
    doc = ocria_result.get("document", {})
    return {
        "page_count": doc.get("page_count", len(pages)),
        "key_values_count": len(ocria_result.get("key_values") or {}),
        "tables_count": len(ocria_result.get("tables") or []),
        "avg_confidence": round(sum(confs) / len(confs), 3) if confs else None,
        "ocr_backend": proc.get("ocr_backend"),
    }
