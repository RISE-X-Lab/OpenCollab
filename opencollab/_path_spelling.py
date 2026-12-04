from __future__ import annotations

import os
import unicodedata
from pathlib import Path


def _path_alias_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _directory_entry(path: Path, directories: dict[Path, dict[str, Path]]) -> Path:
    parent = path.parent
    entries = directories.get(parent)
    if entries is None:
        try:
            entries = {entry.name: entry for entry in parent.iterdir()}
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            entries = {}
        directories[parent] = entries
    if path.name in entries:
        return path
    try:
        requested = path.lstat()
    except OSError:
        return path
    key = _path_alias_key(path.name)
    for entry in entries.values():
        if _path_alias_key(entry.name) != key:
            continue
        try:
            if os.path.samestat(entry.lstat(), requested):
                return entry
        except OSError:
            continue
    return path
