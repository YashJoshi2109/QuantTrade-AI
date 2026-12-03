"""Builders for the identifier-layer tests: invented securities in the real file formats.

No row here is copied from an SEC list (the lists carry a CUSIP redistribution
notice); CUSIPs are made up and given a correct check digit.  The layouts were
taken from the real files: the 80-column TXT, the PDF page geometry (column x
positions of the 2019q4 list), the index page's link shapes.
"""
from __future__ import annotations

import io
import zipfile
from typing import Dict, Iterable, List, Optional, Tuple

from data.providers.identifiers.cusip import cusip_check_digit


def cusip(base8: str) -> str:
    return base8 + str(cusip_check_digit(base8))


# name, description, status, option flag -- keyed by CUSIP
ALPHA = cusip("00100A10")          # ALPHA WIDGETS INC, common
BETA = cusip("00200B10")           # BETA HOLDINGS CORP, common; deleted in the second list
GAMMA_ADR = cusip("00300C10")      # GAMMA PLC, sponsored ADR
DELTA_NOTE = cusip("00400DAA")     # DELTA INC note (letters in the issue number)
CINS = cusip("G0500E10")           # EPSILON LTD, foreign (CINS)
NEWCO = cusip("00600F10")          # appears (ADDED) in the second list
BAD = "00700G109"                  # wrong check digit on purpose
assert cusip_check_digit(BAD[:8]) != int(BAD[8])


def txt_line(c: str, name: str, desc: str, status: str = "", option: bool = False, misc: str = "E") -> str:
    """One row in the documented 80-column layout."""
    flag = {"ADDED": "*A*", "DELETED": "*D*", "": "   "}[status]
    line = f"{c:<9}{'*' if option else ' '}{name:<30.30}{desc:<27.27}{flag}{'':9}{misc}"
    assert len(line) == 80
    return line


def txt_list(rows: Iterable[Tuple]) -> bytes:
    return ("\n".join(txt_line(*r) for r in rows) + "\n").encode("latin-1")


Q1_ROWS = [
    (ALPHA, "ALPHA WIDGETS INC", "COM", "", True),
    (ALPHA[:6] + "90" + ALPHA[8], "ALPHA WIDGETS INC", "CALL"),
    (ALPHA[:6] + "95" + ALPHA[8], "ALPHA WIDGETS INC", "PUT"),
    (BETA, "BETA HOLDINGS CORP", "COM"),
    (GAMMA_ADR, "GAMMA PLC", "SPONSORED ADR"),
    (DELTA_NOTE, "DELTA INC", "NOTE  4.250% 6/1"),
    (CINS, "EPSILON LTD", "SHS"),
    (BAD, "BROKEN CHECK CO", "COM"),
]
Q2_ROWS = [
    (ALPHA, "ALPHA WIDGETS INC", "COM", "", True),
    (BETA, "BETA HOLDINGS CORP", "COM", "DELETED"),
    (GAMMA_ADR, "GAMMA PLC", "SPONSORED ADR"),
    (CINS, "EPSILON LTD", "SHS"),
    (NEWCO, "NEWCO ACQUISITION CORP", "CL A", "ADDED"),
]


def index_html(links: Iterable[Tuple[str, str]]) -> bytes:
    body = "".join(f'<li><a href="{href}" class="x">{text}</a></li>' for href, text in links)
    return f"<html><body><main><h1>Official List of Section 13(f) Securities</h1><ul>{body}</ul></main></body></html>".encode()


# ---------------------------------------------------------------------------
# minimal text PDF (Courier), words placed at explicit x positions
# ---------------------------------------------------------------------------

NAME_X, DESC_X, STATUS_X = 167, 350, 467       # column x positions of the real 2019q4 list


