"""Reading and writing the app's JSON files safely.

The server answers several requests at once. A file written in place can be
read half-written by another request, or left half-written by a crash, and a
loader that treats an unreadable file as "empty" then saves that emptiness
over the real data. So every write here goes to a temporary file first and is
swapped in whole, and writes take turns.
"""

import json
import os
import threading
from pathlib import Path

# One lock for every data file: writes are rare and small, so taking turns costs nothing.
WRITE_LOCK = threading.RLock()


def write_json_atomic(path: Path, data, indent: int = 2, sort_keys: bool = False) -> None:
    """Replace `path` with `data` as JSON, all at once or not at all."""
    path = Path(path)
    with WRITE_LOCK:
        partial = path.with_name(path.name + ".partial")
        with open(partial, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False, sort_keys=sort_keys)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, path)


def read_json(path: Path, default):
    """The JSON in `path`, or `default` when the file is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default
