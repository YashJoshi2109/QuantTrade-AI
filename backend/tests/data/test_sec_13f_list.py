"""SEC official 13(f) list provider: index, TXT and PDF parsers, cache, PIT dates."""
from __future__ import annotations

import pandas as pd
import pytest

import identifier_fakes as fk
from data.providers.base import SecurityListProvider
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers.cusip import (classify_security, cusip_check_digit, cusip_quality, is_cins,
                                               normalize_cusip, validate_cusip)
from data.providers.identifiers.sec_download import SECDownloader, SECFetchError, resolve_sec_user_agent


def _provider(tmp_path, routes=None, **kw):
    fake = fk.FakeSEC(routes or fk.sec_routes())
    dl = SECDownloader("test-agent", str(tmp_path / "raw"), fetch=fake)
    return L.SEC13FListProvider(downloader=dl, **kw), fake


# -- CUSIP ---------------------------------------------------------------------

def test_cusip_check_digit_known_values():
    # Published examples of the algorithm (Apple, Alphabet class A, a CINS).
    assert cusip_check_digit("03783310") == 0
    assert cusip_check_digit("02079K30") == 5
    assert cusip_check_digit("G0080J10") == 4
    assert validate_cusip("037833100") == "ok"
    assert validate_cusip("037833109") == "bad_check_digit"
    assert validate_cusip("03783310") == "bad_length"
    assert validate_cusip("03783-3100") == "ok"            # separators are stripped
    assert validate_cusip("0378331o0") == "bad_charset" or validate_cusip("0378331O0") != "ok"
    assert normalize_cusip("b38564 10 8") == "B38564108"
    assert is_cins("G0080J104") and not is_cins("037833100")


@pytest.mark.parametrize("desc,cusip,name,expected", [
    ("COM", fk.ALPHA, "ALPHA WIDGETS INC", "equity"),
    ("CALL", "001000900", "ALPHA WIDGETS INC", "option_call"),
    ("PUT", "001000950", "ALPHA WIDGETS INC", "option_put"),
    ("NOTE 4.250% 6/1", fk.DELTA_NOTE, "DELTA INC", "debt"),
    ("SPONSORED ADR", fk.GAMMA_ADR, "GAMMA PLC", "adr"),
    ("*W EXP 04/30/202", fk.ALPHA, "X ACQUISITION CO", "warrant"),
    ("UNIT 04/30/2026", fk.ALPHA, "X ACQUISITION CO", "unit"),
    ("PFD SER A", fk.ALPHA, "X BANK", "preferred"),
    ("S&P 500 BUFFER", fk.ALPHA, "SOME ETF TR", "fund"),
    ("MYSTERY", fk.ALPHA, "PLAIN NAME", "other"),
])
def test_classify_security(desc, cusip, name, expected):
    assert classify_security(desc, cusip, name) == expected


def test_option_rows_are_never_mappable_identifiers():
    assert cusip_quality("001000900", "option_call")[1] is False
    assert cusip_quality(fk.ALPHA, "equity") == ("ok", True)
    assert cusip_quality(fk.BAD, "equity") == ("bad_check_digit", False)


# -- index page ----------------------------------------------------------------

def test_parse_index_reads_urls_instead_of_building_them():
    refs = L.parse_index(fk.index_html(fk.INDEX_LINKS).decode())
    assert list(refs) == ["2003q4", "2004q1", "2019q4", "2020q1"]           # oldest first
    assert refs["2020q1"].txt_url.endswith("13flist2020q1-txt.txt")         # irregular name kept
    assert refs["2020q1"].pdf_url.endswith("13flist2020q1.pdf")
    assert refs["2019q4"].txt_url is None
    assert refs["2004q1"].pdf_url.endswith("/13f-list.pdf")                 # quarter from the link text


def test_a_pdf_linked_from_two_quarters_is_not_assigned_to_the_wrong_one():
    # The real page links 13flist2025q4.pdf from the 2025q1 row as well.
    refs = L.parse_index(fk.index_html([
        ("/files/investment/13flist2025q4.pdf", "PDF"), ("/files/investment/13flist2025q4.txt", "TXT"),
        ("/files/investment/13flist2025q4.pdf", "PDF"), ("/files/investment/13flist2025q1.txt", "TXT")]).decode())
    assert refs["2025q1"].pdf_url is None and refs["2025q1"].txt_url.endswith("2025q1.txt")
    assert refs["2025q4"].pdf_url.endswith("2025q4.pdf")


# -- TXT -----------------------------------------------------------------------

