"""Shared test setup.

data_api reads the developer's .env at import, so a local MCP_DATA_API_KEY would
make every data request in the tests return 401. Tests run with no key unless a
test sets one itself (monkeypatch in the test runs after this fixture).
"""

import pytest

from data_api import router as mcp_data_router


@pytest.fixture(autouse=True)
def _no_data_api_key(monkeypatch):
    monkeypatch.setattr(mcp_data_router, "_API_KEY", "")
