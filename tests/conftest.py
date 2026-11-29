import os

import pytest


@pytest.fixture(autouse=True)
def _no_settings_from_before_the_rename(monkeypatch):
    """AGENTPAGES_* names are read as fallbacks; keep the developer's shell from leaking in."""
    for name in list(os.environ):
        if name.startswith("AGENTPAGES_"):
            monkeypatch.delenv(name)
