"""FastAPI web application for workflow management."""
from __future__ import annotations
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncio
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..bot.engine import execute_workflow
from ..bot.prompts import build_runtime_context, compose_prompt, load_engine_system_prompt
from ..bot.reminder_db import (
    Reminder,
    ReminderEvent,
    complete_reminder,
    create_reminder,
    delete_reminder,
    list_reminder_events,
    list_reminders,
    update_reminder,
)
from ..bot.scheduler import FinanceScheduler, parse_cron
from ..bot.schedule_db import (
    ScheduledJob,
    create_job,
    delete_job,
    get_job,
    list_jobs,
    normalize_input_json,
    parse_input_json,
    update_job,
)
from ..bot.workflow_db import (
    WorkflowEdge,
    WorkflowNode,
    delete_edge,
    delete_node,
    detect_node_hooks,
    get_node,
    list_nodes,
    load_workflow_graph,
    resolve_node_path,
    upsert_edge,
    upsert_node,
)
from ..bot.workflow_trace_db import (
    WorkflowNodeLog,
    WorkflowRunLog,
    get_run as get_trace_run,
    list_node_logs,
    list_runs as list_trace_runs,
)

_THIS_DIR = Path(__file__).resolve().parent
_DEBUG_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="debug_chat")
_TEMPLATES_DIR = _THIS_DIR / "templates"
_STATIC_DIR = _THIS_DIR / "static"
_REPO_ROOT = _THIS_DIR.parents[1]


