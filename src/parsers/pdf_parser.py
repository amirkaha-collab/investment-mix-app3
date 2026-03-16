"""
PDF Parser – orchestrates all extraction strategies.

Decision flow:
  1. Detect PDF type (text-based vs image-based) via word-count heuristic
  2. TEXT-BASED path:
       a. pdfplumber  (best for structured text tables)
       b. pymupdf line-reconstruction  (structured text fallback)
  3. IMAGE-BASED path:
       a. OCRPDFParser (Tesseract + row/column reconstruction)
  4. If ALL strategies fail → return error with user-friendly message

Key changes from v1:
  - camelot is optional and its absence is logged at DEBUG, never shown to user
  - internal warnings (pdfplumber/camelot) are NOT forwarded to the UI
  - user sees a single clear message about what happened
  - image-based detection triggers OCR automatically
"""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path
from typing import Union

import pandas as pd

from .base import BaseParser, ParseResult
from .pdf_detector import detect_pdf_type

logger = logging.getLogger(__name__)

# Keywords in column headers that identify a holdings table
_HOLDINGS_KEYWORDS = [
    "שווי", "market value", "שם נייר", "security", "isin",
    "אחזקות", "holdings", "balance", "יתרה", "סכום",
    'שווי שוק', 'שווי נוכחי', "value", "שם",
]

# Minimum rows to consider a table a real holdings table
_MIN_TABLE_ROWS = 2


