import asyncio
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient, Response

from mission_control.app import app, create_app, main


def test_health_returns_expected_json() -> None:
    async def request_health() -> Response:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.get("/health")

    response = asyncio.run(request_health())
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_health_is_available_without_loading_telemetry() -> None:
    class UnavailableCollector:
        def collect(self):
            raise AssertionError("Health must not call the collector")

    async def request_health() -> None:
        transport = ASGITransport(app=create_app(UnavailableCollector()))
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.post("/health")).status_code == 405

    asyncio.run(request_health())


def test_main_binds_to_loopback() -> None:
    with patch("mission_control.app.uvicorn.run") as run:
        main()

    run.assert_called_once_with(app, host="127.0.0.1", port=8000)