def test_parse_txt_fixed_width_columns():
    rows, meta = L.parse_txt(fk.txt_list(fk.Q2_ROWS) + b"\nnot a row\n")
    assert meta == {"n_rows": 5, "n_rejected_lines": 1}
    by = {r["cusip"]: r for r in rows}
    assert by[fk.ALPHA] == {"cusip": fk.ALPHA, "has_listed_option": True, "issuer_name": "ALPHA WIDGETS INC",
                            "description": "COM", "status": "", "misc_code": "E"}
    assert by[fk.BETA]["status"] == "DELETED"
    assert by[fk.NEWCO]["status"] == "ADDED" and by[fk.NEWCO]["description"] == "CL A"


def test_parse_txt_long_name_does_not_spill_into_description():
    line = fk.txt_line(fk.ALPHA, "A" * 40, "NOTE  4.250% 6/1")
    rows, _ = L.parse_txt(line)
    assert rows[0]["issuer_name"] == "A" * 30
    assert rows[0]["description"] == "NOTE 4.250% 6/1"       # inner spacing collapsed, as in the PDF parse


# -- PDF -----------------------------------------------------------------------

def test_rows_from_words_assigns_columns_by_x_position():
    def w(x, text, top=100.0):
        return {"x0": float(x), "text": text, "top": top}

    header = [w(73, "CUSIP", 80), w(106, "NO", 80), w(167, "ISSUER", 80), w(207, "NAME", 80),
              w(350, "ISSUER", 80), w(390, "DESCRIPTION", 80), w(467, "STATUS", 80)]
    line1 = [w(73, "G0232J"), w(116, "12"), w(135, "7"), w(167, "ALUSSA"), w(209, "ENERGY"), w(323, "CO"),
             w(350, "UNIT"), w(380, "10/31/2026"), w(468, "ADDED")]
    line2 = [w(73, "B38564", 117), w(116, "10", 117), w(135, "8", 117), w(150, "*", 117), w(167, "EURO", 117.8),
             w(350, "SHS", 117)]
    noise = [w(73, "Run", 60), w(96, "Date:", 60), w(134, "1/3/2020", 60)]
    rows, cols = L.rows_from_words(noise + header + line1 + line2)
    assert cols == (167.0, 350.0, 467.0)
    assert rows == [
        {"cusip": "G0232J127", "has_listed_option": False, "issuer_name": "ALUSSA ENERGY CO",
         "description": "UNIT 10/31/2026", "status": "ADDED", "misc_code": ""},
        {"cusip": "B38564108", "has_listed_option": True, "issuer_name": "EURO", "description": "SHS",
         "status": "", "misc_code": ""},
    ]
    # a page without its own header keeps the previous page's columns
    more, _ = L.rows_from_words(line2, cols)
    assert [r["cusip"] for r in more] == ["B38564108"]


def test_parse_pdf_rows_and_run_information():
    pytest.importorskip("pdfplumber")
    rows, meta = L.parse_pdf(fk.pdf_list(fk.Q1_ROWS, 2019, 4, "1/3/2020", per_page=3))
    assert meta["run_date"] == pd.Timestamp("2020-01-03")
    assert (meta["year"], meta["qtr"]) == (2019, 4)
    assert meta["n_pages"] == 4 and meta["n_rows"] == len(fk.Q1_ROWS)
    by = {r["cusip"]: r for r in rows}
    assert by[fk.ALPHA]["has_listed_option"] is True and by[fk.ALPHA]["description"] == "COM"
    assert by[fk.DELTA_NOTE]["description"] == "NOTE 4.250% 6/1"
    assert by[fk.GAMMA_ADR]["issuer_name"] == "GAMMA PLC"
    assert by[fk.GAMMA_ADR]["description"] == "SPONSORED ADR"


def test_parse_pdf_status_column():
    pytest.importorskip("pdfplumber")
    rows, _ = L.parse_pdf(fk.pdf_list(fk.Q2_ROWS, 2020, 1, "4/2/2020"))
    assert {r["cusip"]: r["status"] for r in rows} == {
        fk.ALPHA: "", fk.BETA: "DELETED", fk.GAMMA_ADR: "", fk.CINS: "", fk.NEWCO: "ADDED"}


def test_scanned_pdf_is_refused_not_guessed():
    pytest.importorskip("pdfplumber")
    scan = fk.pdf_list(fk.Q1_ROWS, 2003, 4, "1/14/2004", producer="Adobe Acrobat 7.08 Paper Capture Plug-in")
    with pytest.raises(L.UnsupportedListFormat):
        L.parse_pdf(scan)


