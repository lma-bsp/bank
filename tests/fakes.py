"""Test doubles shared by conftest and tests. (Not in conftest itself: pytest imports conftest
under a different module name than `tests.conftest`, which would give two separate outboxes.)"""

import re

# Every Discord DM the code under test sends: (discord_id, content). Nothing reaches Discord.
DMS: list[tuple[str, str]] = []


def dm_code(discord_id: str) -> str:
    """The code in the latest DM to this user."""
    content = next(c for d, c in reversed(DMS) if d == discord_id)
    return re.search(r"`(\d{6})`", content).group(1)
