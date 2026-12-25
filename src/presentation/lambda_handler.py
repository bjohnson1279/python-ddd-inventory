"""AWS Lambda HTTP entrypoint for the Python DDD Inventory API (API Gateway HTTP API v2 / REST API)."""
import asyncio
import os

os.environ.setdefault("OUTBOX_ENABLED", "false")
os.environ.setdefault("DISABLE_WEBSOCKETS", "true")

from mangum import Mangum

from src.presentation.main import app

_mangum_handler = Mangum(app, lifespan="off")


def handler(event, context):
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    return _mangum_handler(event, context)
