from __future__ import annotations

import asyncio

import pytest

from src.presentation.autonomous_router import AutonomousSchedulerWorker


@pytest.mark.asyncio
async def test_autonomous_scheduler_worker_start_tick_and_stop():
    ticks = 0

    async def fake_tick():
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            raise RuntimeError("transient tick error")

    worker = AutonomousSchedulerWorker(interval_seconds=0.01)
    assert worker.running is False
    await worker.start(fake_tick)
    await worker.start(fake_tick)  # idempotent start
    assert worker.running is True
    await asyncio.sleep(0.05)
    await worker.stop()
    assert worker.running is False
    assert ticks >= 2


def test_autonomous_run_logs_approve_and_reject_api(client):
    # Invalid mode -> 400
    assert (
        client.post(
            "/autonomous/run",
            json={"mode": "INVALID", "items": [{"sku": "SKU-1", "stock": 2, "minStock": 10}]},
        ).status_code
        == 400
    )

    # Run HUMAN_IN_THE_LOOP -> 1 PENDING_APPROVAL (SKU-LOW), SKU-OK skipped
    r_run = client.post(
        "/autonomous/run",
        json={
            "mode": "HUMAN_IN_THE_LOOP",
            "items": [
                {"sku": "SKU-LOW", "stock": 3, "minStock": 10},
                {"sku": "SKU-OK", "stock": 25, "minStock": 10},
            ],
        },
    )
    assert r_run.status_code == 200
    body = r_run.json()
    assert body["runCount"] == 1
    log_id = body["logs"][0]["id"]
    assert body["logs"][0]["sku"] == "SKU-LOW"
    assert body["logs"][0]["quantity"] == 17
    assert body["logs"][0]["status"] == "PENDING_APPROVAL"

    # Run FULLY_AUTONOMOUS -> EXECUTED immediately
    r_auto = client.post(
        "/autonomous/run",
        json={
            "mode": "FULLY_AUTONOMOUS",
            "items": [{"sku": "SKU-AUTO", "stock": 1, "minStock": 5}],
        },
    )
    assert r_auto.status_code == 200
    auto_id = r_auto.json()["logs"][0]["id"]
    assert r_auto.json()["logs"][0]["status"] == "EXECUTED"

    # Empty cycle (no items below threshold)
    r_empty = client.post(
        "/autonomous/run",
        json={"mode": "HUMAN_IN_THE_LOOP", "items": [{"sku": "SKU-FULL", "stock": 50, "minStock": 10}]},
    )
    assert r_empty.status_code == 200 and r_empty.json()["runCount"] == 0

    # List all, filter by status, invalid status -> 400
    assert len(client.get("/autonomous/logs").json()["logs"]) == 2
    assert len(client.get("/autonomous/logs?status=PENDING_APPROVAL").json()["logs"]) == 1
    assert client.get("/autonomous/logs?status=BOGUS").status_code == 400

    # Approve pending log -> 200, second approve -> 409, missing -> 404
    r_approve = client.post(f"/autonomous/logs/{log_id}/approve")
    assert r_approve.status_code == 200
    assert r_approve.json()["status"] == "EXECUTED"
    assert client.post(f"/autonomous/logs/{log_id}/approve").status_code == 409
    assert client.post("/autonomous/logs/missing-id/approve").status_code == 404

    # Create another pending log and reject it -> 200, second reject -> 409, missing -> 404
    r_run2 = client.post(
        "/autonomous/run",
        json={"mode": "HUMAN_IN_THE_LOOP", "items": [{"sku": "SKU-REJ", "stock": 0, "minStock": 4}]},
    )
    rej_id = r_run2.json()["logs"][0]["id"]
    r_reject = client.post(f"/autonomous/logs/{rej_id}/reject")
    assert r_reject.status_code == 200
    assert r_reject.json()["status"] == "REJECTED"
    assert client.post(f"/autonomous/logs/{rej_id}/reject").status_code == 409
    assert client.post("/autonomous/logs/missing-id/reject").status_code == 404
    assert client.post(f"/autonomous/logs/{auto_id}/reject").status_code == 409
