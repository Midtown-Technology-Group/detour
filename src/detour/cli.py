# Copyright (C) 2026 Midtown Technology Group LLC.
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Never

import typer
from rich.console import Console
from rich.tree import Tree

from .config import DetourConfig, load_config
from .locking import file_lock
from .notes import append_event
from .state import DetourState, StateError, StateUpdate

app = typer.Typer(help="Track work detours in a small stack and daily Markdown notes.")
console = Console()


@app.callback()
def main(
    ctx: typer.Context,
    agent: str | None = typer.Option(
        None,
        "--agent",
        help="Use a named agent stack. Defaults to DETOUR_AGENT or config.",
    ),
) -> None:
    ctx.obj = {"agent": agent} if agent else {}


@app.command()
def start(
    ctx: typer.Context,
    title: str,
    force: bool = typer.Option(False, "--force", help="Replace an active stack."),
    key: str | None = typer.Option(None, "--key", help="Idempotency key."),
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    _start(ctx, title, force, key, json_output)


def _start(
    ctx: typer.Context,
    title: str,
    force: bool,
    key: str | None,
    json_output: bool,
) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    with _handle_errors(), state.transaction() as update:
        result = update.start(title, force=force, key=key)
        if result.created:
            _record_change(cfg, update, result.depth, "started", title)
    _print_result(
        state.agent,
        "start",
        update.stack,
        result.created,
        json_output,
        f"Started: {title}",
    )


@app.command("into")
def into_detour(
    ctx: typer.Context,
    title: str,
    key: str | None = typer.Option(None, "--key", help="Idempotency key."),
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    _into(ctx, title, key, json_output)


def _into(ctx: typer.Context, title: str, key: str | None, json_output: bool) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    with _handle_errors(), state.transaction() as update:
        result = update.push(title, key=key)
        if result.created:
            _record_change(cfg, update, result.depth, "detour", title)
    _print_result(
        state.agent,
        "into",
        update.stack,
        result.created,
        json_output,
        f"Detour: {title}",
    )


@app.command()
def done(
    ctx: typer.Context,
    note: str | None = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    _pop_with_event(ctx, "done", note, json_output)


@app.command()
def back(
    ctx: typer.Context,
    note: str | None = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    _pop_with_event(ctx, "back", note, json_output)


@app.command()
def log(
    ctx: typer.Context,
    message: str,
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    _append_note(ctx, "note", message, "log", "Logged.", json_output)


@app.command()
def pothole(
    ctx: typer.Context,
    message: str,
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    _append_note(ctx, "pothole", message, "pothole", "Pothole marked.", json_output)


@app.command()
def status(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    stack = state.load()
    if json_output:
        _print_json(_stack_payload(state.agent, "status", stack, created=False))
        return
    if not stack:
        console.print("No active detour.")
        return

    root = Tree(stack[0].title)
    node = root
    for item in stack[1:]:
        node = node.add(item.title)
    console.print(root)


@app.command()
def reset(
    ctx: typer.Context,
    yes: bool = typer.Option(False, "--yes", help="Clear the active stack."),
) -> None:
    if not yes:
        _fail(StateError("Pass --yes to reset the active stack."))
    cfg = load_config()
    with _handle_errors(), _state(cfg, ctx).transaction() as update:
        update.save([])
    console.print("Reset.")


@app.command()
def event(
    ctx: typer.Context,
    payload: str,
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        _fail(StateError(f"Invalid event JSON: {exc.msg}"))
    if not isinstance(data, dict):
        _fail(StateError("Event JSON must be an object."))

    event_type = data.get("type")
    title = data.get("title")
    note = data.get("note")
    key = data.get("key")
    if key is not None and not isinstance(key, str):
        _fail(StateError("Event key must be a string."))

    if event_type == "start":
        if not isinstance(title, str):
            _fail(StateError("Event title must be a string."))
        _start(ctx, title, force=False, key=key, json_output=json_output)
    elif event_type == "into":
        if not isinstance(title, str):
            _fail(StateError("Event title must be a string."))
        _into(ctx, title, key=key, json_output=json_output)
    elif event_type == "done":
        if note is not None and not isinstance(note, str):
            _fail(StateError("Event note must be a string."))
        _pop_with_event(ctx, "done", note, json_output)
    elif event_type == "back":
        if note is not None and not isinstance(note, str):
            _fail(StateError("Event note must be a string."))
        _pop_with_event(ctx, "back", note, json_output)
    elif event_type == "log":
        message = data.get("message")
        if not isinstance(message, str):
            _fail(StateError("Event message must be a string."))
        _append_note(ctx, "note", message, "log", "Logged.", json_output)
    elif event_type == "pothole":
        message = data.get("message")
        if not isinstance(message, str):
            _fail(StateError("Event message must be a string."))
        _append_note(ctx, "pothole", message, "pothole", "Pothole marked.", json_output)
    else:
        _fail(StateError("Event type must be one of start, into, done, back, log, or pothole."))


@app.command("config")
def show_config() -> None:
    cfg = load_config()
    console.print(f"config_dir: {cfg.config_dir}")
    console.print(f"config_file: {cfg.config_file}")
    console.print(f"state_dir: {cfg.state_dir}")
    console.print(f"state_file: {cfg.state_file}")
    console.print(f"notes_dir: {cfg.notes_dir}")
    console.print(f"section_heading: {cfg.section_heading}")
    console.print(f"time_format: {cfg.time_format}")
    console.print(f"note_filename_format: {cfg.note_filename_format}")
    console.print(f"note_style: {cfg.note_style}")
    console.print(f"agent_name: {cfg.agent_name}")


@app.command()
def agents(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    payload = {
        agent: {
            "stack_depth": len(stack),
            "current": stack[-1].title if stack else None,
        }
        for agent, stack in state.load_all().items()
    }
    if json_output:
        _print_json({"status": "ok", "action": "agents", "agent": state.agent, "agents": payload})
        return
    if not payload:
        console.print("No active agent stacks.")
        return
    for agent, summary in payload.items():
        console.print(f"{agent}: {summary['current']} ({summary['stack_depth']})")


@app.command()
def merge(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    with _handle_errors(), state.snapshot() as agents:
        lanes = {agent: [item.title for item in stack] for agent, stack in agents.items() if stack}
        if not lanes:
            _fail(StateError("No active agent lanes to merge."))

        now = datetime.now()
        with file_lock(cfg.notes_dir / ".detour.lock"):
            children = ((f"lane {agent}", " -> ".join(titles)) for agent, titles in lanes.items())
            note_path = _record(cfg, 0, "merge", "active lanes", now, children=children)

    if json_output:
        _print_json(
            {
                "status": "ok",
                "action": "merge",
                "agent": state.agent,
                "note": str(note_path),
                "lanes": lanes,
            }
        )
        return
    console.print(f"Merged {len(lanes)} lane(s) into {note_path}.")


def _pop_with_event(ctx: typer.Context, action: str, note: str | None, json_output: bool) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    with _handle_errors(), state.transaction() as update:
        item = update.pop()
        _record_change(cfg, update, len(update.stack), action, note)
    suffix = f": {note}" if note else ""
    _print_result(
        state.agent,
        action,
        update.stack,
        True,
        json_output,
        f"{action.title()}: {item.title}{suffix}",
    )


def _append_note(
    ctx: typer.Context,
    note_action: str,
    message: str,
    result_action: str,
    human_message: str,
    json_output: bool,
) -> None:
    cfg = load_config()
    state = _state(cfg, ctx)
    with _handle_errors(), state.snapshot() as agents:
        stack = agents.get(state.agent, [])
        if not stack:
            _fail(StateError("No active detour."))
        with file_lock(cfg.notes_dir / ".detour.lock"):
            _record(cfg, len(stack) - 1, note_action, message)
    _print_result(state.agent, result_action, stack, True, json_output, human_message)


@contextmanager
def _handle_errors() -> Iterator[None]:
    try:
        yield
    except (StateError, OSError, ValueError) as exc:
        _fail(exc)


def _record_change(
    cfg: DetourConfig, update: StateUpdate, depth: int, action: str, message: str | None
) -> None:
    # Always take the state lock before the journal lock.
    with file_lock(cfg.notes_dir / ".detour.lock"):
        _record(cfg, depth, action, message, publication=update.publish_with_note())


def _record(
    cfg: DetourConfig,
    depth: int,
    action: str,
    message: str | None,
    when: datetime | None = None,
    *,
    children: Iterable[tuple[str, str]] = (),
    publication: AbstractContextManager[None] | None = None,
) -> Path:
    return append_event(
        cfg.notes_dir,
        cfg.section_heading,
        when or datetime.now(),
        cfg.time_format,
        depth,
        action,
        message,
        cfg.note_filename_format,
        cfg.note_style,
        children=children,
        publication=publication,
    )


def _state(cfg: DetourConfig, ctx: typer.Context) -> DetourState:
    return DetourState(cfg.state_file, agent=_agent_name(cfg, ctx))


def _agent_name(cfg: DetourConfig, ctx: typer.Context) -> str:
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    value = obj.get("agent") or cfg.agent_name
    if not isinstance(value, str):
        raise StateError("Agent name must be a string.")
    return value


def _fail(exc: Exception) -> Never:
    console.print(f"[red]{exc}[/red]")
    for note in getattr(exc, "__notes__", ()):
        console.print(note, style="red", markup=False)
    raise typer.Exit(1)


def _print_result(
    agent: str,
    action: str,
    stack: list[Any],
    created: bool,
    json_output: bool,
    human_message: str,
) -> None:
    if json_output:
        _print_json(_stack_payload(agent, action, stack, created))
        return
    console.print(human_message)


def _stack_payload(agent: str, action: str, stack: list[Any], created: bool) -> dict[str, Any]:
    return {
        "status": "ok",
        "action": action,
        "agent": agent,
        "created": created,
        "stack_depth": len(stack),
        "current": stack[-1].title if stack else None,
        "stack": [item.to_dict() for item in stack],
    }


def _print_json(payload: dict[str, Any]) -> None:
    typer.echo(json.dumps(payload, separators=(",", ":")))


if __name__ == "__main__":
    app()
