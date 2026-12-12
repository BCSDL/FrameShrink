"""Remote panel regression checks. Install mobile/requirements.txt to enable."""
import asyncio
from pathlib import Path
import shutil
import subprocess

import pytest

pytest.importorskip("aiohttp")
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from mobile.server import app_for, listener


def test_private_listener():
    assert listener("127.0.0.1") is None
    for address in ("0.0.0.0", "192.168.1.40", "224.0.0.1"):
        with pytest.raises(ValueError):
            listener(address)


def test_remote_access_and_input_validation(tmp_path):
    source = tmp_path / "共享.mkv"
    source.touch()

    async def exercise():
        app = app_for([source], tmp_path / "out", "pair-test")
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
            assert (await client.get("/")).status == 200
            assert (await client.get("/api/state")).status == 401
            headers = {"X-FrameShrink": "1"}
            assert (await client.post("/api/pair", json={"code": "pair-test"})).status == 403
            assert (await client.post("/api/pair", headers=headers, json={"code": "wrong"})).status == 403
            assert (await client.post("/api/pair", headers=headers, json={"code": "pair-test"})).status == 200
            state = await (await client.get("/api/state")).json()
            assert state == {"sources": [{"id": "0", "name": "共享.mkv"}], "job": None}
            for body in ({"source": str(source), "mode": "quality"}, {"source": "0", "mode": []},
                         {"source": "0", "mode": "split_time", "seconds": -1},
                         {"source": "0", "mode": "size", "bytes": True}):
                assert (await client.post("/api/jobs", headers=headers, json=body)).status == 400
            assert (await client.get("/files/0123456789abcdef/0")).status == 404
            assert (await client.get("/app.js")).headers["X-Content-Type-Options"] == "nosniff"

    asyncio.run(exercise())


@pytest.mark.integration
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_handset_to_verified_split(tmp_path):
    path = tmp_path / "shared.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=size=160x120:rate=24:duration=4", "-c:v", "libx264",
                    "-g", "24", "-keyint_min", "24", "-sc_threshold", "0", str(path)], check=True)

    async def exercise():
        app = app_for([path], tmp_path / "out", "example")
        headers = {"X-FrameShrink": "1"}
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
            await client.post("/api/pair", headers=headers, json={"code": "example"})
            params = {"source": "0", "mode": "split_both", "seconds": 1.5, "bytes": path.stat().st_size // 2}
            response = await client.post("/api/jobs", headers=headers, json=params)
            assert response.status == 202
            job_id = (await response.json())["id"]
            assert (await client.post("/api/jobs", headers=headers, json=params)).status == 409
            for action, expected in (("pause", True), ("resume", False)):
                response = await client.post("/api/control", headers=headers, json={"id": job_id, "action": action})
                assert response.status == 200
                assert (await response.json())["paused"] is expected
            async with asyncio.timeout(120):
                while True:
                    state = await (await client.get("/api/state")).json()
                    job = state["job"]
                    if job["state"] != "running":
                        break
                    await asyncio.sleep(.15)
            assert job["state"] == "complete", job
            assert len(job["files"]) == 5
            report = await (await client.get(job["files"][-1]["url"])).json(content_type=None)
            assert report["checks"]["packet_payloads_and_timestamps"]
            for item, part in zip(job["files"], report["parts"]):
                resp = await client.get(item["url"])
                assert resp.status == 200 and resp.headers["Content-Disposition"].startswith("attachment;")
                data = await resp.read()
                assert len(data) == part["bytes"] < params["bytes"]
                assert part["duration_seconds"] <= params["seconds"]
                assert data == Path(part["path"]).read_bytes()
                resp = await client.get(item["url"], headers={"Range": "bytes=0-7"})
                assert resp.status == 206 and await resp.read() == data[:8]

    asyncio.run(exercise())
