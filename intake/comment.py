"""The bot's comments on intake pull requests (standard library only).

Each intake pull request gets, from the GitHub App:

1. a notice, the first time a run sees it: where its preview will be, and that previews are
   built once a day and go online after a maintainer approves the upload;
2. the preview comment, posted when its preview is first built and edited in place
   afterwards: the link, the files missing from the preview, what the rules report;
3. a short comment each time a new version of the preview goes online, which notifies the
   pull request's participants (an edited comment notifies nobody).

Posting compares with the comments already on the pull request, so running it again
changes nothing. The App's comments are those written by its login (``<app-slug>[bot]``,
from ``INTAKE_APP_SLUG``) that carry one of its markers: comments by people or by other
apps are never taken for the App's.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from . import MARKER, NOTICE_MARKER, ONLINE_MARKER, SITE_URL, SUPERDATASET
from .github import api, paginate
from .prs import intake_file, intake_pulls

LOGGER = logging.getLogger('intake')
MARKERS = (MARKER, NOTICE_MARKER, ONLINE_MARKER)
#: GitHub App slugs: lowercase letters, digits and hyphens
_SLUG = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$')


def app_login() -> str:
    """The login the App comments as, ``<app-slug>[bot]`` (``INTAKE_APP_SLUG``)."""
    slug = os.environ.get('INTAKE_APP_SLUG', '')
    if not _SLUG.match(slug):
        raise RuntimeError(
            'Set INTAKE_APP_SLUG to the slug of the GitHub App that comments (the app-slug '
            'output of actions/create-github-app-token): its comments are recognized by it.'
        )
    return f'{slug}[bot]'


def _bot_comments(pr: int, login: str | None = None) -> list[dict]:
    """The App's comments on ``pr``: by its login, and with one of its markers."""
    login = login or app_login()
    return [
        item
        for item in paginate(f'repos/{SUPERDATASET}/issues/{pr}/comments')
        if (item.get('user') or {}).get('login') == login
        and any(m in (item.get('body') or '') for m in MARKERS)
    ]


def notice_body(template: str, site_url: str = SITE_URL) -> str:
    """The first comment on an intake pull request.

    >>> print(notice_body('tpl-Foo', 'https://example.org/previews'))
    <!-- templateflow-intake-notice -->
    ### Preview of `tpl-Foo`
    <BLANKLINE>
    Thank you for proposing `tpl-Foo`. Its preview will be published at:
    <BLANKLINE>
    **https://example.org/previews/templates/Foo/**
    <BLANKLINE>
    Previews are built once a day, and go online after a TemplateFlow maintainer approves \
the upload: expect a day or two. We will comment here when the preview is online, and each \
time a new version of it goes online (after you push changes to your dataset).
    <BLANKLINE>
    <sub>Previews are not part of the TemplateFlow Archive.</sub>
    """
    return '\n'.join(
        [
            NOTICE_MARKER,
            f'### Preview of `{template}`',
            '',
            f'Thank you for proposing `{template}`. Its preview will be published at:',
            '',
            f'**{site_url}/templates/{template[4:]}/**',
            '',
            (
                'Previews are built once a day, and go online after a TemplateFlow maintainer '
                'approves the upload: expect a day or two. We will comment here when the '
                'preview is online, and each time a new version of it goes online (after you '
                'push changes to your dataset).'
            ),
            '',
            '<sub>Previews are not part of the TemplateFlow Archive.</sub>',
        ]
    )


def notify_all(site_url: str = SITE_URL) -> int:
    """Post the notice on every open intake pull request the bot has not commented on yet."""
    login = app_login()
    for pr in intake_pulls():
        number = pr['number']
        name = intake_file(paginate(f'repos/{SUPERDATASET}/pulls/{number}/files'))
        if not name or _bot_comments(number, login):
            continue
        body = notice_body(name[: -len('.toml')], site_url)
        url = api(f'repos/{SUPERDATASET}/issues/{number}/comments', 'POST', {'body': body})
        print(f'#{number}: {url["html_url"]}')
    return 0


def upsert(pr: int, body: str, existing: list[dict]) -> str:
    """Update the bot's preview comment on ``pr`` if it differs, or create it. Returns its URL."""
    for item in existing:
        if MARKER in (item.get('body') or ''):
            if item.get('body') == body:
                return item['html_url']
            path = f'repos/{SUPERDATASET}/issues/comments/{item["id"]}'
            return api(path, 'PATCH', {'body': body})['html_url']
    return api(f'repos/{SUPERDATASET}/issues/{pr}/comments', 'POST', {'body': body})['html_url']


def announce(pr: int, body: str, details: str, existing: list[dict]) -> str | None:
    """Post ``body`` (a version of the preview is online) unless that version was announced.

    The first line of ``body`` is its marker, with the version.
    """
    marker = body.splitlines()[0]
    if any(marker in (item.get('body') or '') for item in existing):
        return None
    text = f'{body}\n\nDetails: [the preview comment]({details}).'
    return api(f'repos/{SUPERDATASET}/issues/{pr}/comments', 'POST', {'body': text})['html_url']


def post_all(path: Path) -> int:
    """Post the comments that ``build`` wrote (preview comments, then announcements)."""
    comments = json.loads(Path(path).read_text())
    login = app_login()
    for item in comments:
        pr = item.get('pr')
        if not isinstance(pr, int) or not isinstance(item.get('body'), str):
            continue
        existing = _bot_comments(pr, login)
        details = upsert(pr, item['body'], existing)
        print(f'#{pr}: {details}')
        online = item.get('online')
        if isinstance(online, str) and online.startswith(ONLINE_MARKER):
            url = announce(pr, online, details, existing)
            if url:
                print(f'#{pr}: {url}')
    return 0
