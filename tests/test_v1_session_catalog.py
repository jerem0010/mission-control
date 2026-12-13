import asyncio
import sqlite3
from contextlib import closing

from httpx import ASGITransport, AsyncClient

from mission_control.app import create_app
from mission_control.collectors.collection import NativeCollector


def test_session_catalog_prefers_native_metadata_and_keeps_inference_explicit(tmp_path):
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as database:
        database.executescript("""
            CREATE TABLE threads (
                id TEXT, name TEXT, title TEXT, cwd TEXT, project_id TEXT, thread_source TEXT
            );
            CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT);
            CREATE TABLE projects (id TEXT, name TEXT);
            CREATE TABLE project_roots (project_id TEXT, path TEXT);
            INSERT INTO projects VALUES
                ('parent', 'Parent'), ('child', 'Child'),
                ('ambiguous-a', 'Ambiguous A'), ('ambiguous-b', 'Ambiguous B');
            INSERT INTO project_roots VALUES
                ('parent', '/synthetic/work'), ('child', '/synthetic/work/child'),
                ('ambiguous-a', '/synthetic/tie'), ('ambiguous-b', '/synthetic/tie');
            INSERT INTO threads VALUES
                ('native', 'Native name', 'Older title', '/synthetic/work/child', 'parent', 'user'),
                ('inferred', ' ', 'Native title', '/synthetic/work/child/subdir', NULL, 'user'),
                ('tie', NULL, NULL, '/synthetic/tie/subdir', NULL, 'user'),
                ('prefix', NULL, NULL, '/synthetic/workbench', NULL, 'user'),
                ('relative', NULL, NULL, 'synthetic/work', NULL, 'user');
        """)

    app = create_app(NativeCollector(tmp_path))

    async def verify_catalog():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as client:
            catalog = await client.get("/api/v1/sessions")
            assert catalog.status_code == 200
            sessions = {item["id"]: item for item in catalog.json()["items"]}
            assert sessions["native"]["title"] == "Native name"
            assert sessions["native"]["cwd"] == "/synthetic/work/child"
            assert sessions["native"]["project_id"] == "parent"
            assert sessions["native"]["inferred_project_id"] is None
            assert sessions["inferred"]["title"] == "Native title"
            assert sessions["inferred"]["project_id"] is None
            assert sessions["inferred"]["inferred_project_id"] == "child"
            assert sessions["tie"]["title"] is None
            for session_id in ("tie", "prefix", "relative"):
                assert sessions[session_id]["inferred_project_id"] is None

            for query, expected_ids in (
                ({"project_id": "parent"}, {"native"}),
                ({"project_id": "child"}, {"inferred"}),
                ({"unassigned": "true"}, {"tie", "prefix", "relative"}),
            ):
                response = await client.get("/api/v1/sessions", params=query)
                assert response.status_code == 200
                assert {item["id"] for item in response.json()["items"]} == expected_ids

            topology = await client.get("/api/v1/topology", params={"session_id": "inferred"})
            assert topology.status_code == 200
            assert topology.json()["session"] == sessions["inferred"]
            assert topology.json()["agents"][0]["instance_name"] is None

    asyncio.run(verify_catalog())
