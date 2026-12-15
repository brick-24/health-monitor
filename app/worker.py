"""Decoupled background worker polling the FastAPI worker endpoints."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import logging

import httpx

from app import checker
from app.config import get_settings

logger = logging.getLogger(__name__)

WORKER_CONCURRENCY = 20


async def run_worker_once(
    api_base_url: str | None = None,
    worker_api_key: str | None = None,
    allow_private: bool | None = None,
    api_client: httpx.AsyncClient | None = None,
    ping_client: httpx.AsyncClient | None = None,
) -> int:
    """Claim due checks, ping them concurrently, and submit results."""
    settings = get_settings()
    base_url = (api_base_url if api_base_url is not None else settings.api_base_url).rstrip("/")
    api_key = worker_api_key if worker_api_key is not None else settings.worker_api_key
    allow_priv = allow_private if allow_private is not None else settings.allow_private_urls
    headers = {"X-Worker-Key": api_key}

    async with AsyncExitStack() as stack:
        if api_client is None:
            api_client = await stack.enter_async_context(
                httpx.AsyncClient(base_url=base_url, timeout=15.0)
            )
            due_url = "/api/worker/due"
            results_url = "/api/worker/results"
        elif api_base_url is None and str(api_client.base_url):
            due_url = "/api/worker/due"
            results_url = "/api/worker/results"
        else:
            due_url = f"{base_url}/api/worker/due"
            results_url = f"{base_url}/api/worker/results"

        if ping_client is None:
            ping_client = await stack.enter_async_context(httpx.AsyncClient())

        due_resp = await api_client.get(due_url, headers=headers)
        due_resp.raise_for_status()
        due_checks = due_resp.json()
        if not due_checks:
            return 0

        semaphore = asyncio.Semaphore(WORKER_CONCURRENCY)

        async def _ping_one(item: dict) -> dict:
            async with semaphore:
                res = await checker.ping_target(
                    ping_client,
                    url=item["url"],
                    method=item["method"],
                    timeout_seconds=item["timeout_seconds"],
                    expected_status=item["expected_status"],
                    allow_private=allow_priv,
                )
                return {
                    "check_id": item["id"],
                    "is_up": res["is_up"],
                    "status_code": res["status_code"],
                    "latency_ms": res["latency_ms"],
                    "error": res["error"],
                    "checked_at": res["checked_at"].isoformat(),
                }

        results = await asyncio.gather(*(_ping_one(item) for item in due_checks))
        post_resp = await api_client.post(
            results_url,
            headers=headers,
            json={"results": results},
        )
        post_resp.raise_for_status()
        payload = post_resp.json()
        return int(payload.get("processed", len(results)))


async def run_worker_forever() -> None:
    """Continuously poll for due checks every WORKER_POLL_SECONDS."""
    async with httpx.AsyncClient(timeout=15.0) as api_client, httpx.AsyncClient() as ping_client:
        while True:
            settings = get_settings()
            try:
                processed = await run_worker_once(
                    api_base_url=settings.api_base_url,
                    worker_api_key=settings.worker_api_key,
                    allow_private=settings.allow_private_urls,
                    api_client=api_client,
                    ping_client=ping_client,
                )
                if processed:
                    logger.info("Processed %d due health check(s)", processed)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Worker poll iteration failed")

            await asyncio.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(run_worker_forever())
    except KeyboardInterrupt:
        pass
