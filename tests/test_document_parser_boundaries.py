import pytest

from menhir.services.document_parsers import NativeTextParser, StaticHtmlParser, DelimitedTextParser, parse_document


def test_template_structure_cannot_create_citable_table_cells():
    raw = b"<template><table><tr><td>omitted</td></tr></table></template><p>retained</p>"
    payload = StaticHtmlParser().parse(raw,media_type="text/html")
    assert payload.status == "partial"
    assert [u.text for u in payload.units] == ["retained"]
    assert payload.coverage.omissions
    assert all(u.locator.kind == "html_block" for u in payload.units)


@pytest.mark.parametrize("raw",[b'<script src="external.js"></script>', b'  <script>hidden()</script>  '])
def test_script_only_html_cannot_be_an_empty_success(raw):
    payload = StaticHtmlParser().parse(raw,media_type="text/html")
    assert payload.status == "failed"
    assert payload.units == ()


@pytest.mark.parametrize("tag",[b'<img src="receipt.png">',b'<input value="216354.00">',b'<iframe src="ledger.html"></iframe>'])
def test_non_text_html_content_has_explicit_coverage_omission(tag):
    payload = StaticHtmlParser().parse(b"<p>minutes</p>"+tag,media_type="text/html")
    assert payload.status == "partial"
    assert payload.coverage.omissions


def test_csv_row_order_and_zero_cell_row_are_preserved():
    raw = b"id,value\r\n" + b"".join(str(i).encode()+b",x\r\n" for i in range(1,13))
    payload = DelimitedTextParser().parse(raw,media_type="text/csv")
    records = [dict(u.locator.coordinates)["record"] for u in payload.units]
    assert records == [r for r in range(1,14) for _ in range(2)]
    blank = DelimitedTextParser().parse(b'\r\n""\r\n',media_type="text/csv",settings=(("header","absent"),))
    assert len(blank.units) == 2
    assert blank.units[0].locator.kind == "text_range"
    assert blank.units[1].locator.kind == "table_cell"
    assert all(u.text == "" for u in blank.units)


def test_text_bom_and_all_newline_spellings_are_frozen():
    text = "\ufeffa\r\nb\rc\n\U0001f680"
    result = NativeTextParser().parse(text.encode(),media_type="text/plain")
    assert result.units[0].text == text
    assert dict(result.units[0].locator.coordinates) == {"line_start":1,"line_end":4}


@pytest.mark.parametrize("parser,media,raw",[
    (NativeTextParser,"text/plain",b"%PDF-fake"),
    (StaticHtmlParser,"text/html",b"PK\x03\x04fake"),
    (DelimitedTextParser,"text/csv",b'header\n"unterminated'),
])
def test_invalid_input_never_returns_a_successful_prefix(parser,media,raw):
    payload = parser().parse(raw,media_type=media)
    assert payload.status == "failed"
    assert payload.units == ()


def test_router_has_no_implicit_converter():
    for media in ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "image/png"):
        payload = parse_document(b"synthetic",media_type=media)
        assert payload.status == "conversion_required"
        assert not payload.units
    assert parse_document(b"synthetic",media_type="application/x-unknown").status == "unsupported_format"
