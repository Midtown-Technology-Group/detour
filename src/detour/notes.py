# Copyright (C) 2026 Midtown Technology Group LLC.
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import os
from collections.abc import Iterable
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from pathlib import Path


def append_event(
    notes_dir: Path,
    section_heading: str,
    when: datetime,
    time_format: str,
    depth: int,
    action: str,
    message: str | None = None,
    note_filename_format: str = "%Y-%m-%d",
    note_style: str = "markdown",
    *,
    children: Iterable[tuple[str, str]] = (),
    publication: AbstractContextManager[None] | None = None,
) -> Path:
    """Publish one event and its immediate children in one journal replacement."""
    notes_dir.mkdir(parents=True, exist_ok=True)
    note_path = notes_dir / f"{when.strftime(note_filename_format)}.md"
    text = note_path.read_text(encoding="utf-8") if note_path.exists() else ""
    entries = [(depth, action, message)]
    entries.extend((depth + 1, label, detail) for label, detail in children)
    for level, label, detail in entries:
        # Earlier versions wrote and reread the note between lanes. Preserve
        # text-mode newline conversion for titles containing carriage returns.
        if level > depth and "\r" in text:
            text = text.replace("\n", os.linesep).replace("\r\n", "\n").replace("\r", "\n")
        if note_style == "logseq":
            text = _append_logseq_event(
                text, section_heading, when, time_format, level, label, detail
            )
        elif note_style == "markdown":
            text = _ensure_section(text, section_heading)
            line = _format_event(when, time_format, level, label, detail)
            text = text + line if text.endswith("\n\n") else text.rstrip() + "\n" + line
        else:
            raise ValueError("note_style must be markdown or logseq")
    _atomic_write(note_path, text, publication or nullcontext())
    return note_path


def _ensure_section(text: str, section_heading: str) -> str:
    if not text:
        return f"{section_heading}\n\n"
    # Most journals start with the section. Avoid splitting the whole note.
    if text.startswith(section_heading + "\n") and section_heading.isprintable():
        return text
    if section_heading in text.splitlines():
        return text
    return text.rstrip() + f"\n\n{section_heading}\n\n"


def _format_event(
    when: datetime,
    time_format: str,
    depth: int,
    action: str,
    message: str | None,
) -> str:
    indent = "  " * depth
    suffix = f": {message}" if message else ""
    return f"{indent}- {when.strftime(time_format)} {action}{suffix}\n"


def _append_logseq_event(
    text: str,
    section_heading: str,
    when: datetime,
    time_format: str,
    depth: int,
    action: str,
    message: str | None,
) -> str:
    heading = section_heading.removeprefix("-").strip()
    section_line = f"- {heading}"
    line = _format_logseq_event(when, time_format, depth, action, message)
    if not text:
        return f"{section_line}\n{line}"

    lines = text.splitlines(keepends=True)
    section_index = _find_logseq_section(lines, section_line)
    if section_index is None:
        prefix = "" if text.endswith("\n") else "\n"
        return f"{text}{prefix}{section_line}\n{line}"

    insert_at = section_index + 1
    while insert_at < len(lines):
        candidate = lines[insert_at]
        if candidate.strip() and not candidate.startswith(("\t", " ")):
            break
        insert_at += 1
    if insert_at == len(lines) and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"
    lines.insert(insert_at, line)
    return "".join(lines)


def _find_logseq_section(lines: list[str], section_line: str) -> int | None:
    for index, line in enumerate(lines):
        if line.rstrip() == section_line:
            return index
    return None


def _format_logseq_event(
    when: datetime,
    time_format: str,
    depth: int,
    action: str,
    message: str | None,
) -> str:
    indent = "\t" * (depth + 1)
    suffix = f": {message}" if message else ""
    return f"{indent}- {when.strftime(time_format)} {action}{suffix}\n"


def _atomic_write(path: Path, text: str, publication: AbstractContextManager[None]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        with publication:
            os.replace(tmp, path)
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_error:
            exc.add_note(f"Could not remove temporary note: {cleanup_error}")
        raise
