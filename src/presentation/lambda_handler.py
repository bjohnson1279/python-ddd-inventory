"""AWS Lambda HTTP entrypoint for the Python DDD Inventory API (API Gateway HTTP API v2 / REST API)."""
import os

os.environ.setdefault("OUTBOX_ENABLED", "false")
os.environ.setdefault("DISABLE_WEBSOCKETS", "true")

from mangum import Mangum

from src.presentation.main import app

handler = Mangum(app, lifespan="off")
