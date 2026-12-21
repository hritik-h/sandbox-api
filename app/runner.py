"""Runs each task with the Claude Code CLI (`claude -p`), with its Bash sandbox switched on.

Claude Code signs in with your own Claude subscription: the login saved by
`claude auth login`, or a CLAUDE_CODE_OAUTH_TOKEN made with `claude setup-token`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from collections import deque
from typing import Any

from .config import ENV_FILE, LOCAL_ENV_FILE, Settings
from .models import Task, TaskEvent, TaskStatus, utcnow
from .store import TaskStore

log = logging.getLogger(__name__)

MAX_EVENT_CHARS = 2000
CANCEL_GRACE_SECONDS = 15
STDOUT_LINE_LIMIT = 32 * 1024 * 1024

SYSTEM_PROMPT_APPEND = """\
You are running unattended on a server. The person who sent this task is using \
their phone and cannot answer questions while you work, so make reasonable \
assumptions and state them. Work only inside the current working directory. \
Shell commands run in a sandbox: network access is limited to an allowlist, and \
connections to other hosts fail. If something you need is blocked, say so in your \
final answer rather than looking for a way around it. Finish with a short summary \
of what you did, and list any files you created by their paths relative to the \
working directory."""

# Never passed to Claude Code: it must sign in with the subscription, not an API key,
# and the phone token is no business of Claude's.
REMOVED_ENV_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "SANDBOX_API_TOKEN", "CLAUDECODE")
# Hidden from the shell commands Claude runs inside the sandbox.
SANDBOX_HIDDEN_ENV_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "SANDBOX_API_TOKEN")


def _clip(text: str, limit: int = MAX_EVENT_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 15] + "\n...[truncated]"


def _describe_tool_use(block: dict[str, Any]) -> str:
    name = block.get("name", "tool")
    data = block.get("input") or {}
    if isinstance(data, dict):
        for key in ("command", "file_path", "path", "pattern", "url", "query", "description"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return f"{name}: {_clip(value, 500)}"
    return f"{name}: {_clip(json.dumps(data, default=str), 500)}"


def _tool_result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for item in content if isinstance(content, list) else [content]:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        else:
            parts.append(f"[{item.get('type', 'content') if isinstance(item, dict) else 'content'}]")
    return "\n".join(parts)


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    """Signal Claude Code and every command it started."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


