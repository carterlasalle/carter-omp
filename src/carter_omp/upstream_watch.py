"""The one automation allowed to trigger a run: the repo's own upstream watch.

`.github/workflows/upstream-watch.yml` opens an issue with the trigger label as
`github-actions[bot]`. Bot senders are otherwise ignored. The issue body quotes
upstream commit text, which anyone who can land a commit upstream controls, so
nothing here reads it and the port prompt never includes it.
"""

from __future__ import annotations

import re

# GitHub's fixed account for workflow `GITHUB_TOKEN`s. Logins ending in
# `[bot]` cannot be registered by people.
ACTIONS_BOT_ID = 41898282
ACTIONS_BOT_LOGIN = "github-actions[bot]"
WATCH_LABEL = "upstream-watch"

_TITLE = re.compile(r"Upstream (robomp|omp-rpc) changed \(([0-9a-f]{40})\) \[range [0-9a-f]{12}\]")


def match_title(title: str) -> tuple[str, str] | None:
    """Return `(source, upstream_head)` for a title the workflow generates."""
    match = _TITLE.fullmatch(title)
    return (match.group(1), match.group(2)) if match else None


def match_issue(repo: str, title: str, author: str, watch_repo: str) -> tuple[str, str] | None:
    """Like `match_title`, for an issue the Actions bot opened in `watch_repo`."""
    if not watch_repo or repo.casefold() != watch_repo.casefold() or author != ACTIONS_BOT_LOGIN:
        return None
    return match_title(title)
