# Copyright (C) 2026 Midtown Technology Group LLC.
# SPDX-License-Identifier: AGPL-3.0-only

import json
import multiprocessing
import os
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from detour.cli import app
from detour.notes import append_event
from detour.state import DetourState


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text('note_filename_format = "journal"\n', encoding="utf-8")
    monkeypatch.setenv("DETOUR_CONFIG_DIR", str(config))
    monkeypatch.setenv("DETOUR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DETOUR_NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("DETOUR_AGENT", "default")
    return tmp_path / "state" / "stack.json", tmp_path / "notes" / "journal.md"


def _run(*args: str) -> dict:
    result = CliRunner().invoke(app, [*args, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


def _other_start(ready, agent: str) -> None:
    ready.set()
    _run("--agent", agent, "start", "Second", "--key", "task")


@pytest.mark.parametrize("other", ["beta", "alpha"])
def test_overlapping_starts(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    state, note = files
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    writer = ctx.Process(target=_other_start, args=(ready, other))
    write_text = Path.write_text

    def overlap(path, *args, **kwargs):
        if path == state.with_suffix(".json.tmp"):
            # A has read the shared snapshot. Give B a chance to finish before
            # A publishes it. With serialization B waits for A to commit.
            writer.start()
            assert ready.wait(15)
            writer.join(1)
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", overlap)
    try:
        first = _run("--agent", "alpha", "start", "First", "--key", "task")
        writer.join(15)
        assert writer.exitcode == 0
    finally:
        if writer.is_alive():
            writer.terminate()
            writer.join(5)

    assert first["created"] and first["current"] == "First"
    expected = {"alpha": "First"}
    if other == "beta":
        expected["beta"] = "Second"
    agents = DetourState(state).load_all()
    assert {name: stack[-1].title for name, stack in agents.items()} == expected
    text = note.read_text(encoding="utf-8")
    assert text.count("started:") == len(expected)
    for title in expected.values():
        assert f"started: {title}" in text


@pytest.mark.parametrize(
    "args, current, event",
    [
        (["done", "Finished"], "Parent", "done: Finished"),
        (["event", '{"type":"back","note":"Returning"}'], "Parent", "back: Returning"),
        (["into", "Nested", "--key", "next"], "Nested", "detour: Nested"),
        (["start", "Replacement", "--force"], "Replacement", "started: Replacement"),
    ],
)
def test_failed_note_write_leaves_stack_intact_for_retry(
    files: tuple[Path, Path], args: list[str], current: str, event: str
) -> None:
    state, note = files
    _run("start", "Parent")
    _run("into", "Child", "--key", "child")
    _run("--agent", "beta", "start", "Unrelated")
    before = state.read_bytes(), note.read_bytes()

    # Refuse a real write even on Windows or when running as root.
    blocker = note.with_suffix(".md.tmp")
    blocker.mkdir()
    failed = CliRunner().invoke(app, [*args, "--json"])
    assert failed.exit_code != 0
    assert (state.read_bytes(), note.read_bytes()) == before
    blocker.rmdir()

    retried = _run(*args)
    assert retried["created"] and retried["current"] == current
    assert _run("--agent", "beta", "status")["current"] == "Unrelated"
    assert note.read_text(encoding="utf-8").count(event) == 1


@pytest.mark.parametrize("destination", ["stack.json", "journal.md"])
def test_failed_replacement_preserves_legacy_state_and_note(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    state, note = files
    state.parent.mkdir()
    note.parent.mkdir()
    state.write_bytes(b'{"stack":[{"title":"Parent"},{"title":"Child"}]}\r\n')
    note.write_bytes(b"# Existing notes\r\n")
    before = state.read_bytes(), note.read_bytes()
    replace = os.replace

    def reject(source, target):
        if Path(target).name == destination:
            raise PermissionError("File in use")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", reject)
        failed = CliRunner().invoke(app, ["done", "Finished"])
    assert failed.exit_code != 0 and "File in use" in failed.output
    assert (state.read_bytes(), note.read_bytes()) == before
    assert not state.with_suffix(".json.tmp").exists()
    assert not note.with_suffix(".md.tmp").exists()

    assert _run("done", "Finished")["current"] == "Parent"
    assert note.read_text(encoding="utf-8").count("done: Finished") == 1


def test_note_cleanup_failure_preserves_recovery_warning(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, note = files
    _run("start", "Parent")
    _run("into", "Child")
    original_state = state.read_bytes()
    original_note = note.read_bytes()
    replace = os.replace
    unlink = Path.unlink

    def reject_note_and_restore(source, target):
        if target == note:
            raise PermissionError("Note publication denied")
        if target == state and state.read_bytes() != original_state:
            raise PermissionError("Restore denied")
        replace(source, target)

    def reject_cleanup(path, *, missing_ok=False):
        if path == note.with_suffix(".md.tmp"):
            raise PermissionError("Cleanup denied")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", reject_note_and_restore)
        patch.setattr(Path, "unlink", reject_cleanup)
        failed = CliRunner().invoke(app, ["done"])

    assert failed.exit_code == 1
    assert _run("status")["current"] == "Parent"
    assert note.read_bytes() == original_note
    output = " ".join(failed.output.split())
    assert output.startswith("Note and stack recovery failed. Check status before retrying")
    assert "Restore denied" in output
    assert "Cleanup denied" in output


def test_rejected_first_note_does_not_leave_an_active_stack(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, note = files
    replace = os.replace

    def reject_note(source, target):
        if target == note:
            raise PermissionError("File in use")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", reject_note)
        failed = CliRunner().invoke(app, ["start", "First", "--key", "task"])
    assert failed.exit_code != 0 and "File in use" in failed.output
    assert not state.exists() and not note.exists()
    assert _run("start", "First", "--key", "task")["created"]
    assert note.read_text(encoding="utf-8").count("started: First") == 1


def test_merge_never_rewrites_legacy_state(files: tuple[Path, Path]) -> None:
    state, note = files
    state.parent.mkdir()
    original = b'{"stack":[{"title":"Parent"}]}\r\n'
    state.write_bytes(original)

    assert _run("merge")["lanes"] == {"default": ["Parent"]}
    assert state.read_bytes() == original
    assert "lane default: Parent" in note.read_text(encoding="utf-8")


@pytest.mark.parametrize("style", ["markdown", "logseq"])
def test_merge_publishes_one_complete_snapshot(
    files: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str
) -> None:
    state, note = files
    (tmp_path / "config" / "config.toml").write_text(
        f'note_style = "{style}"\nnote_filename_format = "journal"\n'
        'section_heading = "Detours"\ntime_format = "fixed"\n',
        encoding="utf-8",
    )
    state.parent.mkdir()
    agents = {
        "alpha": {"stack": [{"title": "One\r\ntwo"}, {"title": "Nested  "}]},
        "idle": {"stack": []},
        "beta": {"stack": [{"title": "Last"}]},
    }
    original = json.dumps({"agents": agents}).encode()
    state.write_bytes(original)
    note.parent.mkdir()
    note.write_bytes(b"- Detours\r\n\t- Prior\r\n- Other")

    # The established single-event format is the reference for each style.
    expected = tmp_path / "expected" / note.name
    expected.parent.mkdir()
    expected.write_bytes(note.read_bytes())
    for depth, action, message in [
        (0, "merge", "active lanes"),
        (1, "lane alpha", "One\r\ntwo -> Nested  "),
        (1, "lane beta", "Last"),
    ]:
        append_event(
            expected.parent,
            "Detours",
            datetime(2026, 1, 1),
            "fixed",
            depth,
            action,
            message,
            "journal",
            style,
        )

    replace = os.replace
    published = []

    def observe(src, dst):
        if Path(dst) == note:
            published.append(Path(src).read_bytes())
        replace(src, dst)

    monkeypatch.setattr(os, "replace", observe)
    assert _run("merge")["lanes"] == {"alpha": ["One\r\ntwo", "Nested  "], "beta": ["Last"]}
    assert published == [expected.read_bytes()]
    assert state.read_bytes() == original


def test_invalid_snapshot_style_preserves_existing_journal(tmp_path: Path) -> None:
    note = tmp_path / "journal.md"
    original = b"Existing journal\r\n"
    note.write_bytes(original)
    with pytest.raises(ValueError, match="note_style must be markdown or logseq"):
        append_event(
            tmp_path,
            "Detours",
            datetime(2026, 4, 28),
            "%H:%M",
            0,
            "merge",
            note_filename_format="journal",
            note_style="unknown",
            children=[("lane", "First")],
        )
    assert note.read_bytes() == original


def test_merge_rejected_at_last_lane_leaves_no_partial_note(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, note = files
    _run("--agent", "alpha", "start", "First")
    _run("--agent", "beta", "start", "Second")
    state_before = state.read_bytes()
    note_before = note.read_bytes()
    replace = os.replace

    def reject_full_snapshot(src, dst):
        if Path(dst) == note and b"lane beta" in Path(src).read_bytes():
            raise OSError("Journal is full")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", reject_full_snapshot)
        result = CliRunner().invoke(app, ["merge", "--json"])
    assert result.exit_code != 0
    assert "Journal is full" in result.output
    assert state.read_bytes() == state_before
    assert note.read_bytes() == note_before
    assert not note.with_suffix(".md.tmp").exists()
    _run("merge")
    assert note.read_text(encoding="utf-8").count("merge: active lanes") == 1


def test_first_reader_rechecks_when_a_writer_creates_the_lock(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = files
    state.parent.mkdir()
    original = '{"stack":[{"title":"Parent"},{"title":"Child"}]}'
    state.write_text(original, encoding="utf-8")
    read_text = Path.read_text

    def read_during_rollback(path, *args, **kwargs):
        if path == state and not state.with_suffix(".json.lock").exists():
            # The first writer publishes JSON and then rolls back before the
            # reader returns the bytes it saw between replacements.
            state.with_suffix(".json.lock").touch()
            state.write_text('{"stack":[{"title":"Parent"}]}', encoding="utf-8")
            provisional = read_text(path, *args, **kwargs)
            state.write_text(original, encoding="utf-8")
            return provisional
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_during_rollback)
    assert _run("status")["current"] == "Child"


def test_journal_only_commands_work_with_read_only_state(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, note = files
    state.parent.mkdir()
    original = b'{"stack":[{"title":"Parent"}]}'
    state.write_bytes(original)
    open_file = Path.open

    def read_only(path, mode="r", *args, **kwargs):
        if path.parent == state.parent and any(flag in mode for flag in "wax+"):
            raise PermissionError("Read-only state storage")
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_only)
    assert _run("merge")["lanes"] == {"default": ["Parent"]}
    assert _run("log", "Still working")["current"] == "Parent"
    assert state.read_bytes() == original
    text = note.read_text(encoding="utf-8")
    assert "lane default: Parent" in text and "note: Still working" in text
