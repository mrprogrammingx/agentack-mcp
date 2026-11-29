"""Environment lookups that still accept the names from before the AgenTack rename.

Every setting is named AGENTACK_*. Configs written before the rename use AGENTPAGES_*, so
when an AGENTACK_* setting is empty, the matching AGENTPAGES_* one is used instead.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

PREFIX = "AGENTACK_"
LEGACY_PREFIX = "AGENTPAGES_"


def getenv(name: str, default: str = "", env: Mapping[str, str] | None = None) -> str:
    """The stripped value of `name`, or of its AGENTPAGES_* name, or `default`."""
    env = os.environ if env is None else env
    value = (env.get(name) or "").strip()
    if not value and name.startswith(PREFIX):
        value = (env.get(LEGACY_PREFIX + name.removeprefix(PREFIX)) or "").strip()
    return value or default
