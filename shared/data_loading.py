"""Shared data loading for allocation-key algorithms.

Converts an uploaded tabular file (CSV or XLSX) into the
``(C, VA, consumer_names)`` triple every algorithm takes (``AlgorithmRawData``).
The file has one column per participant and one or more columns of production,
one row per timestep, and optionally a first column of dates, which is never
read as data. README, "File format", describes it for the people who prepare one.

Which column is what comes from either of:

* the headers: the caller names the one production column (``injection_name``)
  and every other column is a participant, named by its header;
* a ``ColumnMapping``: it picks the participants' columns and the names the
  generated key gives them, and the production is the sum of the mapped
  injection columns. Other columns are ignored.

A file that cannot be used raises a ``DataFileError``, which carries the code the
run stores (``FileErrorCode``).

Kept under ``shared/`` so algorithms can stay pure: the worker loads
the file once and passes matrices to whichever algorithm is selected.
"""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from io import BytesIO
from typing import Any, ClassVar, NamedTuple

import numpy as np
import pandas as pd

from algorithms.base import AlgorithmRawData
from shared import csv_layout, decimal_text
from shared.column_mapping import ColumnMapping
from shared.const import FileErrorCode
from shared.decimal_text import DecimalMarks

# Every legacy Office file (.xls), and an encrypted .xlsx, starts with it.
_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class DataFileError(ValueError):
    """A file the worker cannot use.

    The message is technical and goes to ``error_message``; ``code`` and
    ``params`` are what the web app translates (``error_code``,
    ``error_params``).
    """

    code: ClassVar[FileErrorCode] = FileErrorCode.UNREADABLE

    def __init__(self, message: str, **params: Any) -> None:
        super().__init__(message)
        self.params: dict[str, Any] | None = params or None


class InvalidInjectionColumnError(DataFileError):
    """Raised when a production column is absent from the file."""

    code = FileErrorCode.INJECTION_COLUMN_NOT_FOUND


class UnsupportedFileFormatError(DataFileError):
    """Raised when the file is neither a CSV nor an .xlsx workbook."""

    code = FileErrorCode.UNSUPPORTED_FORMAT


class EmptyFileError(DataFileError):
    """Raised when the file has no header line, or no data row under it."""

    code = FileErrorCode.EMPTY


class ConsumerColumnsError(DataFileError):
    """Raised when the file has no column for one of the participants."""

    code = FileErrorCode.CONSUMER_COLUMNS_MISSING


class NonFiniteValueError(DataFileError):
    """Raised when a consumer or injection cell is empty or not a finite number.

    pandas reads an empty cell as NaN (and "inf" as infinity). A solver given one
    fails with an error about its own internals, or finds a meaningless key.
    """

    code = FileErrorCode.NON_NUMERIC_VALUE


# ---------------------------------------------------------------------------
# File -> DataFrame
# ---------------------------------------------------------------------------


class ParsedFile(NamedTuple):
    dataframe: pd.DataFrame
    # How the file writes decimals: what a text cell like "1.234" is read by.
    decimal_marks: DecimalMarks


def parse_file(content: bytes, file_name: str) -> ParsedFile:
    """Parse raw file bytes into a pandas DataFrame.

    Supports CSV and Excel (xlsx); the parser is chosen by extension.
    """
    extension = file_name.rsplit(".", 1)[-1].lower()
    if extension == "csv":
        return _parse_csv(content)
    if extension in ("xlsx", "xls"):
        return _parse_workbook(content)
    raise UnsupportedFileFormatError(f"Unsupported file extension: {extension!r}")


def _parse_csv(content: bytes) -> ParsedFile:
    layout = csv_layout.read_layout(content)
    if layout is None:
        raise EmptyFileError("the file holds no header line")
    marks = decimal_text.marks_in_csv(content, layout.rows_offset, layout.delimiter)
    # When nothing is proved, a comma that separates no fields is a decimal one.
    comma = "," in marks or (
        not marks and layout.delimiter != "," and content.find(b",", layout.rows_offset) >= 0
    )
    buffer = BytesIO(content)
    buffer.seek(layout.offset)
    dataframe = pd.read_csv(
        buffer,
        sep=layout.delimiter,
        encoding=layout.encoding,
        # pandas then parses these numbers itself, much faster than parse_number,
        # and leaves the ones with the other separator as text.
        decimal="," if comma else ".",
    )
    # When the rows hold more cells than the header, pandas takes the first ones
    # for row names and shifts the others: "0,5" in a file separated by commas
    # would be read as 5.
    if not isinstance(dataframe.index, pd.RangeIndex):
        raise DataFileError("the data rows have more cells than the header")
    return ParsedFile(dataframe, marks)


def _parse_workbook(content: bytes) -> ParsedFile:
    if content.startswith(_OLE_SIGNATURE):
        raise UnsupportedFileFormatError("a legacy .xls workbook, or an encrypted one")
    with pd.ExcelFile(BytesIO(content), engine="openpyxl") as workbook:
        skipped = _rows_above_header(workbook.book.worksheets[0])
        if skipped is None:
            raise EmptyFileError("the workbook's first sheet is empty")
        # As objects, then by what each column holds: pandas would turn the text
        # "1.234" into a number, whatever the other cells say of the point.
        dataframe = workbook.parse(skiprows=skipped, dtype=object).infer_objects()
    marks = {
        mark
        for _label, series in dataframe.items()
        if not pd.api.types.is_numeric_dtype(series)
        for cell in series
        if isinstance(cell, str) and (mark := decimal_text.mark_of(cell))
    }
    return ParsedFile(dataframe, frozenset(marks))


