import logging
from unittest.mock import patch

import pytest
from src.presentation.offline_sync import (
    OfflineBufferPayload,
    OfflineScanEvent,
    process_bulk_scans_background,
)


@pytest.mark.asyncio
async def test_process_bulk_scans_background():
    scans = [
        OfflineScanEvent(
            timestamp="2025-01-01T12:00:00Z",
            rfid_tag=f"TAG_{i}",
            location_id="LOC_1",
            operator_id="OP_1",
            scan_type="INBOUND",
        )
        for i in range(250)
    ]
    payload = OfflineBufferPayload(
        device_id="DEV_1",
        synced_at="2025-01-01T12:00:00Z",
        scans=scans,
    )
    await process_bulk_scans_background(payload, batch_size=50)


@pytest.mark.asyncio
async def test_process_bulk_scans_background_with_scans(caplog):
    """Test background task processing with multiple scans in payload."""
    caplog.set_level(logging.INFO)
    scan1 = OfflineScanEvent(
        timestamp="2023-10-01T10:00:00Z",
        rfid_tag="RFID-001",
        location_id="LOC-100",
        operator_id="OP-01",
        scan_type="INBOUND",
    )
    scan2 = OfflineScanEvent(
        timestamp="2023-10-01T10:05:00Z",
        rfid_tag="RFID-002",
        location_id="LOC-101",
        operator_id="OP-02",
        scan_type="OUTBOUND",
    )
    payload = OfflineBufferPayload(
        device_id="DEV-999",
        synced_at="2023-10-01T10:10:00Z",
        scans=[scan1, scan2],
    )
    await process_bulk_scans_background(payload)
    assert "Processing 2 offline scans from device DEV-999..." in caplog.text
    assert "Successfully processed 2 scans." in caplog.text


@pytest.mark.asyncio
async def test_process_bulk_scans_background_empty_scans(caplog):
    """Test background task processing with zero scans in payload."""
    caplog.set_level(logging.INFO)
    payload = OfflineBufferPayload(
        device_id="DEV-000",
        synced_at="2023-10-01T12:00:00Z",
        scans=[],
    )
    await process_bulk_scans_background(payload)
    assert "Processing 0 offline scans from device DEV-000..." in caplog.text
    assert "Successfully processed 0 scans." in caplog.text


def test_sync_offline_buffer_endpoint_persists_to_outbox(client):
    """Test POST /offline-sync/bulk durably persists batch to transactional outbox and returns 202."""
    payload_data = {
        "device_id": "DEV-123",
        "synced_at": "2025-01-01T12:00:00Z",
        "scans": [
            {
                "timestamp": "2025-01-01T11:55:00Z",
                "rfid_tag": "TAG-111",
                "location_id": "WH-A",
                "operator_id": "USER-1",
                "scan_type": "CYCLE_COUNT",
            }
        ],
    }

    response = client.post("/offline-sync/bulk", json=payload_data)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert body["device_id"] == "DEV-123"
    assert body["queued_count"] == 1
    assert body["batch_id"]

    # Verify persisted durably in outbox
    outbox_res = client.get(f"/outbox/{body['batch_id']}")
    assert outbox_res.status_code == 200
    event = outbox_res.json()
    assert event["eventType"] == "OfflineBufferSynced"
    assert event["aggregateType"] == "OfflineSyncBatch"
    assert event["aggregateId"] == "DEV-123"
    assert event["payload"]["scan_count"] == 1


def test_sync_offline_buffer_endpoint_invalid_payload(client):
    """Test POST /offline-sync/bulk with invalid missing payload fields."""
    response = client.post("/offline-sync/bulk", json={"device_id": "DEV-123"})
    assert response.status_code == 422


def test_sync_offline_buffer_triggers_background_task(client):
    """Test that the background task is scheduled on valid bulk sync."""
    payload_data = {
        "device_id": "DEV-777",
        "synced_at": "2025-01-01T12:00:00Z",
        "scans": [],
    }

    with patch("src.presentation.offline_sync.process_bulk_scans_background") as mock_bg_task:
        response = client.post("/offline-sync/bulk", json=payload_data)
        assert response.status_code == 202
        mock_bg_task.assert_called_once()