# -- publication date ----------------------------------------------------------

def test_available_at_is_publication_estimate_never_quarter_end():
    q_end = L.quarter_end(2019, 4)
    assert q_end == pd.Timestamp("2019-12-31")
    at, basis = L.list_available_at(q_end, pd.Timestamp("2020-01-03"), 7, 30)
    assert (at, basis) == (pd.Timestamp("2020-01-10"), L.BASIS_RUN_DATE)
    # a list generated before the quarter ended (2004q1 was run on 3/31) is usable before quarter end + lag
    at, basis = L.list_available_at(L.quarter_end(2004, 1), pd.Timestamp("2004-03-21"), 7, 30)
    assert (at, basis) == (pd.Timestamp("2004-03-28"), L.BASIS_RUN_DATE)
    # no run date, or one that cannot belong to this quarter: the conservative fallback
    assert L.list_available_at(q_end, None, 7, 30) == (pd.Timestamp("2020-01-30"), L.BASIS_FALLBACK)
    assert L.list_available_at(q_end, pd.NaT, 7, 30)[1] == L.BASIS_FALLBACK
    assert L.list_available_at(q_end, pd.Timestamp("2026-09-22"), 7, 30) == (
        pd.Timestamp("2020-01-30"), L.BASIS_FALLBACK)
    assert L.content_as_of(2019, 4) == pd.Timestamp("2019-12-15")


# -- provider ------------------------------------------------------------------

def test_provider_implements_the_abc_and_lists_periods(tmp_path):
    p, _ = _provider(tmp_path)
    assert isinstance(p, SecurityListProvider)
    assert p.list_periods() == ["2003q4", "2004q1", "2019q4", "2020q1"]
    assert p.supported_periods() == ["2004q1", "2019q4", "2020q1"]         # scans left out


def test_fetch_pdf_quarter(tmp_path):
    pytest.importorskip("pdfplumber")
    p, _ = _provider(tmp_path)
    df = p.fetch_list("2019q4")
    assert list(df.columns) == L.LIST_COLUMNS
    assert len(df) == len(fk.Q1_ROWS)
    assert set(df["source_format"]) == {"pdf"} and set(df["quarter"]) == {"2019q4"}
    assert set(df["available_at"]) == {pd.Timestamp("2020-01-10")}
    assert set(df["available_at_basis"]) == {L.BASIS_RUN_DATE}
    assert (df["available_at"] > df["quarter_end"]).all() and (df["available_at"] > df["content_as_of"]).all()
    by = df.set_index("cusip")
    assert by.loc[fk.ALPHA, "security_class"] == "equity" and bool(by.loc[fk.ALPHA, "is_mappable"])
    assert by.loc[fk.BAD, "cusip_check"] == "bad_check_digit" and not by.loc[fk.BAD, "is_mappable"]
    assert by.loc[fk.DELTA_NOTE, "security_class"] == "debt"
    options = df[df["security_class"].isin(["option_call", "option_put"])]
    assert len(options) == 2 and not options["is_mappable"].any()


def test_fetch_txt_quarter_takes_run_date_from_its_pdf(tmp_path):
    pytest.importorskip("pdfplumber")
    p, _ = _provider(tmp_path)
    df = p.fetch_list("2020q1")
    assert set(df["source_format"]) == {"txt"} and len(df) == len(fk.Q2_ROWS)
    assert set(df["run_date"]) == {pd.Timestamp("2020-04-02")}
    assert set(df["available_at"]) == {pd.Timestamp("2020-04-09")}
    assert df.set_index("cusip").loc[fk.BETA, "status"] == "DELETED"


def test_txt_quarter_without_usable_pdf_falls_back_to_quarter_end_plus_lag(tmp_path):
    pytest.importorskip("pdfplumber")
    routes = fk.sec_routes()
    # the linked PDF is another quarter's (as for 2025q1 on the real page): its run date must not be used
    routes[fk.BASE + "/files/investment/13flist2020q1.pdf"] = fk.pdf_list(fk.Q1_ROWS, 2019, 4, "1/3/2020")
    p, _ = _provider(tmp_path, routes)
    df = p.fetch_list("2020q1")
    assert df["run_date"].isna().all()
    assert set(df["available_at"]) == {pd.Timestamp("2020-04-30")}        # 2020-03-31 + 30 days
    assert set(df["available_at_basis"]) == {L.BASIS_FALLBACK}

    p2, _ = _provider(tmp_path / "b", run_date_from_pdf=False)
    assert set(p2.fetch_list("2020q1")["available_at_basis"]) == {L.BASIS_FALLBACK}


