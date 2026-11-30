import pathlib
import sys

import pytest_asyncio

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


@pytest_asyncio.fixture(autouse=True)
async def close_scripted_sessions():
    yield
    from jev_interaction.testing import close_scripted_sessions

    await close_scripted_sessions()
