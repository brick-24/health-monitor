from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

import app.db as app_db
import app.main as app_main
from app.checker import ping_target
from app.config import get_settings
from app.main import app
from app.worker import run_worker_once


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate SQLite DB, worker settings, and DNS resolution per test."""
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.delenv("DATABASE_URL_UNPOOLED", raising=False)
    monkeypatch.setenv("RUN_EMBEDDED_WORKER", "false")
    monkeypatch.setenv("WORKER_API_KEY", "test-worker-key")
    monkeypatch.setenv("ALLOW_PRIVATE_URLS", "false")
    monkeypatch.setenv("MAX_HISTORY_PER_CHECK", "50")

    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        host_str = host.decode() if isinstance(host, bytes) else str(host)
        mapping = {
            "example.com": "93.184.216.34",
            "api.example.com": "93.184.216.34",
            "localhost": "127.0.0.1",
            "metadata.google.internal": "169.254.169.254",
        }
        if host_str in mapping:
            ip = mapping[host_str]
            p = int(port) if port else 0
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, p))]
        # Reject any unexpected external DNS lookups in tests.
        try:
            return real_getaddrinfo(host, port, family, type, proto, flags)
        except OSError as exc:
            raise socket.gaierror(f"Blocked/unresolved host in test: {host_str}") from exc

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    app_db.init_db()


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client


def _create_check(client: TestClient, **overrides) -> dict:
    payload = {
        "name": "Example API",
        "url": "https://example.com/health",
        "method": "GET",
        "interval_seconds": 60,
        "timeout_seconds": 10,
        "expected_status": 200,
    }
    payload.update(overrides)
    resp = client.post("/api/checks", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_healthz_root_and_static(client: TestClient):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "text/html" in root_resp.headers.get("content-type", "")

    static_js = Path("app/static/app.js")
    js_resp = client.get("/static/app.js")
    if static_js.exists():
        assert js_resp.status_code == 200
        assert len(js_resp.text) > 0
    else:
        assert js_resp.status_code == 404


def test_crud_lifecycle(client: TestClient):
    created = _create_check(client, name="Primary Service")
    check_id = created["id"]
    assert created["name"] == "Primary Service"
    assert created["is_active"] is True
    assert created["last_status"] == "pending"
    assert created["uptime_pct"] is None
    assert created["recent_results"] == []

    list_resp = client.get("/api/checks")
    assert list_resp.status_code == 200
    items = list_resp.json()
    assert len(items) == 1
    assert items[0]["id"] == check_id

    get_resp = client.get(f"/api/checks/{check_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == check_id

    # Pause
    pause_resp = client.patch(f"/api/checks/{check_id}", json={"is_active": False})
    assert pause_resp.status_code == 200
    assert pause_resp.json()["is_active"] is False

    # Resume
    resume_resp = client.patch(f"/api/checks/{check_id}", json={"is_active": True})
    assert resume_resp.status_code == 200
    assert resume_resp.json()["is_active"] is True

    # Delete then verify 404
    del_resp = client.delete(f"/api/checks/{check_id}")
    assert del_resp.status_code == 204

    assert client.get(f"/api/checks/{check_id}").status_code == 404
    assert client.delete(f"/api/checks/{check_id}").status_code == 404


def test_ssrf_protection(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ALLOW_PRIVATE_URLS", "false")
    blocked_urls = [
        "http://169.254.169.254/computeMetadata/v1/",
        "http://127.0.0.1:8000",
        "http://localhost/",
    ]
    for url in blocked_urls:
        resp = client.post(
            "/api/checks",
            json={
                "name": "Blocked Target",
                "url": url,
                "method": "GET",
                "interval_seconds": 60,
                "timeout_seconds": 10,
                "expected_status": 200,
            },
        )
        assert resp.status_code == 400, f"Expected 400 for {url}, got {resp.status_code}: {resp.text}"

    monkeypatch.setenv("ALLOW_PRIVATE_URLS", "true")
    allowed_resp = client.post(
        "/api/checks",
        json={
            "name": "Local Healthz",
            "url": "http://127.0.0.1:8000/healthz",
            "method": "GET",
            "interval_seconds": 60,
            "timeout_seconds": 10,
            "expected_status": 200,
        },
    )
    assert allowed_resp.status_code == 201, allowed_resp.text


def test_ping_target_blocks_redirect_ssrf(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ALLOW_PRIVATE_URLS", "false")

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/computeMetadata/v1/"},
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect_handler)) as ping_client:
            return await ping_target(
                ping_client,
                "https://example.com/start",
                method="GET",
                timeout_seconds=5,
                expected_status=200,
                allow_private=False,
            )

    result = asyncio.run(_run())
    assert result["is_up"] is False
    assert result["error"] is not None


def test_manual_run_records_results_and_uptime(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    created = _create_check(client, name="Manual Ping Check")
    check_id = created["id"]

    statuses = iter([200, 503])

    def mock_handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses)
        return httpx.Response(code, text="ok" if code == 200 else "unavailable")

    transport = httpx.MockTransport(mock_handler)
    real_async_client = httpx.AsyncClient

    class MockedAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", transport)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", MockedAsyncClient)
    if hasattr(app_main, "AsyncClient"):
        monkeypatch.setattr(app_main, "AsyncClient", MockedAsyncClient)

    # First run -> 200 UP
    run1 = client.post(f"/api/checks/{check_id}/run")
    assert run1.status_code == 200, run1.text
    data1 = run1.json()
    assert data1["last_status"] == "up"
    assert data1["last_code"] == 200
    assert isinstance(data1["last_latency_ms"], int) and data1["last_latency_ms"] >= 1
    assert data1["uptime_pct"] == 100.0
    assert len(data1["recent_results"]) == 1
    assert data1["recent_results"][0]["is_up"] is True

    # Second run -> 503 DOWN (uptime_pct -> 50.0, newest first)
    run2 = client.post(f"/api/checks/{check_id}/run")
    assert run2.status_code == 200, run2.text
    data2 = run2.json()
    assert data2["last_status"] == "down"
    assert data2["last_code"] == 503
    assert isinstance(data2["last_latency_ms"], int) and data2["last_latency_ms"] >= 1
    assert data2["uptime_pct"] == 50.0
    assert len(data2["recent_results"]) == 2
    assert data2["recent_results"][0]["is_up"] is False
    assert data2["recent_results"][1]["is_up"] is True

    logs_resp = client.get(f"/api/checks/{check_id}/results?limit=50")
    assert logs_resp.status_code == 200
    logs = logs_resp.json()
    assert len(logs) == 2
    assert logs[0]["status_code"] == 503
    assert logs[1]["status_code"] == 200


def test_worker_auth_claim_and_history_pruning(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAX_HISTORY_PER_CHECK", "5")
    created = _create_check(client, name="Worker Claim Check", interval_seconds=60)
    check_id = created["id"]

    # Missing or wrong X-Worker-Key -> 401
    assert client.get("/api/worker/due").status_code == 401
    assert client.get("/api/worker/due", headers={"X-Worker-Key": "wrong-key"}).status_code == 401
    assert (
        client.post(
            "/api/worker/results",
            headers={"X-Worker-Key": "wrong-key"},
            json={"results": []},
        ).status_code
        == 401
    )

    # Valid key claims due check and advances next_run_at
    due1 = client.get("/api/worker/due", headers={"X-Worker-Key": "test-worker-key"})
    assert due1.status_code == 200
    due_items = due1.json()
    assert len(due_items) == 1
    assert due_items[0]["id"] == check_id

    # Immediate second claim returns []
    due2 = client.get("/api/worker/due", headers={"X-Worker-Key": "test-worker-key"})
    assert due2.status_code == 200
    assert due2.json() == []

    # Post 7 results; MAX_HISTORY_PER_CHECK=5 should prune oldest rows to 5
    base_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    payload_results = [
        {
            "check_id": check_id,
            "is_up": idx != 6,
            "status_code": 200 if idx != 6 else 500,
            "latency_ms": 10 + idx,
            "error": None if idx != 6 else "HTTP 500",
            "checked_at": (base_time + timedelta(seconds=idx * 10)).isoformat(),
        }
        for idx in range(7)
    ]

    post_res = client.post(
        "/api/worker/results",
        headers={"X-Worker-Key": "test-worker-key"},
        json={"results": payload_results},
    )
    assert post_res.status_code == 200
    assert post_res.json()["processed"] == 7

    check_after = client.get(f"/api/checks/{check_id}").json()
    assert check_after["last_status"] == "down"
    assert check_after["last_code"] == 500
    assert check_after["last_latency_ms"] == 16

    stored_results = client.get(f"/api/checks/{check_id}/results?limit=50").json()
    assert len(stored_results) == 5
    assert [r["latency_ms"] for r in stored_results] == [16, 15, 14, 13, 12]


def test_run_worker_once_end_to_end(client: TestClient):
    created = _create_check(client, name="E2E Worker Check", url="https://api.example.com/ping")
    check_id = created["id"]

    def ping_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.example.com/ping"
        return httpx.Response(200, text="pong")

    api_transport = httpx.ASGITransport(app=app)
    ping_transport = httpx.MockTransport(ping_handler)

    async def _run():
        async with (
            httpx.AsyncClient(transport=api_transport, base_url="http://testserver") as api_client,
            httpx.AsyncClient(transport=ping_transport) as ping_client,
        ):
            processed = await run_worker_once(
                api_base_url="http://testserver",
                worker_api_key="test-worker-key",
                allow_private=False,
                api_client=api_client,
                ping_client=ping_client,
            )
            assert processed == 1

            # Second immediate cycle has no due checks
            processed_again = await run_worker_once(
                api_base_url="http://testserver",
                worker_api_key="test-worker-key",
                allow_private=False,
                api_client=api_client,
                ping_client=ping_client,
            )
            assert processed_again == 0

    asyncio.run(_run())

    check_out = client.get(f"/api/checks/{check_id}").json()
    assert check_out["last_status"] == "up"
    assert check_out["last_code"] == 200
    assert isinstance(check_out["last_latency_ms"], int) and check_out["last_latency_ms"] >= 1
    assert check_out["uptime_pct"] == 100.0
    assert len(check_out["recent_results"]) == 1


def test_neon_postgres_url_and_engine_config(monkeypatch: pytest.MonkeyPatch):
    raw_neon_url = (
        "postgresql://user:pass@ep-demo-pooler.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )
    expected_url = (
        "postgresql+psycopg://user:pass@ep-demo-pooler.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )
    monkeypatch.setenv("DATABASE_URL", raw_neon_url)
    settings = get_settings()
    assert settings.database_url == expected_url

    captured: dict[str, object] = {}
    real_create_engine = app_db.create_engine

    def spy_create_engine(url: str, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return real_create_engine(url, **kwargs)

    monkeypatch.setattr(app_db, "create_engine", spy_create_engine)
    engine = app_db._build_engine(settings.database_url)
    try:
        assert engine.pool._pre_ping is True
        assert engine.pool._recycle == 240
        assert captured["url"] == expected_url
        assert captured["kwargs"]["connect_args"] == {"prepare_threshold": None}
    finally:
        engine.dispose()


def test_init_db_uses_unpooled_url_for_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pooled_url = (
        "postgresql://user:pass@ep-demo-pooler.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )
    unpooled_url = (
        "postgresql://user:pass@ep-demo.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )
    expected_unpooled_url = (
        "postgresql+psycopg://user:pass@ep-demo.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )

    class DummyDirectEngine:
        def __init__(self) -> None:
            self.disposed = False

        def dispose(self) -> None:
            self.disposed = True

    built_urls: list[str] = []
    created_binds: list[object] = []
    dummy_engine = DummyDirectEngine()

    def spy_build_engine(url: str):
        built_urls.append(url)
        return dummy_engine

    def spy_create_all(*, bind):
        created_binds.append(bind)

    monkeypatch.setenv("DATABASE_URL", pooled_url)
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", unpooled_url)
    monkeypatch.setattr(app_db, "_build_engine", spy_build_engine)
    monkeypatch.setattr(app_db.Base.metadata, "create_all", spy_create_all)

    app_db.init_db()
    assert built_urls == [expected_unpooled_url]
    assert created_binds == [dummy_engine]
    assert dummy_engine.disposed is True

    # When DATABASE_URL is sqlite, DATABASE_URL_UNPOOLED must not trigger a Postgres DDL connection.
    built_urls.clear()
    created_binds.clear()
    sqlite_file = tmp_path / "local.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{sqlite_file}")
    monkeypatch.setattr(app_db, "get_engine", lambda: "sqlite-engine")

    app_db.init_db()
    assert built_urls == []
    assert created_binds == ["sqlite-engine"]
