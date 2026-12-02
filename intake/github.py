"""A small GitHub REST client (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any

API = 'https://api.github.com'
_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')


def _request(url: str, method: str = 'GET', body: Any = None) -> tuple[Any, dict[str, str]]:
    headers = {
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'templateflow-intake-previews',
    }
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if token:
        headers['Authorization'] = f'Bearer {token}'
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        payload = response.read()
        return (json.loads(payload) if payload else None), dict(response.headers)


def api(path: str, method: str = 'GET', body: Any = None, **params: Any) -> Any:
    """One API call (``path`` relative to the API root)."""
    query = f'?{urllib.parse.urlencode(params)}' if params else ''
    return _request(f'{API}/{path.lstrip("/")}{query}', method, body)[0]


def paginate(path: str, **params: Any) -> list[Any]:
    """All the items of a list endpoint."""
    params.setdefault('per_page', 100)
    url = f'{API}/{path.lstrip("/")}?{urllib.parse.urlencode(params)}'
    items: list[Any] = []
    while url:
        page, headers = _request(url)
        items += page
        match = _NEXT.search(headers.get('Link', '') or headers.get('link', ''))
        url = match.group(1) if match else None
    return items
