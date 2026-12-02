"""Shared low-level file and Markdown frontmatter helpers."""

from __future__ import annotations

import contextlib
import os
import re
import threading
from pathlib import Path

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_KEY_RE = re.compile(r"^([A-Za-z_][\w-]*):\s*(.*)$")


def atomic_write(path: Path, data: bytes | str, mode: int | None = None) -> None:
    """Atomically write bytes or UTF-8 text via a same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    raw = data.encode("utf-8") if isinstance(data, str) else data
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract YAML-lite frontmatter pairs and remaining body from Markdown text."""
    m_block = _FRONTMATTER_RE.match(text)
    if m_block is None:
        return {}, text
    block, body = m_block.group(1), text[m_block.end() :]
    lines = block.splitlines()
    meta: dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = _KEY_RE.match(lines[i])
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">-", ">", "|", "|-", ""):
            collected: list[str] = []
            j = i + 1
            while j < len(lines):
                cont = lines[j]
                if cont.strip() and not cont.startswith((" ", "\t")):
                    break
                if cont.strip():
                    collected.append(cont.strip())
                j += 1
            val = " ".join(collected)
            i = j
        else:
            i += 1
        s = val.strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
            s = s[1:-1].strip()
        if s:
            meta[key] = s
    return meta, body
