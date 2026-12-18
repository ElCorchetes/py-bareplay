"""Shared JSON-file helpers for settings, identity and pairing stores.

Every store used to repeat the same ``exists``/``open``/``json.load``/
``except`` sequence. Reading never raises; a missing, unreadable or corrupt
file is simply treated as empty.
"""

import json
import os
from typing import Any, Optional


def read_json(path: str) -> Optional[Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def read_json_dict(path: str) -> dict:
    data = read_json(path)
    return data if isinstance(data, dict) else {}


def write_json(path: str, data: Any) -> bool:
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        return True
    except OSError:
        return False


def merge_json(path: str, updates: dict) -> bool:
    data = read_json_dict(path)
    data.update(updates)
    return write_json(path, data)
