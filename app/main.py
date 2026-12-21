"""FastAPI app: send tasks to Claude Code running in its Bash sandbox, and check on them."""

from __future__ import annotations

import logging
import os
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import load_settings
from .models import WORKSPACE_PATTERN, Task, TaskCreate, TaskReply, TaskSummary, WorkspaceFile
from .runner import TaskRunner
from .store import TaskStore

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

MAX_LISTED_FILES = 2000


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    store = TaskStore(settings.data_dir)
    runner = TaskRunner(settings, store)
    app.state.settings = settings
    app.state.store = store
    app.state.runner = runner
    log = logging.getLogger(__name__)
    login = await runner.login_status()
    if login.get("loggedIn"):
        log.info("Claude Code is signed in (%s).", login.get("authMethod"))
    else:
        log.warning(
            "Claude Code is NOT signed in, so tasks will fail. Run `claude auth login` "
            "(or set CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`). Details: %s",
            login,
        )
    log.info(
        "Ready. Claude Code at %s, model %s, workspaces in %s, sandbox network allowlist: %s",
        settings.claude_bin,
        settings.model or "(plan default)",
        settings.workspaces_dir,
        settings.allowed_domains or "(none)",
    )
    yield
    await runner.shutdown()


app = FastAPI(
    title="Sandbox Tasks API",
    version="0.1.0",
    description=(
        "Send a task to Claude Code, which works on it in a folder on this server with its "
        "Bash sandbox switched on, signed in with your Claude subscription. Tap **Authorize** "
        "and paste your SANDBOX_API_TOKEN to use the endpoints from this page."
    ),
    lifespan=lifespan,
)

_bearer = HTTPBearer(auto_error=False, description="The SANDBOX_API_TOKEN from the server's .env.local")


def require_token(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> None:
    expected: str = request.app.state.settings.api_token
    if credentials is None or not secrets.compare_digest(
        credentials.credentials.encode(), expected.encode()
    ):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Missing or wrong API token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


api = APIRouter(dependencies=[Depends(require_token)])


def _store(request: Request) -> TaskStore:
    return request.app.state.store


def _runner(request: Request) -> TaskRunner:
    return request.app.state.runner


def _get_task(request: Request, task_id: str) -> Task:
    task = _store(request).get(task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No task with that id.")
    return task


def _check_workspace_free(store: TaskStore, workspace: str) -> None:
    busy = store.active_in_workspace(workspace)
    if busy is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Task {busy.id} is still {busy.status.value} in workspace '{workspace}'. "
            "Wait for it to finish or cancel it.",
        )


def _workspace_dir(request: Request, name: str) -> Path:
    if not re.fullmatch(WORKSPACE_PATTERN, name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid workspace name.")
    root: Path = request.app.state.settings.workspaces_dir
    path = root / name
    if not path.is_dir():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No workspace with that name.")
    return path


WAIT_QUERY = Query(0, ge=0, le=120, description="Seconds to wait for the task to finish before replying.")


@app.get("/health", tags=["meta"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@api.get("/status", tags=["meta"])
async def claude_status(request: Request) -> dict:
    """Whether Claude Code on this server is signed in."""
    return await _runner(request).login_status()


@api.post("/tasks", status_code=status.HTTP_202_ACCEPTED, response_model=Task, tags=["tasks"])
async def create_task(body: TaskCreate, request: Request, wait: int = WAIT_QUERY) -> Task:
    """Start a task. With `?wait=60` the reply waits up to 60 s and usually carries the
    finished result; otherwise it returns at once and you poll `GET /tasks/{id}`."""
    store = _store(request)
    task_id = uuid.uuid4().hex[:12]
    workspace = body.workspace or task_id
    _check_workspace_free(store, workspace)
    task = Task(
        id=task_id,
        prompt=body.prompt,
        workspace=workspace,
        model=request.app.state.settings.model,
    )
    store.add(task)
    runner = _runner(request)
    runner.submit(task)
    await runner.wait(task.id, wait)
    return task


@api.get("/tasks", response_model=list[TaskSummary], tags=["tasks"])
async def list_tasks(request: Request, limit: int = Query(20, ge=1, le=200)) -> list[TaskSummary]:
    """Most recent tasks first."""
    return [TaskSummary.of(t) for t in _store(request).list(limit)]


@api.get("/tasks/{task_id}", response_model=Task, tags=["tasks"])
async def get_task(
    task_id: str,
    request: Request,
    wait: int = WAIT_QUERY,
    events: bool = Query(True, description="Include the step-by-step log."),
) -> Task:
    task = _get_task(request, task_id)
    if wait and not task.finished:
        await _runner(request).wait(task_id, wait)
    if events:
        return task
    return task.model_copy(update={"events": []})


@api.post(
    "/tasks/{task_id}/reply", status_code=status.HTTP_202_ACCEPTED, response_model=Task, tags=["tasks"]
)
async def reply_to_task(task_id: str, body: TaskReply, request: Request, wait: int = WAIT_QUERY) -> Task:
    """Send a follow-up. Claude continues the same conversation in the same workspace,
    as a new task linked to this one."""
    store = _store(request)
    parent = _get_task(request, task_id)
    if not parent.finished:
        raise HTTPException(status.HTTP_409_CONFLICT, "That task is still running.")
    if not parent.session_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "That task has no conversation to continue (it failed before starting). "
            "Start a new task with the same workspace instead.",
        )
    _check_workspace_free(store, parent.workspace)
    task = Task(
        id=uuid.uuid4().hex[:12],
        prompt=body.prompt,
        workspace=parent.workspace,
        parent_id=parent.id,
        model=request.app.state.settings.model,
    )
    store.add(task)
    runner = _runner(request)
    runner.submit(task, resume_session=parent.session_id)
    await runner.wait(task.id, wait)
    return task


@api.post("/tasks/{task_id}/cancel", response_model=Task, tags=["tasks"])
async def cancel_task(task_id: str, request: Request) -> Task:
    task = _get_task(request, task_id)
    if task.finished:
        raise HTTPException(status.HTTP_409_CONFLICT, f"That task already {task.status.value}.")
    await _runner(request).cancel(task)
    return task


@api.get("/workspaces", response_model=list[str], tags=["files"])
async def list_workspaces(request: Request) -> list[str]:
    root: Path = request.app.state.settings.workspaces_dir
    return sorted(p.name for p in root.iterdir() if p.is_dir())


@api.get("/workspaces/{name}/files", response_model=list[WorkspaceFile], tags=["files"])
async def list_files(name: str, request: Request) -> list[WorkspaceFile]:
    root = _workspace_dir(request, name)
    files: list[WorkspaceFile] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in {".git", "node_modules", ".venv", "__pycache__"})
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.is_symlink():
                continue
            stat = path.stat()
            files.append(
                WorkspaceFile(
                    path=path.relative_to(root).as_posix(),
                    size=stat.st_size,
                    modified=datetime.fromtimestamp(stat.st_mtime, timezone.utc),
                )
            )
            if len(files) >= MAX_LISTED_FILES:
                return files
    return files


@api.get("/workspaces/{name}/files/{file_path:path}", tags=["files"])
async def download_file(name: str, file_path: str, request: Request) -> FileResponse:
    root = _workspace_dir(request, name).resolve()
    target = (root / file_path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such file in that workspace.")
    return FileResponse(target, filename=target.name)


app.include_router(api)
