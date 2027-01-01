# Copyright (C) 2026 Midtown Technology Group LLC.
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from .models import StackItem, TransitionResult


class StateError(RuntimeError):
    pass


class DetourState:
    def __init__(self, path: Path, agent: str = "default") -> None:
        self.path = path
        self.agent = _normalize_agent(agent)

    def load(self) -> list[StackItem]:
        return self.load_all().get(self.agent, [])

    def load_all(self) -> dict[str, list[StackItem]]:
        with self._lock(read_only=True):
            return self._read_all()

    def _read_all(self) -> dict[str, list[StackItem]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise StateError(f"State file is not valid JSON: {self.path}") from exc
        if not isinstance(data, dict):
            raise StateError(f"State file must contain a JSON object: {self.path}")
        if "agents" in data:
            agents = data["agents"]
            if not isinstance(agents, dict):
                raise StateError(f"State file agents field must be an object: {self.path}")
            return {
                _normalize_agent(name): _stack_from_payload(payload)
                for name, payload in agents.items()
            }
        return {"default": _stack_from_payload(data)}

    @contextmanager
    def _lock(self, *, read_only: bool = False) -> Iterator[None]:
        # Replacing stack.json would detach a lock on it. Keep the sibling
        # in place and let the OS release the lock when the handle closes.
        path = self.path.with_suffix(self.path.suffix + ".lock")
        if read_only and not path.exists():
            yield
            return
        if not read_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("rb" if read_only else "a+b") as lock:
            if sys.platform == "win32":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @contextmanager
    def transaction(self) -> Iterator[StateUpdate]:
        """Hold the same lock from the first read through both replacements."""
        with self._lock():
            update = StateUpdate(self)
            try:
                yield update
                update.commit()
            finally:
                if update.pending is not None:
                    update.pending.unlink(missing_ok=True)

    def save(self, stack: list[StackItem]) -> None:
        with self.transaction() as update:
            update.save(stack)

    def save_all(self, agents: dict[str, list[StackItem]]) -> None:
        with self.transaction() as update:
            update.save_all(agents)

    def start(self, title: str, force: bool = False, key: str | None = None) -> TransitionResult:
        with self.transaction() as update:
            return update.start(title, force, key)

    def push(self, title: str, key: str | None = None) -> TransitionResult:
        with self.transaction() as update:
            return update.push(title, key)

    def pop(self) -> StackItem:
        with self.transaction() as update:
            return update.pop()

    def reset(self) -> None:
        self.save([])


class StateUpdate:
    """A single locked snapshot shared by a transition and its journal entry."""

    def __init__(self, state: DetourState) -> None:
        self.state = state
        self.pending: Path | None = None

    @cached_property
    def agents(self) -> dict[str, list[StackItem]]:
        return self.state._read_all()

    @property
    def stack(self) -> list[StackItem]:
        return self.agents.get(self.state.agent, [])

    def save(self, stack: list[StackItem]) -> None:
        if stack:
            self.agents[self.state.agent] = stack
        else:
            self.agents.pop(self.state.agent, None)
        self.save_all(self.agents)

    def save_all(self, agents: dict[str, list[StackItem]]) -> None:
        payload = {
            "agents": {
                _normalize_agent(agent): {"stack": [item.to_dict() for item in stack]}
                for agent, stack in sorted(agents.items())
                if stack
            }
        }
        tmp = self.state.path.with_suffix(self.state.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        self.pending = tmp
        self.agents = agents

    def commit(self) -> None:
        if self.pending is not None:
            os.replace(self.pending, self.state.path)
            self.pending = None

    @contextmanager
    def publish_with_note(self) -> Iterator[None]:
        """Both files are staged. Restore the exact prior JSON if the note rename fails."""
        if self.pending is None:
            yield
            return
        path = self.state.path
        original = path.read_bytes() if path.exists() else None
        self.commit()
        try:
            yield
        except OSError:
            try:
                if original is None:
                    path.unlink()
                else:
                    tmp = path.with_suffix(path.suffix + ".tmp")
                    tmp.write_bytes(original)
                    os.replace(tmp, path)
            except OSError as exc:
                raise StateError(
                    f"Note and stack recovery failed. Check status before retrying: {exc}"
                ) from exc
            raise

    def start(self, title: str, force: bool = False, key: str | None = None) -> TransitionResult:
        stack = self.stack
        if stack and key and len(stack) == 1 and stack[0].key == key:
            return TransitionResult(depth=0, created=False, item=stack[0])
        if stack and not force:
            raise StateError("A detour stack is already active. Use --force to replace it.")
        item = StackItem(title=title, key=key)
        self.save([item])
        return TransitionResult(depth=0, created=True, item=item)

    def push(self, title: str, key: str | None = None) -> TransitionResult:
        stack = self.stack
        if not stack:
            raise StateError("No active detour. Start one first.")
        if key and stack[-1].key == key:
            return TransitionResult(depth=len(stack) - 1, created=False, item=stack[-1])
        item = StackItem(title=title, key=key)
        stack.append(item)
        self.save(stack)
        return TransitionResult(depth=len(stack) - 1, created=True, item=item)

    def pop(self) -> StackItem:
        stack = self.stack
        if not stack:
            raise StateError("No active detour.")
        item = stack.pop()
        self.save(stack)
        return item


def _stack_from_payload(payload: object) -> list[StackItem]:
    if not isinstance(payload, dict):
        raise StateError("State stack payload must be an object.")
    stack = payload.get("stack", [])
    if not isinstance(stack, list):
        raise StateError("State stack field must be a list.")
    return [StackItem.from_dict(item) for item in stack]


def _normalize_agent(agent: object) -> str:
    value = str(agent).strip()
    if not value:
        raise StateError("Agent name cannot be empty.")
    return value
