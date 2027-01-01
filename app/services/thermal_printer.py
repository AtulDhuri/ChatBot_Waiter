"""Direct ESC/POS printing to a thermal receipt printer.

Two connections are supported: a network printer (raw TCP, usually port 9100)
and a printer installed in Windows on the server (USB or Bluetooth), which is
sent raw bytes through the spooler.

A receipt is a plain dict, so this module knows nothing about orders or
invoices::

    {"seller": {...}, "title": str, "notes": [str], "meta": [str],
     "items": [{"name", "hsn", "quantity", "unit_price", "rate", "amount", "group"}],
     "totals": [(label, amount)], "total": amount, "payments": [(label, amount)],
     "qr": str | None, "qr_caption": str, "footer": str}
"""
from __future__ import annotations

import ipaddress
import socket
import sys
import textwrap
from typing import Any, Dict, List, Literal, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

# Characters per line in the printer's standard font.
COLUMNS = {58: 32, 80: 48}
TIMEOUT_SECONDS = 5

_ESC, _GS = b"\x1b", b"\x1d"


class PrinterError(Exception):
    """The printer could not be reached or refused the job."""


class PrinterSettings(BaseModel):
    connection: Literal["network", "windows"] = "network"
    host: str = Field(default="", max_length=45)
    port: int = Field(default=9100, ge=9100, le=9109)
    printer_name: str = Field(default="", max_length=220)
    paper_width: Literal[58, 80] = 80
    copies: int = Field(default=1, ge=1, le=5)
    auto_cut: bool = True
    print_qr: bool = True

    @field_validator("host")
    @classmethod
    def _local_address(cls, value: str) -> str:
        # The server opens this connection, so only local-network addresses are
        # accepted. Otherwise the setting could be used to reach other hosts.
        value = value.strip()
        if not value:
            return value
        try:
            address = ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError("Enter the printer's IP address, for example 192.168.1.50.") from exc
        if not (address.is_private or address.is_loopback) or address.is_link_local \
                or address.is_unspecified:
            raise ValueError("The printer address must be on your local network.")
        return value

    @model_validator(mode="after")
    def _target_given(self) -> "PrinterSettings":
        if self.connection == "network" and not self.host:
            raise ValueError("Enter the printer's IP address.")
        if self.connection == "windows" and not self.printer_name.strip():
            raise ValueError("Choose a printer.")
        return self


# ---- Layout ----------------------------------------------------------------

def _clean(value: Any) -> str:
    """Printable ASCII only, so stored text can never inject printer commands."""
    text = str("" if value is None else value)
    text = (text.replace("\u20b9", "Rs.").replace("\u00b7", "-").replace("\u00d7", "x")
            .replace("\u2013", "-").replace("\u2014", "-").replace("\u2019", "'"))
    text = " ".join(text.split())
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in text)


def _money(value: Any) -> str:
    return f"Rs.{float(value or 0):,.2f}"


def _wrap(text: str, width: int) -> List[str]:
    return textwrap.wrap(_clean(text), width) or [""]


def _pair(left: str, right: str, width: int) -> List[str]:
    """``left`` on the left edge and ``right`` flush with the right edge."""
    left, right = _clean(left), _clean(right)
    if len(left) + len(right) + 1 <= width:
        return [left + " " * (width - len(left) - len(right)) + right]
    return textwrap.wrap(left, width) + [right.rjust(width)]


