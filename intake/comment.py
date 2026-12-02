"""Post (or update) the preview comment on each intake pull request."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from . import MARKER, SUPERDATASET
from .github import api, paginate

LOGGER = logging.getLogger('intake')


def upsert(pr: int, body: str) -> str:
    """Update the bot's marked comment on ``pr``, or create it. Returns its URL."""
    for item in paginate(f'repos/{SUPERDATASET}/issues/{pr}/comments'):
        user = item.get('user') or {}
        if user.get('type') == 'Bot' and MARKER in (item.get('body') or ''):
            return api(
                f'repos/{SUPERDATASET}/issues/comments/{item["id"]}', 'PATCH', {'body': body}
            )['html_url']
    return api(f'repos/{SUPERDATASET}/issues/{pr}/comments', 'POST', {'body': body})['html_url']


def post_all(path: Path) -> int:
    comments = json.loads(Path(path).read_text())
    for item in comments:
        pr = item.get('pr')
        if not isinstance(pr, int) or not isinstance(item.get('body'), str):
            continue
        print(f'#{pr}: {upsert(pr, item["body"])}')
    return 0