def _pdf(pages: List[List[Tuple[float, float, str]]], producer: str = "Acrobat Distiller 19.0 (Windows)") -> bytes:
    objs: List[bytes] = []
    n = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")
    for i, items in enumerate(pages):
        stream = "\n".join(f"BT /F1 9 Tf {x} {y} Td ({t}) Tj ET" for x, y, t in items).encode("latin-1")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
                    f"/Resources << /Font << /F1 3 0 R >> >> >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(f"<< /Producer ({producer}) >>".encode())
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n")
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R /Info {len(objs)} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def pdf_list(rows: Iterable[Tuple], year: int, qtr: int, run_date: str, per_page: int = 4,
             producer: str = "Acrobat Distiller 19.0 (Windows)") -> bytes:
    """A list PDF laid out like the 2004-2019 ones: a cover page, then data pages with
    the run header, the column header and one row per line."""
    rows = list(rows)
    pages: List[List[Tuple[float, float, str]]] = [[(120, 700, "List of Section 13F Securities"),
                                                    (120, 680, "USER INFORMATION SHEET")]]
    for start in range(0, len(rows), per_page):
        items: List[Tuple[float, float, str]] = [
            (73, 710, "Run Date:"), (134, 710, run_date), (238, 710, "** List of Section 13F Securities **"),
            (474, 710, f"Page {start // per_page + 1}"),
            (73, 692, "Run Time:"), (136, 692, "12:27"), (265, 692, f"Year: {year}"), (335, 692, f"Qtr: {qtr}"),
            (73, 668, "CUSIP NO"), (NAME_X, 668, "ISSUER NAME"), (DESC_X, 668, "ISSUER DESCRIPTION"),
            (STATUS_X, 668, "STATUS"),
        ]
        y = 650
        for row in rows[start:start + per_page]:
            c, name, desc = row[0], row[1], row[2]
            status = row[3] if len(row) > 3 else ""
            option = row[4] if len(row) > 4 else False
            items += [(73, y, c[:6]), (116, y, c[6:8]), (135, y, c[8])]
            if option:
                items.append((150, y, "*"))
            items += [(NAME_X, y, name), (DESC_X, y, " ".join(desc.split()))]
            if status:
                items.append((STATUS_X + 1, y, status))
            y -= 17
        pages.append(items)
    return _pdf(pages, producer)


class FakeSEC:
    """``fetch`` callable for SECDownloader: URL -> bytes, counting calls."""

    def __init__(self, routes: Dict[str, bytes]):
        self.routes = routes
        self.calls: List[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if url not in self.routes:
            raise LookupError(f"no fixture for {url}")
        return self.routes[url]


BASE = "https://www.sec.gov"
INDEX_LINKS = [
    ("/files/investment/13flist2020q1.pdf", "PDF"),
    ("/files/investment/13flist2020q1-txt.txt", "TXT"),            # irregular name, as on the real page
    ("/divisions/investment/13f/13flist2019q4.pdf", "4th quarter 2019"),
    ("/divisions/investment/13f-list.pdf", "1st quarter 2004"),    # no quarter in the file name
    ("/divisions/investment/13f/13flist2003q4.pdf", "4th quarter 2003"),
    ("/files/investment/13flist2020q1.pdf", "PDF"),                # the same file linked twice
    ("/about/contact.htm", "Contact"),
]


def sec_routes(extra: Optional[Dict[str, bytes]] = None) -> Dict[str, bytes]:
    from data.providers.identifiers.sec_13f_list import INDEX_URL

    routes = {
        INDEX_URL: index_html(INDEX_LINKS),
        BASE + "/divisions/investment/13f/13flist2019q4.pdf": pdf_list(Q1_ROWS, 2019, 4, "1/3/2020"),
        BASE + "/files/investment/13flist2020q1-txt.txt": txt_list(Q2_ROWS),
        BASE + "/files/investment/13flist2020q1.pdf": pdf_list(Q2_ROWS, 2020, 1, "4/2/2020"),
        BASE + "/divisions/investment/13f/13flist2003q4.pdf": pdf_list(
            Q1_ROWS, 2003, 4, "1/14/2004", producer="Adobe Acrobat 7.08 Paper Capture Plug-in"),
        BASE + "/divisions/investment/13f-list.pdf": pdf_list(Q1_ROWS[:2], 2004, 1, "3/31/2004"),
    }
    routes.update(extra or {})
    return routes


def ftd_zip(files: Dict[str, Tuple[Tuple[int, int, int], List[str]]]) -> bytes:
    """A fails-to-deliver zip: {member name: ((y, m, d) file date, data lines)}."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, (date, lines) in files.items():
            text = "\n".join(["SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE", *lines,
                              f"Trailer record count {len(lines)}", "Trailer total quantity of shares 1"]) + "\n"
            z.writestr(zipfile.ZipInfo(name, date_time=(*date, 0, 0, 0)), text.encode("latin-1"))
    return buf.getvalue()
