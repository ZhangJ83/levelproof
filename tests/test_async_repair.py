from threading import Event
from time import monotonic, sleep

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.server import app, repair_jobs


def wait_for_result(client, job_id):
    deadline = monotonic() + 2
    while monotonic() < deadline:
        response = client.get(f"/api/repair/jobs/{job_id}")
        if response.status_code != 202:
            return response
        sleep(0.01)
    raise AssertionError("background repair did not finish")


def test_async_repair_keeps_existing_payload_and_result(monkeypatch):
    active=Event()
    def handle(path, body):
        assert path=="/api/repair"
        assert active.wait(2)
        return {"agent_success": True, "intent": body["intent"]}
    monkeypatch.setattr(repair_jobs,"_handler",handle)
    client=TestClient(app)
    queued=client.post("/api/repair",headers={"Prefer":"respond-async"},json={"intent":"example"})
    assert queued.status_code==202
    job_id=queued.json()["job_id"]
    assert client.get(f"/api/repair/jobs/{job_id}").status_code==202
    active.set()
    assert wait_for_result(client,job_id).json()=={"agent_success":True,"intent":"example"}
    assert client.get("/api/repair/jobs/absent").status_code==404


def test_async_repair_preserves_upstream_failure(monkeypatch):
    def handle(path, body):
        raise HTTPException(502,"model unavailable")
    monkeypatch.setattr(repair_jobs,"_handler",handle)
    client=TestClient(app)
    job_id=client.post("/api/repair",headers={"Prefer":"respond-async"},json={}).json()["job_id"]
    result=wait_for_result(client,job_id)
    assert result.status_code==502
    assert result.json()=={"detail":"model unavailable"}