def _qr(data: str) -> bytes:
    """Native ESC/POS QR code (model 2, error correction M)."""
    payload = data.encode("ascii", "ignore")
    size = len(payload) + 3
    return (_GS + b"(k\x04\x00\x31\x41\x32\x00"
            + _GS + b"(k\x03\x00\x31\x43\x06"
            + _GS + b"(k\x03\x00\x31\x45\x31"
            + _GS + b"(k" + bytes((size % 256, size // 256)) + b"\x31\x50\x30" + payload
            + _GS + b"(k\x03\x00\x31\x51\x30")


def build(receipt: Dict[str, Any], settings: PrinterSettings) -> bytes:
    """One receipt as ESC/POS bytes, ending with a feed and optional cut."""
    return render(receipt, settings)[0]


def render(receipt: Dict[str, Any], settings: PrinterSettings) -> Tuple[bytes, List[Dict[str, Any]]]:
    """The printer bytes and the same receipt as text rows for the on-screen preview."""
    rows: List[Dict[str, Any]] = []
    width = COLUMNS[settings.paper_width]
    out = bytearray(_ESC + b"@")

    def line(text: str = "", *, bold: bool = False, centred: bool = False) -> None:
        out.extend(text.encode("ascii") + b"\n")
        rows.append({"text": text.center(width).rstrip() if centred else text, "bold": bold})

    def centre(text: Any, *, bold: bool = False) -> None:
        out.extend(_ESC + b"a\x01" + (_ESC + b"E\x01" if bold else b""))
        for part in _wrap(text, width):
            line(part, bold=bold, centred=True)
        out.extend(_ESC + b"E\x00" + _ESC + b"a\x00")

    def pair(left: str, right: str, *, bold: bool = False) -> None:
        if bold:
            out.extend(_ESC + b"E\x01")
        for part in _pair(left, right, width):
            line(part, bold=bold)
        if bold:
            out.extend(_ESC + b"E\x00")

    def rule() -> None:
        line("-" * width)

    seller = receipt.get("seller") or {}
    centre(seller.get("name") or "", bold=True)
    legal = seller.get("legal_name")
    if legal and legal != seller.get("name"):
        centre(legal)
    for key in ("subtitle", "address"):
        if seller.get(key):
            centre(seller[key])
    for key, label in (("phone", "Ph: "), ("fssai", "FSSAI: "), ("gstin", "GSTIN: ")):
        if seller.get(key):
            centre(f"{label}{seller[key]}")
    centre(receipt.get("title") or "BILL", bold=True)
    for note in receipt.get("notes") or []:
        centre(note)
    rule()
    for entry in receipt.get("meta") or []:
        for part in _wrap(entry, width):
            line(part)
    rule()

    group = None
    for item in receipt.get("items") or []:
        if item.get("group") and item["group"] != group:
            group = item["group"]
            pair(group, "", bold=True)
        hsn = f" (HSN {item['hsn']})" if item.get("hsn") else ""
        for part in _wrap(f"{item['name']}{hsn}", width):
            line(part)
        rate = f" @{float(item['rate']):g}%" if item.get("rate") else ""
        pair(f"{item['quantity']} x {_money(item['unit_price'])}{rate}", _money(item["amount"]))
    rule()

    for label, amount in receipt.get("totals") or []:
        pair(label, _money(amount))
    pair("TOTAL", _money(receipt.get("total")), bold=True)
    for label, amount in receipt.get("payments") or []:
        pair(label, _money(amount))

    if settings.print_qr and receipt.get("qr"):
        rule()
        out.extend(_ESC + b"a\x01" + _qr(receipt["qr"]) + _ESC + b"a\x00")
        rows.append({"text": "[ UPI QR code ]".center(width).rstrip(), "bold": False})
        centre(receipt.get("qr_caption") or "Scan to pay")
    rule()
    centre(receipt.get("footer") or "Thank You")
    out.extend(b"\n\n\n")
    if settings.auto_cut:
        out.extend(_GS + b"V\x42\x00")
    return bytes(out), rows


# ---- Delivery --------------------------------------------------------------

def _send_network(data: bytes, host: str, port: int) -> None:
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT_SECONDS) as conn:
            conn.sendall(data)
    except OSError as exc:
        raise PrinterError(
            f"Cannot reach the printer at {host}:{port}. Check that it is on and connected.") from exc


def _winspool():
    if sys.platform != "win32":
        raise PrinterError("Windows printers are only available when the server runs on Windows.")
    import ctypes
    from ctypes import wintypes

    spool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    spool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    spool.StartDocPrinterW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
    spool.StartPagePrinter.argtypes = [wintypes.HANDLE]
    spool.WritePrinter.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD)]
    spool.EndPagePrinter.argtypes = [wintypes.HANDLE]
    spool.EndDocPrinter.argtypes = [wintypes.HANDLE]
    spool.ClosePrinter.argtypes = [wintypes.HANDLE]
    spool.EnumPrintersW.argtypes = [
        wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    return ctypes, wintypes, spool


def windows_printers() -> List[str]:
    """Printers installed for the account running the server; empty elsewhere."""
    if sys.platform != "win32":
        return []
    ctypes, wintypes, spool = _winspool()

    class Info4(ctypes.Structure):
        _fields_ = [("pPrinterName", wintypes.LPWSTR), ("pServerName", wintypes.LPWSTR),
                    ("Attributes", wintypes.DWORD)]

    flags = 0x2 | 0x4  # local printers and connections
    needed, count = wintypes.DWORD(), wintypes.DWORD()
    spool.EnumPrintersW(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(count))
    if not needed.value:
        return []
    buffer = ctypes.create_string_buffer(needed.value)
    if not spool.EnumPrintersW(flags, None, 4, buffer, needed.value,
                               ctypes.byref(needed), ctypes.byref(count)):
        raise PrinterError("Could not list the Windows printers.")
    infos = ctypes.cast(buffer, ctypes.POINTER(Info4))
    return sorted(infos[i].pPrinterName for i in range(count.value))


def _send_windows(data: bytes, name: str) -> None:
    ctypes, wintypes, spool = _winspool()
    # Only printers Windows reports, never an arbitrary path or share.
    if name not in windows_printers():
        raise PrinterError(f"Printer '{name}' is not installed on the server.")

    class DocInfo1(ctypes.Structure):
        _fields_ = [("pDocName", wintypes.LPWSTR), ("pOutputFile", wintypes.LPWSTR),
                    ("pDatatype", wintypes.LPWSTR)]

    handle = wintypes.HANDLE()
    if not spool.OpenPrinterW(name, ctypes.byref(handle), None):
        raise PrinterError(f"Could not open printer '{name}'.")
    try:
        doc = DocInfo1("DineOS receipt", None, "RAW")
        if not spool.StartDocPrinterW(handle, 1, ctypes.byref(doc)):
            raise PrinterError(f"Printer '{name}' did not accept the job.")
        try:
            spool.StartPagePrinter(handle)
            written = wintypes.DWORD()
            ok = spool.WritePrinter(handle, data, len(data), ctypes.byref(written))
            spool.EndPagePrinter(handle)
            if not ok or written.value != len(data):
                raise PrinterError(f"Printing to '{name}' failed.")
        finally:
            spool.EndDocPrinter(handle)
    finally:
        spool.ClosePrinter(handle)


def send(data: bytes, settings: PrinterSettings) -> None:
    """Blocking; call from a worker thread."""
    if settings.connection == "windows":
        _send_windows(data, settings.printer_name)
    else:
        _send_network(data, settings.host, settings.port)
