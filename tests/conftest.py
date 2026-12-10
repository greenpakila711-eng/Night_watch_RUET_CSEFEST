import os
import sys
from pathlib import Path

# Force the deterministic compiler for tests: fast, offline and deterministic.
os.environ["NIGHTWATCH_DISABLE_LLM"] = "1"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
import pytest_asyncio

import main


@pytest_asyncio.fixture
async def client():
    main.manager.clear()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    main.manager.clear()