class TaskRunner:
    def __init__(self, settings: Settings, store: TaskStore) -> None:
        self.settings = settings
        self.store = store
        self._sem = asyncio.Semaphore(settings.max_concurrent_tasks)
        self._handles: dict[str, asyncio.Task[None]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancel_requested: set[str] = set()
        self._done: dict[str, asyncio.Event] = {}

    # ---- public API -------------------------------------------------------

    def submit(self, task: Task, resume_session: str | None = None) -> None:
        self._done[task.id] = asyncio.Event()
        handle = asyncio.create_task(self._run(task, resume_session), name=f"task-{task.id}")
        self._handles[task.id] = handle
        handle.add_done_callback(lambda _h, tid=task.id: self._handles.pop(tid, None))

    async def wait(self, task_id: str, timeout: float) -> None:
        done = self._done.get(task_id)
        if done is None or timeout <= 0:
            return
        try:
            await asyncio.wait_for(done.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    async def cancel(self, task: Task) -> None:
        if task.finished:
            return
        self._cancel_requested.add(task.id)
        proc = self._procs.get(task.id)
        if proc is None:
            # Still waiting for a free slot: stop it outright.
            handle = self._handles.get(task.id)
            if handle is not None:
                handle.cancel()
            return
        # Ask Claude Code to stop, then force it if it hasn't after a grace period.
        _signal_group(proc, signal.SIGINT)
        asyncio.create_task(self._force_kill_later(task.id, proc))

    async def shutdown(self) -> None:
        handles = list(self._handles.values())
        for handle in handles:
            handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)

    async def login_status(self) -> dict[str, Any]:
        """What `claude auth status` reports (signed in or not, and how)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self.settings.claude_bin, "auth", "status", "--json",
                env=self._env(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
            data = json.loads(out or b"{}")
        except Exception as e:  # noqa: BLE001
            return {"loggedIn": False, "error": f"{type(e).__name__}: {e}"}
        return {k: data.get(k) for k in ("loggedIn", "authMethod", "subscriptionType")}

    # ---- internals --------------------------------------------------------

    async def _force_kill_later(self, task_id: str, proc: asyncio.subprocess.Process) -> None:
        await asyncio.sleep(CANCEL_GRACE_SECONDS)
        if proc.returncode is None:
            log.warning("Task %s did not stop after SIGINT; killing it", task_id)
            _signal_group(proc, signal.SIGKILL)

    def _event(self, task: Task, type_: str, text: str, is_error: bool = False) -> None:
        self.store.add_event(task, TaskEvent(type=type_, text=_clip(text), is_error=is_error))

    def _finish(self, task: Task, status: TaskStatus, error: str | None = None) -> None:
        if task.finished:
            return
        task.status = status
        if error:
            task.error = error
        task.finished_at = utcnow()
        self.store.save(task)
        log.info("Task %s finished: %s", task.id, status.value)

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in REMOVED_ENV_VARS}
        if not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
            env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        return env

    def _command(self, resume_session: str | None) -> list[str]:
        s = self.settings
        sandbox: dict[str, Any] = {
            "enabled": True,
            # Refuse to run at all if the OS sandbox can't start.
            "failIfUnavailable": True,
            # Sandboxed Bash commands run without asking...
            "autoAllowBashIfSandboxed": True,
            # ...and Claude may not ask to run anything outside the sandbox.
            "allowUnsandboxedCommands": False,
            "network": {
                "allowedDomains": s.allowed_domains,
                # Block hosts that aren't listed instead of asking (nobody is there to answer).
                "strictAllowlist": True,
            },
            "filesystem": {
                # Keep shell commands away from this app's secrets and task records.
                "denyRead": [str(s.data_dir), str(ENV_FILE), str(LOCAL_ENV_FILE)],
            },
            "credentials": {
                "envVars": [{"name": name, "mode": "deny"} for name in SANDBOX_HIDDEN_ENV_VARS],
            },
        }
        if s.weaker_nested_sandbox:
            sandbox["enableWeakerNestedSandbox"] = True
        claude_settings = {
            "permissions": {"blockReadsOutsideWorkingDirectories": True},
            "sandbox": sandbox,
        }

        cmd = [
            s.claude_bin,
            "--print",
            "--output-format", "stream-json",
            "--verbose",
            # Ignore ~/.claude and any project settings in the workspace; use only these.
            "--setting-sources", "",
            "--settings", json.dumps(claude_settings),
            # File edits inside the workspace are approved; anything else that would
            # need a prompt is denied, because there's no one to ask.
            "--permission-mode", "acceptEdits",
            "--append-system-prompt", SYSTEM_PROMPT_APPEND,
            f"--max-turns={s.max_turns}",
        ]
        if s.allowed_tools:
            cmd.append(f"--allowedTools={','.join(s.allowed_tools)}")
        if s.model:
            cmd.append(f"--model={s.model}")
        if resume_session:
            cmd.append(f"--resume={resume_session}")
        return cmd

    async def _run(self, task: Task, resume_session: str | None) -> None:
        try:
            async with self._sem:
                if task.id in self._cancel_requested:
                    raise asyncio.CancelledError
                task.status = TaskStatus.running
                task.started_at = utcnow()
                self.store.save(task)
                await asyncio.wait_for(
                    self._drive(task, resume_session), self.settings.task_timeout_seconds
                )
        except asyncio.CancelledError:
            self._finish(task, TaskStatus.cancelled, "Cancelled.")
        except asyncio.TimeoutError:  # an alias of TimeoutError on 3.11+
            self._finish(
                task, TaskStatus.failed, f"Timed out after {self.settings.task_timeout_seconds} seconds."
            )
        except FileNotFoundError:
            self._finish(
                task, TaskStatus.failed,
                f"Claude Code CLI not found at '{self.settings.claude_bin}'. Install Claude Code or set CLAUDE_BIN.",
            )
        except Exception as e:  # noqa: BLE001 - report anything else on the task
            log.exception("Task %s crashed", task.id)
            self._finish(task, TaskStatus.failed, f"Internal error: {type(e).__name__}: {e}")
        finally:
            proc = self._procs.pop(task.id, None)
            if proc is not None and proc.returncode is None:
                _signal_group(proc, signal.SIGKILL)
            if not task.finished:
                self._finish(task, TaskStatus.failed, "The run ended without a result.")
            self._cancel_requested.discard(task.id)
            done = self._done.pop(task.id, None)
            if done is not None:
                done.set()

    async def _drive(self, task: Task, resume_session: str | None) -> None:
        workspace_dir = self.settings.workspaces_dir / task.workspace
        workspace_dir.mkdir(parents=True, exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            *self._command(resume_session),
            cwd=str(workspace_dir),
            env=self._env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STDOUT_LINE_LIMIT,
            start_new_session=True,  # its own process group, so cancel stops its children too
        )
        self._procs[task.id] = proc

        stderr_tail: deque[str] = deque(maxlen=20)

        async def read_stderr() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                line = raw.decode(errors="replace").rstrip()
                if line:
                    stderr_tail.append(line)
                    log.debug("[claude %s] %s", task.id, line)

        stderr_reader = asyncio.create_task(read_stderr())

        # The prompt goes in on stdin, so no prompt text ends up in the process list.
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(task.prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()

        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                log.debug("[claude %s] non-JSON output: %s", task.id, line)
                continue
            if isinstance(message, dict):
                self._handle(task, message)

        code = await proc.wait()
        await stderr_reader
        if not task.finished:
            if task.id in self._cancel_requested:
                self._finish(task, TaskStatus.cancelled, "Cancelled.")
            else:
                detail = "\n".join(stderr_tail) or "no output"
                self._finish(task, TaskStatus.failed, f"Claude Code exited with code {code}: {_clip(detail, 1500)}")

    def _handle(self, task: Task, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "system" and message.get("subtype") == "init":
            if message.get("session_id"):
                task.session_id = message["session_id"]
            self._event(task, "system", f"Session started (model: {message.get('model', 'default')})")
        elif kind == "assistant":
            body = message.get("message") or {}
            if message.get("error"):
                self._event(task, "error", f"API error: {message['error']}", is_error=True)
            for block in body.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and str(block.get("text", "")).strip():
                    self._event(task, "text", block["text"])
                elif block.get("type") == "tool_use":
                    self._event(task, "tool_use", _describe_tool_use(block))
        elif kind == "user":
            content = (message.get("message") or {}).get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        self._event(
                            task, "tool_result", _tool_result_text(block), is_error=bool(block.get("is_error"))
                        )
        elif kind == "result":
            task.session_id = message.get("session_id") or task.session_id
            task.result = message.get("result")
            task.num_turns = message.get("num_turns")
            task.duration_ms = message.get("duration_ms")
            if task.id in self._cancel_requested:
                self._finish(task, TaskStatus.cancelled, "Cancelled.")
            elif message.get("is_error"):
                errors = message.get("errors") or []
                detail = "; ".join(str(e) for e in errors) or task.result or message.get("subtype", "error")
                self._finish(task, TaskStatus.failed, f"Claude stopped: {_clip(str(detail), 1000)}")
            else:
                self._finish(task, TaskStatus.succeeded)
