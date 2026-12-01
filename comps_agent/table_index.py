"""Structured Excel/CSV/DOCX/PPTX extraction for knowledge-base table queries."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import html as html_lib
import io
import json
import re
import zipfile
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import documents


@dataclass(frozen=True)
class NormalizedValue:
    raw: str
    display: str
    text_norm: str
    number: float | None
    date: str | None
    data_type: str


@dataclass(frozen=True)
class TableColumn:
    ordinal: int
    name: str
    normalized_name: str
    data_type: str
    number_format: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableRecord:
    row_number: int
    raw: dict[str, object]
    display: dict[str, str]
    values: dict[str, NormalizedValue]
    record_hash: str


@dataclass(frozen=True)
class StructuredTable:
    table_key: str
    title: str
    sheet_name: str
    header_row: int
    columns: tuple[TableColumn, ...]
    records: tuple[TableRecord, ...]
    fingerprint: str
    report_type: str = ""
    period: str = ""


@dataclass(frozen=True)
class _Style:
    date_like: bool
    format_code: str


_BUILTIN_FORMATS = {
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    37: "#,##0;(#,##0)",
    38: "#,##0;[Red](#,##0)",
    39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
}
_DATE_FORMAT_IDS = set(range(14, 23)) | set(range(27, 37)) | {45, 46, 47}
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_DATE_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$")

_CN_PERIOD_RE = re.compile(
    r"(?<!\d)(20\d{2})\s*年\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日)?")
_ISO_PERIOD_RE = re.compile(
    r"(?<!\d)(20\d{2})[-/](\d{1,2})(?:[-/](\d{1,2}))?")
_COMPACT_PERIOD_RE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(?!\d)")


def _styles(zf: zipfile.ZipFile) -> list[_Style]:
    try:
        xml = zf.read("xl/styles.xml").decode("utf-8", "ignore")
    except KeyError:
        return []
    custom: dict[int, str] = {}
    for attrs in re.findall(r"<numFmt\b[^>]*/?>", xml):
        id_match = re.search(r'numFmtId="(\d+)"', attrs)
        code_match = re.search(r'formatCode="([^"]*)"', attrs)
        if id_match and code_match:
            custom[int(id_match.group(1))] = html_lib.unescape(code_match.group(1))
    cell_xfs = re.search(r"<cellXfs\b.*?</cellXfs>", xml, re.S)
    if not cell_xfs:
        return []
    out: list[_Style] = []
    for attrs in re.findall(r"<xf\b[^>]*", cell_xfs.group(0)):
        id_match = re.search(r'numFmtId="(\d+)"', attrs)
        fmt_id = int(id_match.group(1)) if id_match else 0
        code = custom.get(fmt_id, _BUILTIN_FORMATS.get(fmt_id, ""))
        probe = re.sub(r'"[^"]*"', "", code)
        probe = re.sub(r"\\.", "", probe)
        probe = re.sub(r"\[[^\]]*\]", "", probe)
        date_like = fmt_id in _DATE_FORMAT_IDS or bool(
            re.search(r"[yYmMdDhHsS]", probe))
        out.append(_Style(date_like=date_like, format_code=code))
    return out


def _excel_date(value: str, fmt: str) -> str:
    try:
        serial = float(value)
    except (TypeError, ValueError):
        return value
    moment = dt.datetime(1899, 12, 30) + dt.timedelta(days=serial)
    code = re.sub(r'"[^"]*"', "", fmt or "")
    code = re.sub(r"\\.", "", code)
    if re.search(r"[hHsS]", code):
        return moment.strftime("%Y-%m-%d %H:%M:%S")
    return moment.strftime("%Y-%m-%d")


def _excel_number(value: str, fmt: str) -> str:
    section = (fmt or "").split(";", 1)[0]
    section = re.sub(r'"[^"]*"', "", section)
    section = re.sub(r"\[[^\]]*\]", "", section)
    section = re.sub(r"[_*].", "", section)
    section = re.sub(r"[_*]+$", "", section).replace("\\", "").strip()
    if not section:
        return value
    decimal_match = re.search(r"\.([0#]+)", section)
    if not decimal_match and "@" in section:
        return value
    decimals = len(decimal_match.group(1)) if decimal_match else 0
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        return value
    if "%" in section:
        number *= 100
    if number == 0:
        number = abs(number)
    try:
        formatted = (f"{number:,.{decimals}f}" if "," in section
                     else f"{number:.{decimals}f}")
    except (ValueError, InvalidOperation):
        return value
    return formatted + ("%" if "%" in section else "")


def _column(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", ref.upper())
    if not letters:
        return 0
    value = 0
    for char in letters.group(1):
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _cell_value(cell: str, shared: list[str], styles: list[_Style]) -> NormalizedValue:
    attrs = re.match(r"<c\b([^>]*)", cell)
    attrs_text = attrs.group(1) if attrs else ""
    inline = documents._xml_runs(cell, "t")  # noqa: SLF001
    if inline:
        raw = " ".join(inline).strip()
        return _from_text(raw, raw)
    values = documents._xml_runs(cell, "v")  # noqa: SLF001
    if not values:
        return NormalizedValue("", "", "", None, None, "empty")
    raw = values[0].strip()
    if re.search(r't="s"', attrs_text) and raw.isdigit() and int(raw) < len(shared):
        shown = shared[int(raw)]
        return _from_text(raw, shown)
    if re.search(r't="b"', attrs_text):
        shown = "是" if raw == "1" else "否"
        return NormalizedValue(raw, shown, shown.casefold(), None, None, "boolean")
    style_match = re.search(r'\bs="(\d+)"', attrs_text)
    style = styles[int(style_match.group(1))] if (
        style_match and int(style_match.group(1)) < len(styles)) else _Style(False, "")
    if style.date_like:
        shown = _excel_date(raw, style.format_code)
        return NormalizedValue(raw, shown, shown.casefold(), None, shown, "date")
    shown = _excel_number(raw, style.format_code) if style.format_code else raw
    kind = "percent" if "%" in style.format_code else "number"
    number = _to_float(raw)
    return NormalizedValue(raw, shown, shown.casefold(), number, None, kind)


def _to_float(value: str) -> float | None:
    text = value.replace(",", "").replace("%", "").strip()
    if not _NUMBER_RE.fullmatch(text):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _from_text(raw: str, shown: str) -> NormalizedValue:
    text = shown.strip()
    if not text:
        return NormalizedValue(raw, "", "", None, None, "empty")
    if _DATE_RE.fullmatch(text):
        parts = re.split(r"[-/]", text)
        try:
            date = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
        except (ValueError, IndexError):
            date = text
        return NormalizedValue(raw, text, text.casefold(), None, date, "date")
    number = _to_float(text)
    if number is not None:
        kind = "percent" if text.endswith("%") else "number"
        return NormalizedValue(raw, text, text.casefold(), number, None, kind)
    return NormalizedValue(raw, text, re.sub(r"\s+", " ", text).casefold(),
                           None, None, "text")


def _header_index(rows: list[tuple[int, dict[int, str]]]) -> int:
    best_index = 0
    best_score = (-1, -1, -1)
    for index, (row_number, cells) in enumerate(rows[:20]):
        values = [value for value in cells.values() if value]
        text_values = sum(
            1 for value in values if re.search(r"[A-Za-z\u4e00-\u9fff]", value))
        score = (text_values, len(values), -row_number)
        if score > best_score:
            best_index, best_score = index, score
    return best_index


def _normalize_header(value: str) -> str:
    return re.sub(r"\s+", "", value or "").casefold()


def _unique_headers(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: dict[str, int] = {}
    for ordinal, value in enumerate(values, start=1):
        name = re.sub(r"\s+", "", value or "") or f"列{ordinal}"
        if name == "目项":
            name = "项目"
        count = seen.get(name, 0) + 1
        seen[name] = count
        out.append(name if count == 1 else f"{name}_{count}")
    return out


def _column_type(values: list[NormalizedValue]) -> str:
    kinds = {value.data_type for value in values
             if value.data_type not in {"empty", "text"}}
    if len(kinds) == 1:
        return kinds.pop()
    return "text"


def _record_hash(raw: dict[str, object]) -> str:
    body = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _period_from_text(text: str) -> str:
    """Return the most specific report period found in a title/header block."""

    candidates: list[str] = []
    value = text or ""
    for match in _CN_PERIOD_RE.finditer(value):
        year, month, day = match.groups()
        candidates.append(f"{year}-{int(month):02d}"
                          + (f"-{int(day):02d}" if day else ""))
    for match in _ISO_PERIOD_RE.finditer(value):
        year, month, day = match.groups()
        candidates.append(f"{year}-{int(month):02d}"
                          + (f"-{int(day):02d}" if day else ""))
    for match in _COMPACT_PERIOD_RE.finditer(value):
        candidates.append(f"{match.group(1)}-{match.group(2)}")
    if not candidates:
        return ""
    return max(candidates, key=lambda item: (item.count("-"), len(item), item))


def _prefer_period(period: str, document_period: str) -> str:
    if not period:
        return document_period
    if document_period and document_period.startswith(period + "-"):
        return document_period
    return period


def _report_type_from_text(text: str) -> str:
    value = re.sub(r"\s+", "", text or "")
    if "资产负债表" in value or ("流动资产" in value and "流动负债" in value):
        return "资产负债表"
    if "现金流量表" in value or "经营活动产生的现金流量" in value:
        return "现金流量表"
    if "利润表" in value or "营业收入" in value or "营业成本" in value:
        return "利润表"
    return ""


def _header_width(headers: list[str]) -> int:
    """Keep the columns covered by a real header; drop stray cells to the right."""

    last = max((index for index, value in enumerate(headers, start=1)
                if (value or "").strip()), default=0)
    return last


def _matrix_table(path: Path, name: str, header_row: int,
                  headers: list[str], rows: list[tuple[int, list[NormalizedValue]]],
                  *, report_type: str = "", period: str = "") -> StructuredTable:
    header_names = _unique_headers(headers)
    columns = []
    for ordinal, name_value in enumerate(header_names, start=1):
        samples = [row[ordinal - 1] for _row_number, row in rows
                   if ordinal - 1 < len(row)]
        columns.append(TableColumn(
            ordinal=ordinal,
            name=name_value,
            normalized_name=_normalize_header(name_value),
            data_type=_column_type(samples),
        ))
    records: list[TableRecord] = []
    for row_number, values in rows:
        raw: dict[str, object] = {}
        display: dict[str, str] = {}
        normalized: dict[str, NormalizedValue] = {}
        for index, column in enumerate(columns):
            value = values[index] if index < len(values) else NormalizedValue(
                "", "", "", None, None, "empty")
            raw[column.name] = value.raw
            display[column.name] = value.display
            normalized[column.name] = value
        records.append(TableRecord(
            row_number=row_number,
            raw=raw,
            display=display,
            values=normalized,
            record_hash=_record_hash(raw),
        ))
    fingerprint = hashlib.sha256(json.dumps({
        "name": name,
        "headers": header_names,
        "records": [record.record_hash for record in records],
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    table_key = hashlib.sha1(
        f"{path.stem}\0{name}".encode("utf-8")).hexdigest()
    return StructuredTable(
        table_key=table_key,
        title=path.stem,
        sheet_name=name,
        header_row=header_row,
        columns=tuple(columns),
        records=tuple(records),
        fingerprint=fingerprint,
        report_type=report_type,
        period=period,
    )


def _xlsx_sheet_names(zf: zipfile.ZipFile) -> dict[str, str]:
    try:
        workbook = zf.read("xl/workbook.xml").decode("utf-8", "ignore")
        rels = zf.read("xl/_rels/workbook.xml.rels").decode("utf-8", "ignore")
    except KeyError:
        return {}
    targets: dict[str, str] = {}
    for rel in re.findall(r"<Relationship\b[^>]*/?>", rels):
        rel_id = re.search(r'\bId="([^"]+)"', rel)
        target = re.search(r'\bTarget="([^"]+)"', rel)
        if not rel_id or not target:
            continue
        value = html_lib.unescape(target.group(1)).lstrip("/")
        if not value.startswith("xl/"):
            value = "xl/" + value
        targets[rel_id.group(1)] = re.sub(r"/+", "/", value)
    out: dict[str, str] = {}
    for sheet in re.findall(r"<sheet\b[^>]*/?>", workbook):
        name = re.search(r'\bname="([^"]+)"', sheet)
        rel_id = re.search(r'\br:id="([^"]+)"', sheet)
        if not name or not rel_id:
            continue
        target = targets.get(rel_id.group(1))
        if target:
            out[target] = html_lib.unescape(name.group(1))
    return out


def _xlsx_tables(path: Path, data: bytes) -> list[StructuredTable]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return []
    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        shared = documents._xml_runs(  # noqa: SLF001
            zf.read("xl/sharedStrings.xml").decode("utf-8", "ignore"), "si")
    styles = _styles(zf)
    out: list[StructuredTable] = []
    sheet_names = _xlsx_sheet_names(zf)
    sheet_files = [name for name in sheet_names if name in zf.namelist()]
    sheet_files.extend(
        name for name in sorted(zf.namelist())
        if re.match(r"xl/worksheets/sheet\d+\.xml$", name) and name not in sheet_files
    )
    for name in sheet_files:
        xml = zf.read(name).decode("utf-8", "ignore")
        parsed: list[tuple[int, dict[int, NormalizedValue]]] = []
        for row_xml in re.findall(r"<row\b.*?</row>", xml, re.S):
            row_attrs = re.match(r"<row\b([^>]*)>", row_xml)
            row_match = re.search(r'\br="(\d+)"', row_attrs.group(1) if row_attrs else "")
            row_number = int(row_match.group(1)) if row_match else len(parsed) + 1
            cells: dict[int, NormalizedValue] = {}
            for cell in re.findall(r"<c\b[^>]*/>|<c\b[^>]*>.*?</c>", row_xml, re.S):
                ref_match = re.match(r'<c\b[^>]*\br="([A-Z]+\d+)"', cell)
                if not ref_match:
                    continue
                col = _column(ref_match.group(1))
                value = _cell_value(cell, shared, styles)
                if col and value.data_type != "empty":
                    cells[col] = value
            if cells:
                parsed.append((row_number, cells))
        if not parsed:
            continue
        header_index = _header_index([
            (row_number, {col: value.display for col, value in cells.items()})
            for row_number, cells in parsed
        ])
        header_number, header_cells = parsed[header_index]
        pre_header_text = " ".join(
            value.display
            for _number, cells in parsed[:header_index]
            for _col, value in sorted(cells.items())
        )
        period = (_period_from_text(pre_header_text)
                  or _period_from_text(path.stem))
        parsed = parsed[header_index + 1:]
        width = max(
            [max(header_cells, default=0)]
            + [max(cells, default=0) for _number, cells in parsed],
        )
        headers = [header_cells.get(col, NormalizedValue(
            "", "", "", None, None, "empty")).display
                   for col in range(1, width + 1)]
        header_width = _header_width(headers)
        if header_width:
            width = min(width, header_width)
            headers = headers[:width]
        sample_text = " ".join(
            [sheet_names.get(name, Path(name).stem), path.stem]
            + [cell for row in [headers] for cell in row]
            + [value.display for _number, cells in parsed[:3]
               for _col, value in sorted(cells.items())]
        )
        report_type = _report_type_from_text(sample_text)
        rows = []
        for row_number, cells in parsed:
            values = [cells.get(col, NormalizedValue(
                "", "", "", None, None, "empty"))
                      for col in range(1, width + 1)]
            rows.append((row_number, values))
        out.append(_matrix_table(
            path, sheet_names.get(name, Path(name).stem),
            header_number, headers, rows,
            report_type=report_type, period=period))
    document_period = _period_from_text(" ".join(
        table.period for table in out if table.period))
    if document_period:
        out = [
            replace(table, period=_prefer_period(table.period, document_period))
            for table in out
        ]
    return out


def _docx_tables(path: Path, data: bytes) -> list[StructuredTable]:
    """Extract Word tables without OCR, preserving rows, cells and report metadata."""

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    except (zipfile.BadZipFile, KeyError):
        return []

    document_period = _period_from_text(
        " ".join(documents._xml_runs(xml, "w:t")) + " " + path.stem)  # noqa: SLF001
    out: list[StructuredTable] = []
    tables = list(re.finditer(r"<w:tbl\b.*?</w:tbl>", xml, re.S))
    previous_end = 0
    for table_index, match in enumerate(tables, start=1):
        rows: list[list[str]] = []
        for row_xml in re.findall(r"<w:tr\b.*?</w:tr>", match.group(0), re.S):
            cells = [
                " ".join(documents._xml_runs(cell, "w:t")).strip()  # noqa: SLF001
                for cell in re.findall(r"<w:tc\b.*?</w:tc>", row_xml, re.S)
            ]
            if any(cells):
                rows.append(cells)
        if not rows:
            continue

        header_index = _header_index([
            (index, {col + 1: value for col, value in enumerate(row) if value})
            for index, row in enumerate(rows, start=1)
        ])
        header_row = rows[header_index]
        header_number = header_index + 1
        width = _header_width(header_row)
        if not width:
            width = max((len(row) for row in rows), default=0)
        if not width:
            continue
        headers = (header_row + [""] * width)[:width]

        data_rows: list[tuple[int, list[NormalizedValue]]] = []
        for row_number, row in enumerate(rows[header_index + 1:], start=header_number + 1):
            values = [_from_text(cell, cell) for cell in (row + [""] * width)[:width]]
            data_rows.append((row_number, values))

        before = re.sub(r"<[^>]+>", " ", xml[previous_end:match.start()])
        previous_end = match.end()
        table_text = " ".join(cell for row in rows[:3] for cell in row)
        period = (_period_from_text(before + " " + table_text)
                  or _period_from_text(path.stem))
        period = _prefer_period(period, document_period)
        report_type = _report_type_from_text(
            f"{path.stem} {before[-500:]} {table_text}")
        out.append(_matrix_table(
            path, f"表格{table_index}", header_number, headers, data_rows,
            report_type=report_type, period=period))
    return out


def _pptx_tables(path: Path, data: bytes) -> list[StructuredTable]:
    """Extract DrawingML tables from PowerPoint slides as row/column records."""

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return []
    slides = sorted(
        (name for name in zf.namelist()
         if re.match(r"ppt/slides/slide\d+\.xml$", name)),
        key=lambda name: int(re.search(r"(\d+)", name).group(1)),
    )
    out: list[StructuredTable] = []
    for slide_number, slide_name in enumerate(slides, start=1):
        try:
            xml = zf.read(slide_name).decode("utf-8", "ignore")
        except KeyError:
            continue
        slide_text = " ".join(documents._xml_runs(xml, "a:t"))  # noqa: SLF001
        period = _period_from_text(slide_text) or _period_from_text(path.stem)
        report_type = _report_type_from_text(f"{path.stem} {slide_text}")
        for table_number, table_xml in enumerate(
                re.findall(r"<a:tbl\b.*?</a:tbl>", xml, re.S), start=1):
            rows: list[list[str]] = []
            for row_xml in re.findall(r"<a:tr\b.*?</a:tr>", table_xml, re.S):
                cells = [
                    " ".join(documents._xml_runs(cell, "a:t")).strip()  # noqa: SLF001
                    for cell in re.findall(r"<a:tc\b.*?</a:tc>", row_xml, re.S)
                ]
                if any(cells):
                    rows.append(cells)
            if not rows:
                continue
            header_index = _header_index([
                (index, {col + 1: value for col, value in enumerate(row) if value})
                for index, row in enumerate(rows, start=1)
            ])
            header_row = rows[header_index]
            header_number = header_index + 1
            width = _header_width(header_row)
            if not width:
                width = max((len(row) for row in rows), default=0)
            if not width:
                continue
            headers = (header_row + [""] * width)[:width]
            data_rows = [
                (
                    row_number,
                    [_from_text(cell, cell) for cell in (row + [""] * width)[:width]],
                )
                for row_number, row in enumerate(
                    rows[header_index + 1:], start=header_number + 1)
            ]
            out.append(_matrix_table(
                path, f"幻灯片{slide_number}表格{table_number}", header_number,
                headers, data_rows, report_type=report_type, period=period,
            ))
    return out


def _csv_tables(path: Path, data: bytes) -> list[StructuredTable]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("gb18030", "ignore")
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    matrix = [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)
              if any(cell.strip() for cell in row)]
    if not matrix:
        return []
    headers = matrix[0]
    rows = [
        (line_number, [_from_text(cell, cell) for cell in row])
        for line_number, row in enumerate(matrix[1:], start=2)
    ]
    period = _period_from_text(path.stem + " " + " ".join(headers))
    report_type = _report_type_from_text(
        path.stem + " " + " ".join(headers) + " "
        + " ".join(cell for row in matrix[:3] for cell in row))
    return [_matrix_table(
        path, path.stem, 1, headers, rows,
        report_type=report_type, period=period)]


def extract_tables(path: Path, data: bytes | None = None) -> list[StructuredTable]:
    """Extract typed records from an Excel, CSV, Word or PowerPoint document."""

    raw = data if data is not None else path.read_bytes()
    ext = path.suffix.lower()
    if ext in {".xlsx", ".xlsm", ".xltx"}:
        return _xlsx_tables(path, raw)
    if ext in {".csv", ".tsv"}:
        return _csv_tables(path, raw)
    if ext in {".docx", ".docm", ".dotx"}:
        return _docx_tables(path, raw)
    if ext in {".pptx", ".pptm", ".potx"}:
        return _pptx_tables(path, raw)
    return []
