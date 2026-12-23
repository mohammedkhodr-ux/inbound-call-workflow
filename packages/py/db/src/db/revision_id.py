"""The id rule a capability's Alembic revisions follow, which ``migrations/env.py`` relies on.

Every revision a capability ships is ``<branch>_<NNNN>`` (``document_review_0003``), and its parents
share its ``<branch>`` (``tests/test_migration_set.py`` checks the shipped set). So a stamp no file
defines still names its branch: a branch no file has is a removed capability's, a branch whose files
stop earlier is one an older image has. An app's own ``db:revision`` has a hex id and names no branch.
"""

import re
from dataclasses import dataclass

_CAPABILITY_REVISION = re.compile(r"(?P<branch>.+)_(?P<number>\d{4})")


@dataclass(frozen=True)
class CapabilityRevision:
    branch: str
    number: int


def parse_capability_revision(revision: str) -> CapabilityRevision | None:
    """The branch and number of a ``<branch>_<NNNN>`` id, or None for an id that names no branch."""
    match = _CAPABILITY_REVISION.fullmatch(revision)
    return None if match is None else CapabilityRevision(match["branch"], int(match["number"]))
