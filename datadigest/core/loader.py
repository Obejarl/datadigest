"""Turn raw uploaded bytes into a DataFrame.

Real-world CSV files are messy: Excel in a Turkish locale writes ``;``-separated
files in cp1254 with decimal commas and dots between thousands, and its "Unicode text"
export is UTF-16. We detect encoding and delimiter instead of assuming ``utf-8`` and ``,``,
and read every cell as text first so nothing is converted before we have seen the column.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

import pandas as pd

# cp1254 leaves a few bytes undefined, so it can fail; latin-1 never fails and is the last resort.
ENCODINGS = ("utf-8-sig", "cp1254", "latin-1")
UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
DELIMITERS = (",", ";", "\t", "|")
SAMPLE_LINES = 50

# '1.234,56', '1.250', '12,5', '42': numbers written with a decimal comma and dots between thousands.
_DECIMAL_COMMA = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+|\d+)(,\d+)?$")
# '1.500' or '12.345.678': dots that can only be thousands separators in such a file.
_THOUSANDS = re.compile(r"^[+-]?[1-9]\d{0,2}(\.\d{3})+$")
_GROUPED_OR_INTEGER = re.compile(r"^[+-]?([1-9]\d{0,2}(\.\d{3})+|0|[1-9]\d*)$")
# '2.5', '0.125', '3.14159': a dot that cannot be a thousands separator.
_DOT_DECIMAL = re.compile(r"^[+-]?(\d+\.(\d{1,2}|\d{4,})|0\.\d+)$")
# '007', '05321234567': codes and phone numbers, where the leading zero matters.
_LEADING_ZERO = re.compile(r"^[+-]?0\d+$")

# pandas' own spellings of a boolean column.
_BOOLEANS = {"True": True, "TRUE": True, "true": True, "False": False, "FALSE": False, "false": False}


class LoadError(ValueError):
    """The file could not be read as a table. The message is safe to show to users."""


@dataclass
class LoadedTable:
    df: pd.DataFrame
    encoding: str
    delimiter: str
    truncated: bool
    notes: list[tuple[str, str]] = field(default_factory=list)  # (column, what we assumed)


def is_utf16(raw: bytes) -> bool:
    if raw.startswith(UTF16_BOMS):
        return True
    head = raw[:4000]
    return len(head) >= 4 and head.count(0) > len(head) // 4  # UTF-16 without a byte order mark


def decode(raw: bytes) -> tuple[str, str]:
    if is_utf16(raw):
        codec = "utf-16"
        if not raw.startswith(UTF16_BOMS):
            codec = "utf-16-le" if raw[1::2].count(0) >= raw[::2].count(0) else "utf-16-be"
        try:
            return raw.decode(codec).replace("\x00", ""), "utf-16"
        except UnicodeDecodeError as exc:
            raise LoadError("Could not decode the UTF-16 file") from exc
    for encoding in ENCODINGS:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding == "utf-8-sig" and not raw.startswith(b"\xef\xbb\xbf"):
            encoding = "utf-8"
        # NUL characters cannot be stored in a PostgreSQL JSON column and mean nothing in a CSV.
        return text.replace("\x00", ""), encoding
    raise LoadError("Could not decode file")  # unreachable: latin-1 accepts any byte


def detect_delimiter(text: str) -> str:
    """Pick the delimiter that appears the same, non-zero number of times on most lines."""
    lines = [line for line in text.splitlines()[:SAMPLE_LINES] if line.strip()]
    if not lines:
        raise LoadError("File is empty")

    best, best_score = ",", (0.0, 0)
    for delimiter in DELIMITERS:
        counts = [line.count(delimiter) for line in lines]
        mode = max(set(counts), key=counts.count)
        if mode == 0:
            continue
        score = (counts.count(mode) / len(counts), mode)
        if score > best_score:
            best, best_score = delimiter, score
    return best


def unique_names(names: list[str]) -> list[str]:
    """Strip names and de-duplicate them the way pandas does ('x', 'x.1', 'x.2')."""
    taken: set[str] = set()
    result = []
    for raw in names:
        name = str(raw).lstrip("\ufeff").strip()
        candidate, n = name, 0
        while candidate in taken:
            n += 1
            candidate = f"{name}.{n}"
        taken.add(candidate)
        result.append(candidate)
    return result


def _check_field_counts(text: str, delimiter: str, max_rows: int) -> bool:
    """True when some lines end in extra, empty fields (a trailing delimiter).

    pandas would silently turn the first column into the index for such a file, shifting every
    column by one. Extra fields that do hold data cannot be placed anywhere, so they are an error.
    """
    csv.field_size_limit(2**31 - 1)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    width, rows, extra = 0, 0, False
    try:
        for record in reader:
            if not record:
                continue
            if not width:
                width = len(record)
                continue
            rows += 1
            if rows > max_rows:
                break
            if len(record) > width:
                if any(cell.strip() for cell in record[width:]):
                    raise LoadError(
                        f"Line {reader.line_num} has {len(record)} fields but the header has {width}"
                    )
                extra = True
    except csv.Error as exc:
        raise LoadError(f"Could not parse CSV: {exc}") from exc
    return extra


def number_style(values: pd.Series, delimiter: str, comma_file: bool, dot_file: bool) -> str | None:
    """How a column of strings writes its numbers: 'comma', 'thousands', 'plain' or None (not numbers).

    ``comma_file`` / ``dot_file``: some column of the file clearly uses a decimal comma / point.
    """
    if values.str.match(_LEADING_ZERO).any():
        return None
    if delimiter != ",":
        if values.str.contains(",").any():
            return "comma" if values.str.match(_DECIMAL_COMMA).all() else None
        dotted = values.str.match(_THOUSANDS)
        grouped = dotted.any() and values.str.match(_GROUPED_OR_INTEGER).all()
        if grouped and (comma_file or (delimiter == ";" and not dot_file)):
            return "thousands"
    return "plain"


def _convert(df: pd.DataFrame, delimiter: str) -> list[tuple[str, str]]:
    """Give every text column its numeric or boolean type, in place. Returns what had to be assumed."""
    stripped = {col: df[col].dropna().astype(str).str.strip() for col in df.columns}
    comma_file = delimiter != "," and any(
        v.str.contains(",").any() and v.str.match(_DECIMAL_COMMA).all() for v in stripped.values() if len(v)
    )
    dot_file = any(v.str.match(_DOT_DECIMAL).any() for v in stripped.values())
    notes = []
    for col, values in stripped.items():
        if values.empty:
            df[col] = df[col].astype(float)
            continue
        if len(values) == len(df) and values.isin(_BOOLEANS.keys()).all():
            df[col] = values.map(_BOOLEANS).astype(bool)
            continue
        style = number_style(values, delimiter, comma_file, dot_file)
        if style is None:
            continue
        normalized = values
        if style in ("comma", "thousands"):
            normalized = values.str.replace(".", "", regex=False).str.replace(",", ".", regex=False)
        numbers = pd.to_numeric(normalized, errors="coerce")
        if numbers.isna().any():
            continue
        df[col] = numbers.reindex(df.index)
        if style == "thousands" and not comma_file:
            example = values[values.str.match(_THOUSANDS)].iloc[0]
            read_as = example.replace(".", "")
            notes.append((col, f"'{col}': read '{example}' as {read_as} (dot as thousands separator)"))
    return notes


def load_csv(raw: bytes, max_rows: int = 200_000) -> LoadedTable:
    if not raw.strip():
        raise LoadError("File is empty")

    text, encoding = decode(raw)
    delimiter = detect_delimiter(text)
    extra_fields = _check_field_counts(text, delimiter, max_rows)
    options = {"sep": delimiter, "dtype": str, "index_col": False, "nrows": max_rows + 1}
    try:
        if extra_fields:
            header = pd.read_csv(io.StringIO(text), sep=delimiter, nrows=0, index_col=False)
            options["usecols"] = range(len(header.columns))
        df = pd.read_csv(io.StringIO(text), **options)
    except (pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise LoadError(f"Could not parse CSV: {exc}") from exc

    if df.empty or len(df.columns) == 0:
        raise LoadError("File has no data rows")

    truncated = len(df) > max_rows
    if truncated:
        df = df.iloc[:max_rows].copy()

    df.columns = unique_names(list(df.columns))
    notes = _convert(df, delimiter)
    return LoadedTable(df=df, encoding=encoding, delimiter=delimiter, truncated=truncated, notes=notes)
