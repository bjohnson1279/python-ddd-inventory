from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from src.infrastructure.auth.identity import current_tenant
from src.infrastructure.auth.rbac import requires_roles
from src.infrastructure.database import get_db_session
from src.infrastructure.messaging.models import OutboxEventModel
from typing import List
import logging
import asyncio
import uuid

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/offline-sync", tags=["Offline Sync"])


class OfflineScanEvent(BaseModel):
    timestamp: str
    rfid_tag: str
    location_id: str
    operator_id: str
    scan_type: str  # INBOUND, OUTBOUND, CYCLE_COUNT


class OfflineBufferPayload(BaseModel):
    device_id: str
    synced_at: str
    scans: List[OfflineScanEvent]


async def process_scan(scan: OfflineScanEvent):
    """Process an individual scan event asynchronously."""
    logger.debug("Processed offline scan tag=%s location=%s type=%s", scan.rfid_tag, scan.location_id, scan.scan_type)


async def process_bulk_scans_background(payload: OfflineBufferPayload, batch_size: int = 100):
    """
    Background task to process thousands of RFID/Barcode events.

    Bolt Optimization: Process bulk scans concurrently using asyncio.gather in chunks.
    This prevents blocking threadpool/event loop when executing async domain I/O operations for thousands of scans.
    """
    logger.info(f"Processing {len(payload.scans)} offline scans from device {payload.device_id}...")
    scans = payload.scans
    for i in range(0, len(scans), batch_size):
        chunk = scans[i:i + batch_size]
        await asyncio.gather(*(process_scan(scan) for scan in chunk))
    logger.info(f"Successfully processed {len(payload.scans)} scans.")


@router.post("/bulk", status_code=202)
@requires_roles(['ADMIN', 'MANAGER', 'WAREHOUSE_OPERATOR'])
async def sync_offline_buffer(
    payload: OfflineBufferPayload,
    request: Request,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db_session),
):
    """
    Endpoint for PWA / IoT devices to upload bulk scans collected during network dead zones.
    Durably persists the scan batch into the transactional outbox before scheduling background processing.
    """
    tenant_id = current_tenant(request)
    batch_id = str(uuid.uuid4())
    event = OutboxEventModel(
        id=batch_id,
        aggregate_type="OfflineSyncBatch",
        aggregate_id=payload.device_id,
        event_type="OfflineBufferSynced",
        payload={
            "tenantId": tenant_id,
            "batch_id": batch_id,
            "device_id": payload.device_id,
            "synced_at": payload.synced_at,
            "scan_count": len(payload.scans),
            "scans": [scan.model_dump() for scan in payload.scans],
        },
        status="PENDING",
    )
    session.add(event)
    await session.commit()

    background_tasks.add_task(process_bulk_scans_background, payload)
    return {
        "status": "accepted",
        "batch_id": batch_id,
        "tenant_id": tenant_id,
        "device_id": payload.device_id,
        "queued_count": len(payload.scans),
    }