class PDFParser(BaseParser):
    """
    Main PDF parser.  Automatically routes to text-based or OCR strategy.
    """

    def parse(self, source: Union[Path, bytes, io.BytesIO]) -> ParseResult:
        buf = self._to_bytesio(source)

        # ── Step 1: detect PDF type ───────────────────────────────────────────
        type_info = detect_pdf_type(buf)
        buf.seek(0)

        logger.info(f"PDF type detection: {type_info}")

        if type_info.is_image_based:
            logger.info("PDF appears image-based → routing to OCR parser")
            result = self._run_ocr(buf)
            result.parse_method = f"ocr (detected image-based: {type_info.word_count} words found)"
            return result

        # ── Step 2: text-based strategies ─────────────────────────────────────
        buf.seek(0)
        result = self._try_pdfplumber(buf)
        if result.success:
            return result

        buf.seek(0)
        result = self._try_pymupdf_structured(buf)
        if result.success:
            return result

        # ── Step 3: last resort OCR even on "text" PDF ────────────────────────
        # (some PDFs report text but it's garbled / empty tables)
        buf.seek(0)
        logger.info("Text-based strategies failed → attempting OCR as last resort")
        result = self._run_ocr(buf)
        if result.success:
            result.warnings = [
                "המסמך לא הכיל טבלאות טקסט קריאות. "
                "הופעל OCR לשחזור טבלת האחזקות. "
                "אנא בדוק ותקן את הנתונים בשלב אישור האחזקות."
            ]
            return result

        # ── Step 4: total failure ─────────────────────────────────────────────
        return ParseResult(
            primary_df=pd.DataFrame(),
            errors=[
                "לא ניתן לחלץ טבלת אחזקות מהקובץ. "
                "ייתכן שמדובר ב-PDF סרוק שלא הצליח ב-OCR, "
                "או פורמט לא נתמך. "
                "אנא נסה להעלות קובץ CSV או XLSX במקום."
            ],
            parse_method="all_failed",
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Text-based strategies
    # ──────────────────────────────────────────────────────────────────────────

    def _try_pdfplumber(self, buf: io.BytesIO) -> ParseResult:
        try:
            import pdfplumber
        except ImportError:
            logger.debug("pdfplumber not installed")
            return ParseResult(pd.DataFrame(), parse_method="pdfplumber_unavailable")

        try:
            buf.seek(0)
            all_tables: list[pd.DataFrame] = []

            with pdfplumber.open(buf) as pdf:
                for page in pdf.pages:
                    for settings in [
                        {"vertical_strategy": "lines_strict", "horizontal_strategy": "lines_strict"},
                        {"vertical_strategy": "text",         "horizontal_strategy": "text"},
                        {},  # default
                    ]:
                        try:
                            tables = page.extract_tables(table_settings=settings)
                            for raw in (tables or []):
                                if not raw or len(raw) < _MIN_TABLE_ROWS:
                                    continue
                                df = pd.DataFrame(raw[1:], columns=raw[0])
                                df = self._clean_header(df)
                                if self._looks_like_holdings(df):
                                    all_tables.append(df)
                        except Exception:
                            continue

            if not all_tables:
                logger.debug("pdfplumber: no holdings-like tables detected")
                return ParseResult(pd.DataFrame(), parse_method="pdfplumber_no_tables")

            best = max(all_tables, key=len)
            return ParseResult(
                primary_df=best,
                raw_tables=all_tables,
                parse_method="pdfplumber",
            )
        except Exception as exc:
            logger.debug(f"pdfplumber exception: {exc}")
            return ParseResult(pd.DataFrame(), parse_method=f"pdfplumber_error")

    def _try_pymupdf_structured(self, buf: io.BytesIO) -> ParseResult:
        """
        pymupdf text extraction with line-based row reconstruction.
        Groups text blocks by Y position into candidate rows,
        then applies the holdings keyword filter.
        """
        try:
            import fitz
        except ImportError:
            logger.debug("pymupdf not installed")
            return ParseResult(pd.DataFrame(), parse_method="pymupdf_unavailable")

        try:
            buf.seek(0)
            doc = fitz.open(stream=buf.read(), filetype="pdf")
            all_dfs: list[pd.DataFrame] = []

            for page in doc:
                df = self._extract_page_as_table(page)
                if df is not None and not df.empty:
                    all_dfs.append(df)

            if not all_dfs:
                return ParseResult(pd.DataFrame(), parse_method="pymupdf_no_tables")

            best = max(all_dfs, key=len)
            return ParseResult(
                primary_df=best,
                raw_tables=all_dfs,
                parse_method="pymupdf_structured",
                warnings=[
                    "חולץ מבנה טבלאי מתוך טקסט PDF. "
                    "אנא בדוק ותקן את הנתונים בשלב אישור האחזקות."
                ],
            )
        except Exception as exc:
            logger.debug(f"pymupdf structured extraction failed: {exc}")
            return ParseResult(pd.DataFrame(), parse_method="pymupdf_error")

    def _extract_page_as_table(self, page) -> pd.DataFrame | None:
        """
        Extract one pymupdf page as a structured DataFrame.
        Uses word-level bounding boxes grouped by Y coordinate.
        """
        Y_TOL = 5  # pixels
        words_raw = page.get_text("words")  # (x0,y0,x1,y1,word,block,line,word_idx)
        if not words_raw:
            return None

        # Group by row (Y)
        rows_dict: dict[int, list[tuple]] = {}
        for w in words_raw:
            y_key = int(w[1] / Y_TOL) * Y_TOL
            rows_dict.setdefault(y_key, []).append(w)

        rows = [sorted(v, key=lambda w: w[0]) for _, v in sorted(rows_dict.items())]
        row_texts = [" ".join(w[4] for w in row) for row in rows]

        # Find header row
        header_idx = None
        for i, txt in enumerate(row_texts[:20]):
            hits = sum(1 for kw in _HOLDINGS_KEYWORDS if kw.lower() in txt.lower())
            if hits >= 2:
                header_idx = i
                break

        if header_idx is None:
            return None

        # Build raw DataFrame: one column per detected column group
        header_words = rows[header_idx]
        header_cols  = [w[4] for w in header_words]
        header_xs    = [(w[0] + w[2]) / 2 for w in header_words]

        data_rows: list[dict] = []
        for row in rows[header_idx + 1:]:
            if not row:
                continue
            row_txt = " ".join(w[4] for w in row)
            if not re.search(r"[\d,\.]{3,}", row_txt):
                continue  # skip non-data rows

            assigned = {c: [] for c in header_cols}
            for word in row:
                wx = (word[0] + word[2]) / 2
                nearest = min(range(len(header_xs)), key=lambda i: abs(header_xs[i] - wx))
                assigned[header_cols[nearest]].append(word[4])

            data_rows.append({col: " ".join(vals) for col, vals in assigned.items()})

        if not data_rows:
            return None

        df = pd.DataFrame(data_rows)
        return df if not df.empty else None

    # ──────────────────────────────────────────────────────────────────────────
    # OCR strategy
    # ──────────────────────────────────────────────────────────────────────────

    def _run_ocr(self, buf: io.BytesIO) -> ParseResult:
        from .ocr_parser import OCRPDFParser
        buf.seek(0)
        return OCRPDFParser().parse(buf)

    # ──────────────────────────────────────────────────────────────────────────
    # Helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _looks_like_holdings(self, df: pd.DataFrame) -> bool:
        if df.empty or df.shape[1] < 2 or len(df) < _MIN_TABLE_ROWS:
            return False
        col_text = " ".join(str(c) for c in df.columns).lower()
        return any(kw.lower() in col_text for kw in _HOLDINGS_KEYWORDS)
