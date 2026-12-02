"""Where preview data are served from: the previews S3 bucket, or a local folder.

Each template lives under ``tpl-<ID>/<path>``, with ``tpl-<ID>/_manifest.json`` recording
the identity of every file uploaded (its annex key, or the sha256 of a git-tracked file):
a file is only downloaded and uploaded again when its identity changes.

Only data the page needs are published, with a content type from an allowlist (never
HTML) and ``Content-Disposition: attachment``.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Protocol

from . import PREVIEWS_BUCKET

LOGGER = logging.getLogger('intake')
MANIFEST = '_manifest.json'
_TYPES = {
    '.nii.gz': 'application/gzip',
    '.nii': 'application/octet-stream',
    '.gii': 'application/octet-stream',
    '.json': 'text/plain; charset=utf-8',
    '.tsv': 'text/plain; charset=utf-8',
    '.txt': 'text/plain; charset=utf-8',
    '.md': 'text/plain; charset=utf-8',
}
#: Viewable data (annexed, downloaded); the others are small git-tracked text files
DATA_SUFFIXES = ('.nii.gz', '.nii', '.gii')


def content_type(path: str) -> str | None:
    """The content type a file is served with, None if it is not published.

    >>> content_type('tpl-X_res-1_T1w.nii.gz')
    'application/gzip'
    >>> content_type('LICENSE')
    'text/plain; charset=utf-8'
    >>> content_type('evil.html') is None
    True
    """
    name = path.rsplit('/', 1)[-1]
    if name in ('LICENSE', 'CHANGES'):
        return 'text/plain; charset=utf-8'
    for suffix, kind in _TYPES.items():
        if name.endswith(suffix):
            return kind
    return None


class Store(Protocol):
    def read_manifest(self, template: str) -> dict[str, str]: ...

    def put(self, template: str, rel: str, source: Path, identity: str) -> None: ...

    def delete(self, template: str, rels: list[str]) -> None: ...

    def write_manifest(self, template: str, manifest: dict[str, str]) -> None: ...

    def templates(self) -> list[str]: ...

    def drop(self, template: str) -> None: ...

    def copy_to(self, template: str, rel: str, dest: Path) -> bool: ...


class DirStore:
    """A local folder (local runs and tests)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def read_manifest(self, template: str) -> dict[str, str]:
        path = self.root / template / MANIFEST
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def put(self, template: str, rel: str, source: Path, identity: str) -> None:
        dest = self.root / template / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)

    def delete(self, template: str, rels: list[str]) -> None:
        for rel in rels:
            (self.root / template / rel).unlink(missing_ok=True)

    def write_manifest(self, template: str, manifest: dict[str, str]) -> None:
        (self.root / template).mkdir(parents=True, exist_ok=True)
        (self.root / template / MANIFEST).write_text(
            json.dumps(manifest, indent=1, sort_keys=True)
        )

    def templates(self) -> list[str]:
        return sorted(p.name for p in self.root.glob('tpl-*') if p.is_dir())

    def drop(self, template: str) -> None:
        shutil.rmtree(self.root / template, ignore_errors=True)

    def copy_to(self, template: str, rel: str, dest: Path) -> bool:
        source = self.root / template / rel
        if not source.is_file():
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        return True


_TEMPLATE = re.compile(r'^tpl-[A-Za-z0-9]+$')


def object_key(template: str, rel: str = '') -> str:
    """``tpl-<ID>/<rel>``, refusing anything that could escape a template's folder.

    >>> object_key('tpl-Foo', 'cohort-1/x.nii.gz')
    'tpl-Foo/cohort-1/x.nii.gz'
    >>> object_key('../templateflow', 'x')
    Traceback (most recent call last):
    ...
    ValueError: refusing to write outside a template folder: '../templateflow'
    """
    if not _TEMPLATE.match(template):
        raise ValueError(f'refusing to write outside a template folder: {template!r}')
    parts = rel.split('/') if rel else []
    if any(part in ('', '.', '..') for part in parts) or rel.startswith('/'):
        raise ValueError(f'refusing an unsafe path: {rel!r}')
    return f'{template}/{rel}'


class S3Store:
    """The previews bucket, and only it.

    The credentials available to the workflow may also reach other buckets (e.g. the
    TemplateFlow Archive's): the store refuses any bucket but ``PREVIEWS_BUCKET``, and any
    key outside a ``tpl-<ID>/`` folder.
    """

    def __init__(self, bucket: str, client=None):
        if bucket != PREVIEWS_BUCKET:
            raise ValueError(
                f'refusing to write to {bucket!r}: only {PREVIEWS_BUCKET!r} is allowed'
            )
        if client is None:
            import boto3

            client = boto3.client('s3')
        self.bucket = bucket
        self.client = client

    def read_manifest(self, template: str) -> dict[str, str]:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=object_key(template, MANIFEST))[
                'Body'
            ]
            return json.loads(body.read())
        except Exception:  # noqa: BLE001 (missing or unreadable: upload everything again)
            return {}

    def put(self, template: str, rel: str, source: Path, identity: str) -> None:
        self.client.upload_file(
            str(source),
            self.bucket,
            object_key(template, rel),
            ExtraArgs={
                'ContentType': content_type(rel),
                'ContentDisposition': 'attachment',
                'CacheControl': 'no-cache',
                'Metadata': {'identity': identity[:1024]},
            },
        )

    def delete(self, template: str, rels: list[str]) -> None:
        keys = [{'Key': object_key(template, rel)} for rel in rels]
        for start in range(0, len(keys), 1000):
            self.client.delete_objects(
                Bucket=self.bucket, Delete={'Objects': keys[start : start + 1000]}
            )

    def write_manifest(self, template: str, manifest: dict[str, str]) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=object_key(template, MANIFEST),
            Body=json.dumps(manifest, indent=1, sort_keys=True).encode(),
            ContentType='application/json',
            CacheControl='no-cache',
        )

    def templates(self) -> list[str]:
        found = []
        paginator = self.client.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=self.bucket, Delimiter='/'):
            found += [p['Prefix'].rstrip('/') for p in page.get('CommonPrefixes', [])]
        return sorted(p for p in found if p.startswith('tpl-'))

    def copy_to(self, template: str, rel: str, dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.client.download_file(self.bucket, object_key(template, rel), str(dest))
        except Exception:  # noqa: BLE001 (no thumbnail then)
            return False
        return True

    def drop(self, template: str) -> None:
        paginator = self.client.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=self.bucket, Prefix=object_key(template)):
            keys = [{'Key': item['Key']} for item in page.get('Contents', [])]
            if keys:
                self.client.delete_objects(Bucket=self.bucket, Delete={'Objects': keys})


def plan_sync(current: dict[str, str], wanted: dict[str, str]) -> tuple[list[str], list[str]]:
    """``(to upload, to delete)`` given the published and the wanted identities.

    >>> plan_sync({'a': '1', 'b': '2'}, {'a': '1', 'b': '3', 'c': '4'})
    (['b', 'c'], [])
    >>> plan_sync({'a': '1', 'old': '2'}, {'a': '1'})
    ([], ['old'])
    """
    upload = sorted(rel for rel, ident in wanted.items() if current.get(rel) != ident)
    delete = sorted(rel for rel in current if rel not in wanted)
    return upload, delete
