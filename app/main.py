"""FastAPI application, API routes, and optional embedded health-check worker."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hmac
import logging
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from app import checker
from app.config import get_settings
from app.db import get_db, get_session_factory, init_db
from app.models import Check, CheckResult, now_utc
from app.schemas import (
    CheckCreate,
    CheckOut,
    CheckResultOut,
    CheckUpdate,
    DueCheckOut,
    WorkerResultsPayload,
    WorkerResultsResponse,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
RECENT_RESULTS_LIMIT = 30
WORKER_CONCURRENCY = 20


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _prune_check_history(db: Session, check_id: int, max_history: int) -> None:
    keep = max(0, max_history)
    stale_ids = db.scalars(
        select(CheckResult.id)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.checked_at.desc(), CheckResult.id.desc())
        .offset(keep)
    ).all()
    if stale_ids:
        db.execute(delete(CheckResult).where(CheckResult.id.in_(stale_ids)))


def _record_results(
    db: Session,
    items: list[dict],
    max_history: int,
    advance_next_run: bool = False,
) -> int:
    processed = 0
    touched_check_ids: set[int] = set()
    for item in items:
        check = db.get(Check, item["check_id"])
        if check is None:
            continue

        checked_at = _ensure_utc(item["checked_at"])
        error_text = item["error"][:500] if item["error"] else None
        result_row = CheckResult(
            check_id=check.id,
            is_up=item["is_up"],
            status_code=item["status_code"],
            latency_ms=item["latency_ms"],
            error=error_text,
            checked_at=checked_at,
        )
        db.add(result_row)

        check.last_status = "up" if item["is_up"] else "down"
        check.last_code = item["status_code"]
        check.last_latency_ms = item["latency_ms"]
        check.last_error = error_text
        check.last_checked_at = checked_at
        if advance_next_run:
            check.next_run_at = now_utc() + timedelta(seconds=check.interval_seconds)

        touched_check_ids.add(check.id)
        processed += 1

    db.flush()
    for check_id in touched_check_ids:
        _prune_check_history(db, check_id, max_history)
    db.commit()
    return processed


def _claim_due_checks(db: Session, limit: int) -> list[DueCheckOut]:
    now = now_utc()
    stmt = (
        select(Check)
        .where(Check.is_active.is_(True), Check.next_run_at <= now)
        .order_by(Check.next_run_at.asc(), Check.id.asc())
        .limit(limit)
    )
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True)

    checks = db.scalars(stmt).all()
    due_items: list[DueCheckOut] = []
    for check in checks:
        check.next_run_at = now + timedelta(seconds=check.interval_seconds)
        due_items.append(DueCheckOut.model_validate(check))
    db.commit()
    return due_items


def _build_checks_out(db: Session, checks: list[Check]) -> list[CheckOut]:
    if not checks:
        return []

    check_ids = [c.id for c in checks]
    stats_rows = db.execute(
        select(
            CheckResult.check_id,
            func.count(CheckResult.id),
            func.sum(case((CheckResult.is_up.is_(True), 1), else_=0)),
        )
        .where(CheckResult.check_id.in_(check_ids))
        .group_by(CheckResult.check_id)
    ).all()

    uptime_by_id: dict[int, float] = {}
    for check_id, total_count, up_count in stats_rows:
        if total_count and total_count > 0:
            uptime_by_id[check_id] = round(((up_count or 0) / total_count) * 100.0, 1)

    recent_by_id: dict[int, list[CheckResultOut]] = {cid: [] for cid in check_ids}
    if len(check_ids) == 1:
        rows = db.scalars(
            select(CheckResult)
            .where(CheckResult.check_id == check_ids[0])
            .order_by(CheckResult.checked_at.desc(), CheckResult.id.desc())
            .limit(RECENT_RESULTS_LIMIT)
        ).all()
        recent_by_id[check_ids[0]] = [CheckResultOut.model_validate(r) for r in rows]
    else:
        ranked_subq = (
            select(
                CheckResult.id.label("result_id"),
                func.row_number()
                .over(
                    partition_by=CheckResult.check_id,
                    order_by=(CheckResult.checked_at.desc(), CheckResult.id.desc()),
                )
                .label("rn"),
            )
            .where(CheckResult.check_id.in_(check_ids))
            .subquery()
        )
        rows = db.scalars(
            select(CheckResult)
            .join(ranked_subq, CheckResult.id == ranked_subq.c.result_id)
            .where(ranked_subq.c.rn <= RECENT_RESULTS_LIMIT)
            .order_by(
                CheckResult.check_id.asc(),
                CheckResult.checked_at.desc(),
                CheckResult.id.desc(),
            )
        ).all()
        for row in rows:
            recent_by_id[row.check_id].append(CheckResultOut.model_validate(row))

    output: list[CheckOut] = []
    for check in checks:
        check_out = CheckOut.model_validate(check)
        check_out.uptime_pct = uptime_by_id.get(check.id)
        check_out.recent_results = recent_by_id.get(check.id, [])
        output.append(check_out)
    return output


def _build_check_out(db: Session, check: Check) -> CheckOut:
    return _build_checks_out(db, [check])[0]


def _claim_due_sync(limit: int = 50) -> list[DueCheckOut]:
    factory = get_session_factory()
    with factory() as db:
        return _claim_due_checks(db, limit)


def _record_results_sync(items: list[dict], max_history: int) -> int:
    factory = get_session_factory()
    with factory() as db:
        return _record_results(db, items, max_history=max_history, advance_next_run=False)


async def _run_embedded_worker_loop() -> None:
    semaphore = asyncio.Semaphore(WORKER_CONCURRENCY)
    async with httpx.AsyncClient() as client:
        while True:
            settings = get_settings()
            try:
                due_checks = await asyncio.to_thread(_claim_due_sync, 50)
                if due_checks:

                    async def _ping_one(due: DueCheckOut) -> dict:
                        async with semaphore:
                            res = await checker.ping_target(
                                client,
                                url=due.url,
                                method=due.method,
                                timeout_seconds=due.timeout_seconds,
                                expected_status=due.expected_status,
                                allow_private=settings.allow_private_urls,
                            )
                            return {"check_id": due.id, **res}

                    results = await asyncio.gather(*(_ping_one(item) for item in due_checks))
                    await asyncio.to_thread(
                        _record_results_sync, results, settings.max_history_per_check
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Embedded worker iteration failed")

            await asyncio.sleep(settings.worker_poll_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    worker_task: asyncio.Task[None] | None = None
    if get_settings().run_embedded_worker:
        worker_task = asyncio.create_task(_run_embedded_worker_loop())
    try:
        yield
    finally:
        if worker_task is not None:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="Health Check MVP", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")


def _require_worker_key(
    x_worker_key: str | None = Header(default=None, alias="X-Worker-Key"),
) -> None:
    expected = get_settings().worker_api_key
    if not x_worker_key or not hmac.compare_digest(x_worker_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing worker API key",
        )


@app.get("/", include_in_schema=False)
def read_index():
    index_file = STATIC_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    return HTMLResponse(
        "<!doctype html><html><head><title>Health Check</title></head>"
        "<body><h1>Health Check API</h1><p>Frontend assets not found.</p></body></html>"
    )


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/checks", response_model=list[CheckOut])
def list_checks(db: Session = Depends(get_db)) -> list[CheckOut]:
    checks = db.scalars(select(Check).order_by(Check.id.desc())).all()
    return _build_checks_out(db, checks)


@app.post("/api/checks", response_model=CheckOut, status_code=status.HTTP_201_CREATED)
def create_check(payload: CheckCreate, db: Session = Depends(get_db)) -> CheckOut:
    settings = get_settings()
    try:
        validated_url = checker.validate_target_url(
            payload.url, allow_private=settings.allow_private_urls
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    check = Check(
        name=payload.name,
        url=validated_url,
        method=payload.method,
        interval_seconds=payload.interval_seconds,
        timeout_seconds=payload.timeout_seconds,
        expected_status=payload.expected_status,
        next_run_at=now_utc(),
    )
    db.add(check)
    db.commit()
    db.refresh(check)
    return _build_check_out(db, check)


@app.get("/api/checks/{check_id}", response_model=CheckOut)
def get_check(check_id: int, db: Session = Depends(get_db)) -> CheckOut:
    check = db.get(Check, check_id)
    if check is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
    return _build_check_out(db, check)


@app.patch("/api/checks/{check_id}", response_model=CheckOut)
def update_check(
    check_id: int, payload: CheckUpdate, db: Session = Depends(get_db)
) -> CheckOut:
    check = db.get(Check, check_id)
    if check is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")

    updates = payload.model_dump(exclude_unset=True)
    if "url" in updates and updates["url"] is not None:
        settings = get_settings()
        try:
            updates["url"] = checker.validate_target_url(
                updates["url"], allow_private=settings.allow_private_urls
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    was_active = check.is_active
    for key, value in updates.items():
        if value is not None:
            setattr(check, key, value)

    if not was_active and check.is_active:
        check.next_run_at = now_utc()

    db.commit()
    db.refresh(check)
    return _build_check_out(db, check)


@app.delete("/api/checks/{check_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_check(check_id: int, db: Session = Depends(get_db)) -> Response:
    check = db.get(Check, check_id)
    if check is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
    db.delete(check)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/checks/{check_id}/run", response_model=CheckOut)
async def run_check_now(check_id: int) -> CheckOut:
    settings = get_settings()
    factory = get_session_factory()
    with factory() as db:
        check = db.get(Check, check_id)
        if check is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Check not found"
            )
        target_url = check.url
        target_method = check.method
        timeout_seconds = check.timeout_seconds
        expected_status = check.expected_status

    async with httpx.AsyncClient() as client:
        result = await checker.ping_target(
            client,
            url=target_url,
            method=target_method,
            timeout_seconds=timeout_seconds,
            expected_status=expected_status,
            allow_private=settings.allow_private_urls,
        )

    with factory() as db:
        check = db.get(Check, check_id)
        if check is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Check not found"
            )
        _record_results(
            db,
            [{"check_id": check_id, **result}],
            max_history=settings.max_history_per_check,
            advance_next_run=True,
        )
        db.refresh(check)
        return _build_check_out(db, check)


@app.get("/api/checks/{check_id}/results", response_model=list[CheckResultOut])
def get_check_results(
    check_id: int,
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[CheckResultOut]:
    check = db.get(Check, check_id)
    if check is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Check not found")
    rows = db.scalars(
        select(CheckResult)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.checked_at.desc(), CheckResult.id.desc())
        .limit(limit)
    ).all()
    return [CheckResultOut.model_validate(r) for r in rows]


@app.get("/api/worker/due", response_model=list[DueCheckOut])
def worker_due(
    limit: int = Query(default=50, ge=1, le=500),
    _: None = Depends(_require_worker_key),
    db: Session = Depends(get_db),
) -> list[DueCheckOut]:
    return _claim_due_checks(db, limit)


@app.post("/api/worker/results", response_model=WorkerResultsResponse)
def worker_results(
    payload: WorkerResultsPayload,
    _: None = Depends(_require_worker_key),
    db: Session = Depends(get_db),
) -> WorkerResultsResponse:
    settings = get_settings()
    items = [item.model_dump() for item in payload.results]
    processed = _record_results(
        db, items, max_history=settings.max_history_per_check, advance_next_run=False
    )
    return WorkerResultsResponse(processed=processed)
