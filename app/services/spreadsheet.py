"""XLSX and CSV output that cannot be turned into spreadsheet formulas."""
from __future__ import annotations

import csv
import io
import re
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_NUMBER_FORMATS = {"money": "#,##0.00", "date": "DD-MM-YYYY", "rate": "0.###", "int": "0"}


def csv_safe(value: Any) -> Any:
    """Neutralise text a spreadsheet would evaluate. Numbers pass through."""
    if isinstance(value, str) and value.lstrip(" ").startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def to_xlsx(report: Dict[str, Any], restaurant: str, period: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    bold = Font(bold=True)
    for sheet in report["sheets"]:
        ws = book.create_sheet(sheet["name"][:31])
        for i, (header, _) in enumerate(sheet["columns"], start=1):
            ws.column_dimensions[get_column_letter(i)].width = max(14, len(header) + 2)

        def cell(value: Any, kind: str = "text", strong: bool = False):
            if isinstance(value, str):
                value = _ILLEGAL_XML.sub("", value)
            c = WriteOnlyCell(ws, value=value)
            if isinstance(value, str):
                c.data_type = "s"  # never a formula, even if it starts with "="
            elif value is not None and kind in _NUMBER_FORMATS:
                c.number_format = _NUMBER_FORMATS[kind]
            if strong:
                c.font = bold
            return c

        ws.append([cell(report["title"], strong=True)])
        ws.append([cell(restaurant)])
        ws.append([cell(f"Period: {period}")])
        ws.append([cell(sheet["note"])])
        kinds = [k for _, k in sheet["columns"]]
        ws.append([cell(h, strong=True) for h, _ in sheet["columns"]])
        for row in sheet["rows"]:
            ws.append([cell(v, k) for v, k in zip(row, kinds)])
        if sheet["totals"]:
            ws.append([cell(v, k, True) for v, k in zip(sheet["totals"], kinds)])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _text(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.strftime("%d-%m-%Y")
    if isinstance(value, Decimal):
        return str(value)
    return csv_safe(value)


def to_csv(report: Dict[str, Any], restaurant: str, period: str) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([_text(report["title"])])
    w.writerow([_text(restaurant)])
    w.writerow([f"Period: {period}"])
    for sheet in report["sheets"]:
        w.writerow([])
        if len(report["sheets"]) > 1:
            w.writerow([sheet["name"]])
        w.writerow([h for h, _ in sheet["columns"]])
        rows: List[list] = sheet["rows"] + ([sheet["totals"]] if sheet["totals"] else [])
        w.writerows([_text(v) for v in row] for row in rows)
    return buf.getvalue()
