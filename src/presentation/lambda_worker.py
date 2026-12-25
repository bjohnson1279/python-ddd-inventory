"""AWS Lambda scheduled worker entrypoint (EventBridge Scheduler) for single-tick outbox draining."""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from src.presentation.main import build_event_delivery


async def drain_outbox_once() -> Dict[str, Any]:
    publisher, worker = build_event_delivery()
    await publisher.start()
    try:
        processed = await worker.process_batch()
        return {"status": "ok", "processed": processed}
    finally:
        await publisher.stop()


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """EventBridge scheduled Lambda handler."""
    return asyncio.run(drain_outbox_once())