def create_app(
    workflow_db_path: Path,
    schedule_db_path: Path,
    trace_db_path: Path | None = None,
    scheduler: FinanceScheduler | None = None,
) -> FastAPI:
    app = FastAPI(title="personal_agent workflow", docs_url="/docs")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")
    workflow_trace_db_path = trace_db_path or schedule_db_path.with_name("workflow_trace.sqlite3")

    @app.middleware("http")
    async def protect_local_ui(request: Request, call_next):  # type: ignore[unused-ignore]
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            expected_origin = f"{request.url.scheme}://{request.url.netloc}"
            fetch_site = request.headers.get("sec-fetch-site")
            if (
                (origin is not None and origin != expected_origin)
                or fetch_site in {"same-site", "cross-site"}
            ):
                return JSONResponse({"detail": "Cross-origin request rejected"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return HTMLResponse((_TEMPLATES_DIR / "index.html").read_text(encoding="utf-8"))

    @app.get("/api/workflow")
    async def get_workflow() -> JSONResponse:
        graph = load_workflow_graph(workflow_db_path)
        return JSONResponse(
            {
                "nodes": [_node_to_dict(node) for node in graph.nodes],
                "edges": [
                    {
                        "id": edge.id,
                        "from_node_id": edge.from_node_id,
                        "to_node_id": edge.to_node_id,
                    }
                    for edge in graph.edges
                ],
            }
        )

    @app.get("/api/nodes")
    async def get_nodes() -> JSONResponse:
        return JSONResponse([_node_to_dict(node) for node in list_nodes(workflow_db_path)])

    @app.get("/api/nodes/{node_id}")
    async def get_node_endpoint(node_id: str) -> JSONResponse:
        node = get_node(workflow_db_path, node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"node '{node_id}' not found")
        return JSONResponse(_node_to_dict(node))

    @app.put("/api/nodes/{node_id}")
    async def upsert_node_endpoint(node_id: str, body: dict[str, Any]) -> JSONResponse:
        existing = get_node(workflow_db_path, node_id)
        if existing is None:
            existing = WorkflowNode(
                id=node_id,
                name=node_id,
                description="",
                model_name=None,
                start_node=False,
                enabled=True,
                executor_path="",
                pre_hook_path=None,
                post_hook_path=None,
                node_prompt_path=None,
                use_prev_output=True,
                timeout_seconds=600,
            )

        try:
            node = WorkflowNode(
                id=node_id,
                name=str(body.get("name", existing.name)),
                description=str(body.get("description", existing.description)),
                model_name=_nullable_str(body.get("model_name", existing.model_name)),
                start_node=bool(body.get("start_node", existing.start_node)),
                enabled=bool(body.get("enabled", existing.enabled)),
                executor_path=str(body.get("executor_path", existing.executor_path)),
                pre_hook_path=_nullable_str(body.get("pre_hook_path", existing.pre_hook_path)),
                post_hook_path=_nullable_str(body.get("post_hook_path", existing.post_hook_path)),
                node_prompt_path=_nullable_str(body.get("node_prompt_path", existing.node_prompt_path)),
                use_prev_output=bool(body.get("use_prev_output", existing.use_prev_output)),
                timeout_seconds=int(body.get("timeout_seconds", existing.timeout_seconds)),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        for field in ("executor_path", "pre_hook_path", "post_hook_path", "node_prompt_path"):
            value = getattr(node, field)
            if value and resolve_node_path(_REPO_ROOT, value) is None:
                raise HTTPException(status_code=422, detail=f"{field} must resolve inside nodes/")

        upsert_node(workflow_db_path, node)
        return JSONResponse({"status": "ok", "id": node_id})

    @app.delete("/api/nodes/{node_id}")
    async def delete_node_endpoint(node_id: str) -> JSONResponse:
        delete_node(workflow_db_path, node_id)
        return JSONResponse({"status": "ok"})

    @app.post("/api/workflow/edges")
    async def add_edge_endpoint(body: dict[str, Any]) -> JSONResponse:
        try:
            edge = WorkflowEdge(
                id=0,
                from_node_id=str(body["from_node_id"]),
                to_node_id=str(body["to_node_id"]),
            )
        except KeyError as exc:
            raise HTTPException(status_code=422, detail=f"missing field: {exc}")
        saved = upsert_edge(workflow_db_path, edge)
        return JSONResponse({"status": "ok", "id": saved.id})

    @app.delete("/api/workflow/edges/{edge_id}")
    async def delete_edge_endpoint(edge_id: int) -> JSONResponse:
        delete_edge(workflow_db_path, edge_id)
        return JSONResponse({"status": "ok"})

    @app.get("/api/schedule/jobs")
    async def list_jobs_endpoint() -> JSONResponse:
        return JSONResponse([_job_to_dict(job) for job in list_jobs(schedule_db_path)])

    @app.post("/api/schedule/jobs")
    async def create_job_endpoint(body: dict[str, Any]) -> JSONResponse:
        try:
            start_node_id = str(body["start_node_id"]).strip()
            _validate_schedule_start_node(workflow_db_path, start_node_id)
            cron_expr = str(body["cron_expr"])
            parse_cron(cron_expr)
            job = create_job(
                schedule_db_path,
                name=str(body["name"]),
                cron_expr=cron_expr,
                start_node_id=start_node_id,
                input_json=_input_json_from_body(body),
                channel_id=str(body.get("channel_id", "")),
                run_once=bool(body.get("run_once", False)),
                notify_before_run=bool(body.get("notify_before_run", True)),
            )
        except KeyError as exc:
            raise HTTPException(status_code=422, detail=f"missing field: {exc}")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return JSONResponse(_job_to_dict(job), status_code=201)

    @app.put("/api/schedule/jobs/{job_id}")
    async def update_job_endpoint(job_id: int, body: dict[str, Any]) -> JSONResponse:
        try:
            start_node_id = str(body["start_node_id"]).strip() if "start_node_id" in body else None
            if start_node_id is not None:
                _validate_schedule_start_node(workflow_db_path, start_node_id)
            cron_expr = str(body["cron_expr"]) if "cron_expr" in body else None
            if cron_expr is not None:
                parse_cron(cron_expr)
            job = update_job(
                schedule_db_path,
                job_id,
                name=str(body["name"]) if "name" in body else None,
                cron_expr=cron_expr,
                start_node_id=start_node_id,
                input_json=_input_json_from_body(body) if ("input_json" in body or "message" in body or "args" in body) else None,
                channel_id=str(body["channel_id"]) if "channel_id" in body else None,
                enabled=bool(body["enabled"]) if "enabled" in body else None,
                run_once=bool(body["run_once"]) if "run_once" in body else None,
                notify_before_run=bool(body["notify_before_run"]) if "notify_before_run" in body else None,
            )
        except RuntimeError as exc:
            detail = str(exc)
            status_code = 404 if "not found" in detail else 400
            raise HTTPException(status_code=status_code, detail=detail)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return JSONResponse(_job_to_dict(job))

    @app.delete("/api/schedule/jobs/{job_id}")
    async def delete_job_endpoint(job_id: int) -> JSONResponse:
        try:
            delete_job(schedule_db_path, job_id)
        except RuntimeError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return JSONResponse({"status": "ok"})

    @app.post("/api/schedule/jobs/{job_id}/run")
    async def run_job_endpoint(job_id: int) -> JSONResponse:
        if scheduler is None:
            raise HTTPException(status_code=503, detail="scheduler is not available")
        try:
            await scheduler.run_job_now(job_id)
            try:
                job = get_job(schedule_db_path, job_id)
            except RuntimeError:
                return JSONResponse({"status": "deleted", "id": job_id})
        except RuntimeError as exc:
            detail = str(exc)
            status_code = 409 if "already running" in detail else 404
            raise HTTPException(status_code=status_code, detail=detail)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        return JSONResponse(_job_to_dict(job))

    @app.get("/api/reminders")
    async def list_reminders_endpoint() -> JSONResponse:
        return JSONResponse([_reminder_to_dict(reminder) for reminder in list_reminders(schedule_db_path)])

    @app.post("/api/reminders")
    async def create_reminder_endpoint(body: dict[str, Any]) -> JSONResponse:
        try:
            reminder = create_reminder(
                schedule_db_path,
                name=str(body["name"]),
                message=str(body["message"]),
                channel_id=str(body["channel_id"]),
                cadence=str(body["cadence"]),
                interval_n=int(body["interval_n"]),
                next_trigger_at=str(body["next_trigger_at"]),
                enabled=bool(body.get("enabled", True)),
            )
        except KeyError as exc:
            raise HTTPException(status_code=422, detail=f"missing field: {exc}")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return JSONResponse(_reminder_to_dict(reminder), status_code=201)

    @app.put("/api/reminders/{reminder_id}")
    async def update_reminder_endpoint(reminder_id: int, body: dict[str, Any]) -> JSONResponse:
        try:
            reminder = update_reminder(
                schedule_db_path,
                reminder_id,
                name=str(body["name"]) if "name" in body else None,
                message=str(body["message"]) if "message" in body else None,
                channel_id=str(body["channel_id"]) if "channel_id" in body else None,
                cadence=str(body["cadence"]) if "cadence" in body else None,
                interval_n=int(body["interval_n"]) if "interval_n" in body else None,
                next_trigger_at=str(body["next_trigger_at"]) if "next_trigger_at" in body else None,
                enabled=bool(body["enabled"]) if "enabled" in body else None,
            )
        except RuntimeError as exc:
            detail = str(exc)
            status_code = 404 if "not found" in detail else 400
            raise HTTPException(status_code=status_code, detail=detail)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return JSONResponse(_reminder_to_dict(reminder))

    @app.delete("/api/reminders/{reminder_id}")
    async def delete_reminder_endpoint(reminder_id: int) -> JSONResponse:
        try:
            delete_reminder(schedule_db_path, reminder_id)
        except RuntimeError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return JSONResponse({"status": "ok"})

    @app.get("/api/reminders/{reminder_id}/events")
    async def reminder_events_endpoint(reminder_id: int, limit: int = 100) -> JSONResponse:
        try:
            events = list_reminder_events(schedule_db_path, reminder_id, limit=limit)
        except RuntimeError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return JSONResponse([_reminder_event_to_dict(event) for event in events])

    @app.post("/api/reminders/{reminder_id}/done")
    async def complete_reminder_endpoint(reminder_id: int) -> JSONResponse:
        try:
            completion = complete_reminder(
                schedule_db_path,
                reminder_id,
                completed_at=datetime.now(),
                user_id="web",
            )
        except RuntimeError as exc:
            detail = str(exc)
            status_code = 404 if "not found" in detail else 400
            raise HTTPException(status_code=status_code, detail=detail)
        return JSONResponse(
            {
                "status": completion.status,
                "reminder": _reminder_to_dict(completion.reminder),
            }
        )

    @app.post("/api/prompt-preview")
    async def prompt_preview_endpoint(body: dict[str, Any]) -> JSONResponse:
        path_str = _nullable_str(body.get("path"))
        return JSONResponse({
            "path": path_str,
            "content": _safe_prompt_preview(path_str),
        })

    @app.get("/api/engine-prompt")
    async def engine_prompt_endpoint() -> JSONResponse:
        return JSONResponse({
            "path": "src/bot/engine_system_prompt.md",
            "content": _safe_engine_prompt(),
        })

    @app.post("/api/debug/chat")
    async def debug_chat_endpoint(body: dict[str, Any]) -> JSONResponse:
        message = str(body.get("message", "")).strip()
        if not message:
            raise HTTPException(status_code=422, detail="message is required")
        loop = asyncio.get_event_loop()
        node_trace: list[str] = []
        try:
            reply = await loop.run_in_executor(
                _DEBUG_EXECUTOR,
                lambda: execute_workflow(message, workflow_db_path, _REPO_ROOT, node_trace=node_trace),
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        return JSONResponse({"reply": reply, "node_trace": node_trace})

    @app.get("/api/traces/runs")
    async def trace_runs_endpoint(limit: int = 100) -> JSONResponse:
        bounded_limit = max(1, min(int(limit), 500))
        return JSONResponse([_trace_run_to_dict(run) for run in list_trace_runs(workflow_trace_db_path, limit=bounded_limit)])

    @app.get("/api/traces/runs/{run_id}")
    async def trace_run_endpoint(run_id: int) -> JSONResponse:
        run = get_trace_run(workflow_trace_db_path, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"trace run {run_id} not found")
        return JSONResponse({
            "run": _trace_run_to_dict(run),
            "nodes": [_trace_node_to_dict(node) for node in list_node_logs(workflow_trace_db_path, run_id)],
        })

    @app.post("/api/node-details-preview")
    async def node_details_preview_endpoint(body: dict[str, Any]) -> JSONResponse:
        node = WorkflowNode(
            id=str(body.get("id", "")),
            name=str(body.get("name", "")),
            description=str(body.get("description", "")),
            model_name=_nullable_str(body.get("model_name")),
            start_node=bool(body.get("start_node", False)),
            enabled=bool(body.get("enabled", True)),
            executor_path=str(body.get("executor_path", "")),
            pre_hook_path=_nullable_str(body.get("pre_hook_path")),
            post_hook_path=_nullable_str(body.get("post_hook_path")),
            node_prompt_path=_nullable_str(body.get("node_prompt_path")),
            use_prev_output=bool(body.get("use_prev_output", True)),
            timeout_seconds=int(body.get("timeout_seconds", 600)),
        )
        hook_info = detect_node_hooks(node, _REPO_ROOT)
        resolved_tools = _resolve_node_tools(node, workflow_db_path)
        reachable_nodes_json = _build_reachable_nodes_preview(node, workflow_db_path)
        return JSONResponse({
            "engine_prompt_path": "src/bot/engine_system_prompt.md",
            "engine_prompt": _safe_engine_prompt(),
            "node_prompt_path": node.node_prompt_path,
            "node_prompt": _safe_prompt_preview(node.node_prompt_path),
            "run_output_preview": _build_run_output_preview(node),
            "preview_prompt": _build_preview_prompt(node, reachable_nodes_json),
            "resolved_tools": resolved_tools,
            "execution_code": {
                "pre_hook": _read_code_file(hook_info.get("effective_pre_hook_path")),
                "run": _read_code_file(hook_info.get("effective_executor_path")),
                "post_hook": _read_code_file(hook_info.get("effective_post_hook_path")),
            },
        })

    return app


def _job_to_dict(job: ScheduledJob) -> dict[str, Any]:
    input_payload = parse_input_json(job.input_json)
    return {
        "id": job.id,
        "name": job.name,
        "cron_expr": job.cron_expr,
        "start_node_id": job.start_node_id,
        "input_json": job.input_json,
        "input": input_payload,
        "channel_id": job.channel_id,
        "enabled": job.enabled,
        "run_once": job.run_once,
        "notify_before_run": job.notify_before_run,
        "last_run_at": job.last_run_at,
        "last_status": job.last_status,
        "last_message": job.last_message,
    }


def _reminder_to_dict(reminder: Reminder) -> dict[str, Any]:
    return {
        "id": reminder.id,
        "name": reminder.name,
        "message": reminder.message,
        "channel_id": reminder.channel_id,
        "cadence": reminder.cadence,
        "interval_n": reminder.interval_n,
        "next_trigger_at": reminder.next_trigger_at,
        "cycle_due_at": reminder.cycle_due_at,
        "enabled": reminder.enabled,
        "last_reminded_at": reminder.last_reminded_at,
        "last_done_at": reminder.last_done_at,
        "created_at": reminder.created_at,
        "updated_at": reminder.updated_at,
    }


def _reminder_event_to_dict(event: ReminderEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "reminder_id": event.reminder_id,
        "event_type": event.event_type,
        "cycle_due_at": event.cycle_due_at,
        "occurred_at": event.occurred_at,
        "discord_message_id": event.discord_message_id,
        "channel_id": event.channel_id,
        "user_id": event.user_id,
    }


def _input_json_from_body(body: dict[str, Any]) -> str:
    if "input_json" in body:
        raw_input = body["input_json"]
        return normalize_input_json(raw_input if isinstance(raw_input, dict) else str(raw_input))
    payload = {
        "message": str(body.get("message", "")),
        "args": body.get("args", {}),
        "metadata": body.get("metadata", {}),
    }
    return normalize_input_json(payload)


def _validate_schedule_start_node(workflow_db_path: Path, start_node_id: str) -> None:
    if not start_node_id:
        raise HTTPException(status_code=422, detail="start_node_id is required")
    node = get_node(workflow_db_path, start_node_id)
    if node is None:
        raise HTTPException(status_code=422, detail=f"start node '{start_node_id}' not found")
    if not node.enabled:
        raise HTTPException(status_code=422, detail=f"start node '{start_node_id}' is disabled")


def _trace_run_to_dict(run: WorkflowRunLog) -> dict[str, Any]:
    return {
        "id": run.id,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "status": run.status,
        "start_node_id": run.start_node_id,
        "trigger": run.trigger,
        "channel_id": run.channel_id,
        "message": run.message,
        "error": run.error,
        "node_count": run.node_count,
    }


def _trace_node_to_dict(node: WorkflowNodeLog) -> dict[str, Any]:
    return {
        "id": node.id,
        "run_id": node.run_id,
        "seq": node.seq,
        "node_id": node.node_id,
        "status": node.status,
        "started_at": node.started_at,
        "finished_at": node.finished_at,
        "input": _parse_trace_json(node.input_json),
        "output": _parse_trace_json(node.output_json),
        "input_json": node.input_json,
        "output_json": node.output_json,
        "error": node.error,
    }


def _parse_trace_json(raw_json: str) -> Any:
    try:
        return json.loads(raw_json)
    except json.JSONDecodeError:
        return raw_json


def _nullable_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _node_to_dict(node: WorkflowNode) -> dict[str, Any]:
    hook_info = detect_node_hooks(node, _REPO_ROOT)
    return {
        "id": node.id,
        "name": node.name,
        "description": node.description,
        "model_name": node.model_name,
        "start_node": node.start_node,
        "enabled": node.enabled,
        "executor_path": node.executor_path,
        "pre_hook_path": node.pre_hook_path,
        "post_hook_path": node.post_hook_path,
        "node_prompt_path": node.node_prompt_path,
        "node_prompt_preview": _safe_prompt_preview(node.node_prompt_path),
        "use_prev_output": node.use_prev_output,
        "timeout_seconds": node.timeout_seconds,
        "hooks": hook_info,
    }


def _safe_prompt_preview(path_str: str | None) -> str:
    if not path_str:
        return ""
    path = resolve_node_path(_REPO_ROOT, path_str)
    if path is None:
        return "[prompt load error] path must resolve inside nodes/"
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        pass
    return "[prompt load error] prompt is missing or unreadable"


def _safe_engine_prompt() -> str:
    try:
        return load_engine_system_prompt()
    except RuntimeError as exc:
        return f"[engine prompt load error] {exc}"


def _build_preview_prompt(node: WorkflowNode, reachable_nodes_json: str) -> str:
    engine_prompt = _safe_engine_prompt().strip()
    node_prompt = _safe_prompt_preview(node.node_prompt_path).strip()
    if not _node_uses_llm(node):
        return "(this node does not call LLM; stdout is returned directly unless another node consumes it)"
    next_nodes = json.loads(reachable_nodes_json) if reachable_nodes_json.strip() else []
    task_prompt = _safe_finance_report_task_prompt() if (node.executor_path or "").strip() == "nodes/finance-report/run.py" else ""
    runtime_context = build_runtime_context(
        previous_input="{PREVIOUS_INPUT}" if node.use_prev_output else "",
        run_output="{RUN_OUTPUT}",
        next_nodes=next_nodes,
        recent_context="{recent_context}" if (node.executor_path or "").strip() == "nodes/intent-router/run.py" else "",
        user_message="{user_message}",
        task_prompt=task_prompt,
    )
    return compose_prompt(engine_prompt, node_prompt, runtime_context)


def _build_run_output_preview(node: WorkflowNode) -> str:
    return "{RUN_OUTPUT}"


def _read_code_file(path_str: str | bool | None) -> str:
    if not isinstance(path_str, str) or not path_str:
        return "(none)"
    path = resolve_node_path(_REPO_ROOT, path_str)
    if path is None:
        return "(path must resolve inside nodes/)"
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "(unreadable)"
    return f"(missing) {path_str}"


def _resolve_node_tools(node: WorkflowNode, workflow_db_path: Path) -> list[str]:
    graph = load_workflow_graph(workflow_db_path)
    candidates = graph.candidate_targets(node.id)
    if not any(candidate.enabled for candidate in candidates):
        return []
    resolved: list[str] = []
    for candidate in candidates:
        label = candidate.name or candidate.id
        description = candidate.description or ""
        text = f"{candidate.id}: {label}"
        if description:
            text += f" — {description}"
        resolved.append(text)
    return resolved


def _build_reachable_nodes_preview(node: WorkflowNode, workflow_db_path: Path) -> str:
    graph = load_workflow_graph(workflow_db_path)
    candidates = [
        {
            "id": candidate.id,
            "name": candidate.name,
            "description": candidate.description or candidate.name,
        }
        for candidate in graph.candidate_targets(node.id)
        if candidate.enabled
    ]
    if not candidates:
        return "[]"
    return json_dumps_pretty(candidates)


def json_dumps_pretty(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _node_uses_llm(node: WorkflowNode) -> bool:
    return bool(node.model_name)


def _safe_finance_report_task_prompt() -> str:
    path = "nodes/finance-report/impl/prompt/finance_report_analysis.md"
    raw = _safe_prompt_preview(path).strip()
    if not raw or raw.startswith("[prompt load error]"):
        return raw
    try:
        return raw.format(
            transcript_path="{transcript_path}",
            note_date="{note_date}",
            note_path="{note_path}",
            source_title="{source_title}",
            source_author="{source_author}",
        )
    except (KeyError, ValueError):
        return raw
