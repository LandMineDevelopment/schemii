"""CSV batches for both retained cursors and in-memory results."""

from collections.abc import Iterable
import csv
import io
import json


def _field(value: object) -> object:
    if value is None:
        return r"\N"
    if isinstance(value, str) and value.lstrip("\\") == "N" and value.startswith("\\"):
        return "\\" + value
    if isinstance(value, (dict, list, tuple, bool)):
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    return value


def csv_batch(rows: Iterable[Iterable[object]], *, encoded: bool = False) -> bytes:
    """File adapters already encode NULL, blobs and special text on export."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    for row in rows:
        writer.writerow(row if encoded else map(_field, row))
    return buffer.getvalue().encode()
