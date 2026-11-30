from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse

from emulibrary.api.common import ctx, ok, require_api
from emulibrary.api.models import InstallBody
from emulibrary.core.errors import EmuError
from emulibrary.core.installs import resolve_plan

router = APIRouter(prefix="/v1", tags=["installs"], dependencies=[Depends(require_api)])


@router.get("/installs")
def list_installs(request: Request, emulator: str | None = None,
                  state: str | None = None, limit: int = 50) -> dict[str, Any]:
    context = ctx(request)
    if limit < 1 or limit > 200:
        raise EmuError("LIMIT_INVALID", "limit must be between 1 and 200", http_status=400)
    result = context.jobs.list(emulator=emulator, state=state, limit=limit)
    return ok(result, context=context)


@router.post("/installs")
def start_install(request: Request, body: InstallBody):
    context = ctx(request)
    context.guard_writable()
    emulator = context.catalog.find_emulator(body.emulator)
    if not emulator:
        raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator '{body.emulator}'", http_status=404)
    env = context.env()
    allow_sudo = context.settings.allow_sudo if body.allow_sudo is None else body.allow_sudo
    plan = resolve_plan(
        context.catalog, emulator, env,
        method_id=body.method, scope=body.scope, allow_sudo=allow_sudo,
    )
    job = context.jobs.create(
        emulator, plan, env, dry_run=body.dry_run,
        on_success=lambda _job: context.refresh(),
    )
    if job["state"] in {"queued", "running"}:
        status_code = 202
        code = "INSTALL_QUEUED"
        message = "Installation job created."
    elif job["state"] == "failed":
        status_code = 409
        code = (job.get("error") or {}).get("code", "INSTALL_NOT_APPLICABLE")
        message = (job.get("error") or {}).get("message", "Installation is not applicable.")
    elif job["state"] == "succeeded":
        status_code = 200
        code = "ALREADY_INSTALLED"
        message = "The emulator is already installed; no changes were made."
    else:
        status_code = 200
        code = "INSTALL_PLANNED"
        message = "Dry run: no changes were made."
    payload = ok({
        "job": job,
        "plan": plan.to_dict(),
    }, code=code, message=message, context=context, env=env)
    return JSONResponse(status_code=status_code, content=payload,
                        headers={"Location": f"/v1/installs/{job['id']}"})


@router.get("/installs/{job_id}")
def install_detail(request: Request, job_id: str) -> dict[str, Any]:
    context = ctx(request)
    job = context.jobs.get(job_id)
    return ok(job.to_dict(), context=context)


@router.post("/installs/{job_id}/cancel")
def cancel_install(request: Request, job_id: str) -> dict[str, Any]:
    context = ctx(request)
    context.guard_writable()
    job = context.jobs.cancel(job_id)
    return ok(job, code="INSTALL_CANCELLING", message="Cancellation requested.", context=context)


@router.get("/installs/{job_id}/log")
def install_log(request: Request, job_id: str):
    context = ctx(request)
    context.jobs.get(job_id)
    path = context.settings.state_dir / "jobs" / f"{job_id}.log"
    if not path.is_file():
        raise EmuError("JOB_LOG_NOT_FOUND", "this job has no log file yet", http_status=404)
    return FileResponse(path=str(path), media_type="application/x-ndjson",
                        filename=f"{job_id}.ndjson")
