"""Settings, read from environment variables (and a .env file next to the app)."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"  # defaults and placeholders, committed to git
LOCAL_ENV_FILE = BASE_DIR / ".env.local"  # your real secrets, not committed
# Neither file overrides variables already set in the environment, so loading
# .env.local first makes its values win over the placeholders in .env.
load_dotenv(LOCAL_ENV_FILE)
load_dotenv(ENV_FILE)

MIN_TOKEN_LENGTH = 24


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _str(name)
    return int(raw) if raw else default


def _bool(name: str, default: bool = False) -> bool:
    raw = _str(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _list(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _path(name: str, default: Path) -> Path:
    raw = _str(name)
    path = Path(raw).expanduser() if raw else default
    if not path.is_absolute():
        path = BASE_DIR / path
    return path.resolve()


@dataclass(frozen=True)
class Settings:
    api_token: str
    claude_bin: str
    model: str | None
    max_concurrent_tasks: int
    max_turns: int
    task_timeout_seconds: int
    allowed_domains: list[str]
    allowed_tools: list[str]
    data_dir: Path
    workspaces_dir: Path
    weaker_nested_sandbox: bool


def load_settings() -> Settings:
    token = _str("SANDBOX_API_TOKEN")
    if len(token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(
            f"SANDBOX_API_TOKEN must be set in .env.local to a random string of at least "
            f"{MIN_TOKEN_LENGTH} characters (./run.sh creates one for you). Or generate one with:\n"
            '  python3 -c "import secrets; print(secrets.token_urlsafe(32))"'
        )

    claude_bin = _str("CLAUDE_BIN") or shutil.which("claude") or "claude"

    data_dir = _path("DATA_DIR", BASE_DIR / "data")
    workspaces_dir = _path("WORKSPACES_DIR", BASE_DIR / "workspaces")
    data_dir.mkdir(parents=True, exist_ok=True)
    workspaces_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        api_token=token,
        claude_bin=claude_bin,
        # Empty means Claude Code's default model for your plan.
        model=_str("MODEL") or None,
        max_concurrent_tasks=max(1, _int("MAX_CONCURRENT_TASKS", 1)),
        max_turns=max(1, _int("MAX_TURNS", 50)),
        task_timeout_seconds=max(30, _int("TASK_TIMEOUT_SECONDS", 1800)),
        allowed_domains=_list("SANDBOX_ALLOWED_DOMAINS"),
        allowed_tools=_list("ALLOWED_TOOLS", "WebSearch"),
        data_dir=data_dir,
        workspaces_dir=workspaces_dir,
        weaker_nested_sandbox=_bool("SANDBOX_WEAKER_NESTED"),
    )