def test_pdf_for_another_quarter_is_an_error_not_a_silent_mislabel(tmp_path):
    pytest.importorskip("pdfplumber")
    routes = fk.sec_routes()
    routes[fk.BASE + "/divisions/investment/13f/13flist2019q4.pdf"] = fk.pdf_list(fk.Q1_ROWS, 2018, 4, "1/4/2019")
    p, _ = _provider(tmp_path, routes)
    with pytest.raises(L.ListMismatch):
        p.fetch_list("2019q4")


def test_unknown_and_scanned_quarters_raise(tmp_path):
    p, _ = _provider(tmp_path)
    with pytest.raises(KeyError):
        p.fetch_list("1997q4")                       # SEC lists no file for it
    with pytest.raises(L.UnsupportedListFormat):
        p.fetch_list("2003q4")
    with pytest.raises(ValueError):
        p.fetch_list("2019-Q4")


def test_raw_downloads_are_cached_and_not_refetched(tmp_path):
    pytest.importorskip("pdfplumber")
    p, fake = _provider(tmp_path)
    first = p.fetch_list("2020q1")
    n = len(fake.calls)
    assert n == 3                                     # index, txt, pdf (run date)
    raw = tmp_path / "raw"
    assert (raw / "13flist2020q1.txt").exists() and (raw / "13flist2020q1.pdf").exists()
    assert (raw / "13flist2020q1.txt.meta.json").exists()

    # a new provider over the same cache directory sends nothing
    p2, fake2 = _provider(tmp_path)
    again = p2.fetch_list("2020q1")
    assert fake2.calls == []
    pd.testing.assert_frame_equal(first, again)


def test_index_page_cache_expires_but_data_files_do_not(tmp_path):
    import os
    import time

    p, _ = _provider(tmp_path, index_ttl_hours=1.0)
    p.list_periods()
    old = time.time() - 2 * 3600
    for f in (tmp_path / "raw").iterdir():
        os.utime(f, (old, old))
    p2, fake2 = _provider(tmp_path, index_ttl_hours=1.0)
    p2.list_periods()
    assert fake2.calls == [L.INDEX_URL]


# -- downloader ----------------------------------------------------------------

def test_user_agent_comes_from_env_then_config(monkeypatch):
    monkeypatch.delenv("EDGAR_USER_AGENT", raising=False)
    assert resolve_sec_user_agent("Configured agent") == "Configured agent"
    monkeypatch.setenv("EDGAR_USER_AGENT", "Env agent")
    assert resolve_sec_user_agent("Configured agent") == "Env agent"


def test_live_path_refuses_to_run_in_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    with pytest.raises(SECFetchError, match="disabled in tests"):
        SECDownloader("agent", str(tmp_path)).get("https://www.sec.gov/x.txt")


def test_live_download_retries_5xx_with_backoff_and_stops_on_block(tmp_path, monkeypatch):
    import requests

    from app.services import sec_http

    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("EDGAR_USER_AGENT", raising=False)
    calls, sleeps = [], []

    def http_error(status):
        resp = requests.Response()
        resp.status_code = status
        return requests.HTTPError(response=resp)

    script = [http_error(503), requests.ConnectionError("reset"), b"payload"]

    def fake_get_bytes(url, headers, timeout=30, max_bytes=None):
        calls.append(headers["User-Agent"])
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(sec_http, "get_bytes", fake_get_bytes)
    dl = SECDownloader("declared-agent", str(tmp_path), max_retries=4, sleep=sleeps.append)
    assert dl.get("https://www.sec.gov/a.txt") == b"payload"
    assert calls == ["declared-agent"] * 3
    assert len(sleeps) == 2 and 1.0 <= sleeps[0] <= 1.25 and 2.0 <= sleeps[1] <= 2.5   # backoff with jitter

    # 404: no retry
    script[:] = [http_error(404)]
    with pytest.raises(SECFetchError, match="HTTP 404"):
        dl.get("https://www.sec.gov/missing.txt")
    assert script == []

    # 403/429 (SecBlocked): no retry, the message carries the wait
    script[:] = [sec_http.SecBlocked("SEC answered HTTP 429", 900.0), b"never"]
    with pytest.raises(SECFetchError, match="retry after 900 s"):
        dl.get("https://www.sec.gov/b.txt")
    assert script == [b"never"]

    # bounded: gives up after max_retries attempts
    script[:] = [http_error(500)] * 4
    with pytest.raises(SECFetchError, match="after 4 attempts"):
        dl.get("https://www.sec.gov/c.txt")
