from __future__ import annotations

import csv
import hashlib
import io
import threading
from dataclasses import dataclass
from pathlib import Path

from .config import CSVConfig
from .contracts import CellRef

_PARSER_LOCK = threading.Lock()


class InputError(ValueError):
    pass


@dataclass(frozen=True)
class OriginalSnapshot:
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    file_name: str
    digest: str
    config: CSVConfig

    @property
    def column_ids(self):
        return [f"c{i:04d}" for i in range(len(self.header))]

    @property
    def columns(self):
        return [{"column_id": c, "column_index": i, "original_name": self.header[i]} for i, c in enumerate(self.column_ids)]

    def column_index(self, column_id):
        if not isinstance(column_id, str) or column_id not in self.column_ids:
            raise ValueError("unknown column ID")
        return int(column_id[1:])

    def indices(self, cell: CellRef):
        row, col = int(cell.row_id[1:]), self.column_index(cell.column_id)
        if row >= len(self.rows) or cell.row_id != f"r{row:06d}":
            raise ValueError("unknown or noncanonical row ID")
        return row, col

    def value(self, cell):
        row, col = self.indices(cell)
        return self.rows[row][col]

    def ref(self, row, col):
        return CellRef(row_id=f"r{row:06d}", column_id=f"c{col:04d}")

    def metadata(self):
        return {"file_name": self.file_name, "input_digest": self.digest, "encoding": self.config.encoding,
                "dialect": {k: getattr(self.config, k) for k in ("delimiter", "quotechar", "doublequote", "escapechar")},
                "columns": self.columns, "data_row_count": len(self.rows)}

    def analysis_view(self):
        import pandas as pd
        return pd.DataFrame(self.rows, columns=self.column_ids, dtype=object)


def parse_bytes(data: bytes, name: str, config: CSVConfig):
    if len(data) > config.max_input_bytes:
        raise InputError("input exceeds max_input_bytes")
    try:
        text = data.decode(config.encoding, errors="strict")
        with _PARSER_LOCK:
            previous_limit = csv.field_size_limit()
            csv.field_size_limit(config.max_field_characters)
            try:
                reader = csv.reader(io.StringIO(text, newline=""), delimiter=config.delimiter,
                                    quotechar=config.quotechar, doublequote=config.doublequote,
                                    escapechar=config.escapechar, strict=True)
                header = next(reader, None)
                if not header:
                    raise InputError("CSV must have a nonempty header record")
                records = []
                for row in reader:
                    if len(row) != len(header):
                        raise InputError(f"record r{len(records):06d} has {len(row)} fields, expected {len(header)}")
                    if any(len(value) > config.max_field_characters for value in row):
                        raise InputError("field exceeds max_field_characters")
                    records.append(tuple(row))
            finally:
                csv.field_size_limit(previous_limit)
    except (UnicodeError, csv.Error) as error:
        raise InputError(f"CSV decoding/parsing failed ({type(error).__name__})") from error
    return OriginalSnapshot(tuple(header), tuple(records), name, hashlib.sha256(data).hexdigest(), config)


def load_csv(path: Path, config: CSVConfig):
    try:
        with path.open("rb") as handle:
            data = handle.read(config.max_input_bytes + 1)
    except OSError as error:
        raise InputError(f"cannot read input ({type(error).__name__})") from error
    return parse_bytes(data, path.name, config)


def write_csv(path: Path, snapshot: OriginalSnapshot, rows):
    with path.open("x", encoding=snapshot.config.encoding, newline="") as handle:
        writer = csv.writer(handle, delimiter=snapshot.config.delimiter, quotechar=snapshot.config.quotechar,
                            doublequote=snapshot.config.doublequote, escapechar=snapshot.config.escapechar,
                            lineterminator="\n")
        writer.writerow(snapshot.header)
        writer.writerows(rows)