def _rows_above_header(sheet: Any) -> int | None:
    """How many blank and comment rows come first; ``None`` when there is nothing else."""
    for index, row in enumerate(sheet.iter_rows(values_only=True)):
        filled = sum(1 for cell in row if cell is not None and str(cell).strip())
        if filled and not csv_layout.is_comment(str(row[0]), filled - 1):
            return index
    return None


def without_timestamps(dataframe: pd.DataFrame) -> pd.DataFrame:
    """Drop the first column when it dates the rows, by its header or its content."""
    if dataframe.shape[1] == 0:
        return dataframe
    first = dataframe.iloc[:, 0]
    if csv_layout.is_timestamp_label(dataframe.columns[0]) or _holds_dates(first):
        return dataframe.iloc[:, 1:]
    return dataframe


def _holds_dates(series: pd.Series) -> bool:
    if pd.api.types.is_datetime64_any_dtype(series):
        return True
    if pd.api.types.is_numeric_dtype(series):
        return False
    return csv_layout.mostly_dates(
        isinstance(cell, datetime.date) or (isinstance(cell, str) and csv_layout.is_date_text(cell))
        for cell in series.dropna()
    )


# ---------------------------------------------------------------------------
# DataFrame -> matrices
# ---------------------------------------------------------------------------


def to_algorithm_raw_data(
    dataframe: pd.DataFrame, injection_name: str, marks: DecimalMarks = decimal_text.NO_MARK
) -> AlgorithmRawData:
    """Convert a parsed DataFrame into ``AlgorithmRawData``, by column name.

    Layout:
      - ``C`` — consumption matrix, shape ``(num_consumers, T)``. Each
        row is one consumer's time series.
      - ``VA`` — production matrix of the same shape, with the injection
        column broadcast across every consumer row at each timestep.
      - ``consumer_names`` — column names excluding the injection column.
    """
    consumer_columns = [c for c in map(str, dataframe.columns) if c != injection_name]
    return _to_raw_data(dataframe, consumer_columns, consumer_columns, [injection_name], marks)


def to_mapped_raw_data(
    dataframe: pd.DataFrame, mapping: ColumnMapping, marks: DecimalMarks = decimal_text.NO_MARK
) -> AlgorithmRawData:
    """Convert a parsed DataFrame into ``AlgorithmRawData``, by column mapping.

    The participants come out in the order of the file's columns, as without a
    mapping: JSONB, which the mapping was read back from, does not keep its own.
    """
    position = {str(column): index for index, column in enumerate(dataframe.columns)}
    consumers = sorted(
        mapping.consumers.items(), key=lambda consumer: position.get(consumer[1], len(position))
    )
    return _to_raw_data(
        dataframe,
        [name for name, _column in consumers],
        [column for _name, column in consumers],
        mapping.injection,
        marks,
    )


def _to_raw_data(
    dataframe: pd.DataFrame,
    consumer_names: Sequence[str],
    consumer_columns: Sequence[str],
    injection_columns: Sequence[str],
    marks: DecimalMarks,
) -> AlgorithmRawData:
    """Build the matrices; ``consumer_columns[i]`` holds ``consumer_names[i]``."""
    if not consumer_names:
        raise ConsumerColumnsError("the file has no consumer column", columns=[])

    # Coerce column labels to str so matching against the (string) names is
    # reliable even when pandas infers numeric headers.
    dataframe = dataframe.rename(columns=str)

    missing = [name for name in injection_columns if name not in dataframe.columns]
    if missing:
        raise InvalidInjectionColumnError(
            f"Injection column {', '.join(map(repr, missing))} not found in file", columns=missing
        )
    missing = [name for name in consumer_columns if name not in dataframe.columns]
    if missing:
        raise ConsumerColumnsError(
            f"file is missing consumer column(s): {missing}", columns=missing
        )
    if dataframe.empty:
        raise EmptyFileError("the file has no data row")

    consumption = _numeric_rows(dataframe, consumer_columns, marks)
    production_series = _numeric_rows(dataframe, injection_columns, marks).sum(axis=0)

    VA = np.tile(production_series, (len(consumer_names), 1))
    return AlgorithmRawData(
        C=consumption,
        VA=VA,
        consumer_names=[str(c) for c in consumer_names],
    )


def _numeric_rows(
    dataframe: pd.DataFrame, columns: Sequence[str], marks: DecimalMarks
) -> np.ndarray:
    """One matrix row per column. Refuses an empty, textual or non-finite cell."""
    rows = np.empty((len(columns), len(dataframe)), dtype=np.float64)
    for index, column in enumerate(columns):
        rows[index] = _to_floats(dataframe[column], marks)
        invalid = ~np.isfinite(rows[index])
        if invalid.any():
            first = int(np.argmax(invalid)) + 1
            raise NonFiniteValueError(
                f"column {column!r} has {int(invalid.sum())} empty or non-numeric"
                f" cell(s), the first in data row {first}",
                column=column,
                row=first,
            )
    return rows


def _to_floats(series: pd.Series, marks: DecimalMarks) -> np.ndarray:
    if pd.api.types.is_numeric_dtype(series):
        values: np.ndarray = series.to_numpy(dtype=np.float64)
        return values
    return np.array([decimal_text.parse_number(value, marks) for value in series], dtype=np.float64)


def load(
    content: bytes,
    file_name: str,
    injection_name: str,
    column_mapping: ColumnMapping | None = None,
) -> AlgorithmRawData:
    """One-shot helper: parse bytes and convert to ``AlgorithmRawData``.

    ``injection_name`` is ignored when there is a ``column_mapping``.
    """
    dataframe, marks = parse_file(content, file_name)
    dataframe = without_timestamps(dataframe)
    if column_mapping is not None:
        return to_mapped_raw_data(dataframe, column_mapping, marks)
    return to_algorithm_raw_data(dataframe, injection_name, marks)
