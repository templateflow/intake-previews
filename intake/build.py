"""Build the previews: collect the submissions, publish their data, render the site."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import shutil
import stat
import urllib.request
from pathlib import Path

import tfgallery
from tfgallery.index import build_index
from tfgallery.sources import DatasetSource, annex_key_size, valid_path

from . import MARKER, SITE_URL, __version__
from .annex import annexed_files, clone, read_annex_branch, resolve_urls
from .fetch import FetchError, download
from .prs import Submission, open_submissions
from .publish import Store, content_type, plan_sync

LOGGER = logging.getLogger('intake')
MAX_FILE = 2 * 1000**3
MAX_TEMPLATE = 5 * 1000**3
#: Thumbnails are not rendered from images larger than this once decompressed
MAX_THUMB_SOURCE = 1000**3


def _sha256(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    digest = hashlib.sha256()
    with os.fdopen(fd, 'rb') as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return f'sha256:{digest.hexdigest()}'


def _tracked_files(dest: Path, template: str, annexed: dict[str, str]) -> dict[str, Path]:
    """Regular (git-tracked, non-annexed) files the page can use."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(dest):
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for name in filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(dest).as_posix()
            if name.startswith('.') or rel in annexed or not valid_path(template, rel):
                continue
            if stat.S_ISREG(os.lstat(path).st_mode) and content_type(rel):
                found[rel] = path
    return found


def publish_template(
    sub: Submission,
    dest: Path,
    store: Store,
    work: Path,
    max_file: int = MAX_FILE,
    max_template: int = MAX_TEMPLATE,
) -> tuple[list[str], dict[str, str]]:
    """Copy a submission's previewable files to the store. Returns (available, problems)."""
    template = sub.template
    annexed = annexed_files(dest, template)
    tracked = _tracked_files(dest, template, annexed)
    problems: dict[str, str] = {}
    wanted: dict[str, str] = {rel: _sha256(path) for rel, path in tracked.items()}
    budget = max_template
    for rel, key in sorted(annexed.items()):
        if not content_type(rel):
            problems[rel] = 'not needed by the viewer'
            continue
        size = annex_key_size(key) or 0
        if size > budget:
            problems[rel] = 'over the size budget of the preview'
            continue
        budget -= size
        wanted[rel] = key

    current = store.read_manifest(template)
    upload, delete = plan_sync(current, wanted)
    to_fetch = [rel for rel in upload if rel in annexed]
    info = read_annex_branch(dest)
    gin_guess = f'https://gin.g-node.org/{sub.user}/{template}' if sub.user else None
    urls, guesses = (
        resolve_urls({annexed[rel] for rel in to_fetch}, info, gin_guess)
        if to_fetch
        else ({}, frozenset())
    )
    published = {rel: ident for rel, ident in current.items() if wanted.get(rel) == ident}
    downloads = work / 'downloads' / template
    for rel in upload:
        if rel in tracked:
            store.put(template, rel, tracked[rel], wanted[rel])
            published[rel] = wanted[rel]
            continue
        key = annexed[rel]
        local = downloads / rel
        try:
            download(urls.get(key, []), key, local, max_file, guesses=guesses)
        except FetchError as error:
            problems[rel] = str(error)
            LOGGER.warning('%s: %s: %s', template, rel, error)
            continue
        store.put(template, rel, local, key)
        published[rel] = key
    stale = sorted(set(delete) | {rel for rel in current if rel in problems})
    if stale:
        store.delete(template, stale)
    store.write_manifest(template, published)
    return sorted(published), problems


def _deployed_manifest(site_url: str) -> dict | None:
    try:
        with urllib.request.urlopen(f'{site_url}/manifest.json', timeout=30) as response:  # noqa: S310
            return json.load(response)
    except Exception:  # noqa: BLE001 (first deployment, or the site is down: rebuild)
        return None


def _comment(
    sub: Submission, available: list[str], problems: dict[str, str], site_url: str
) -> str:
    """The PR comment: the preview link and what is missing from it."""
    code = lambda text: '`' + str(text).replace('`', "'").replace('\n', ' ')[:300] + '`'  # noqa: E731
    lines = [MARKER, f'### Preview of {code(sub.template)}', '']
    if sub.problem:
        lines += [f'The preview could not be built: {code(sub.problem)}', '']
    else:
        source = f'{sub.user}/{sub.template}@{(sub.commit or "")[:7]}'
        built = f'Built from {code(source)}: {len(available)} files in the preview.'
        lines += [f'**{site_url}/templates/{sub.id}/**', '', built]
        fetch = {rel: why for rel, why in problems.items() if why != 'not needed by the viewer'}
        if fetch:
            lines += ['', 'Not in the preview:', '']
            lines += [f'- {code(rel)}: {code(why)}' for rel, why in sorted(fetch.items())[:50]]
            if len(fetch) > 50:
                lines.append(f'- and {len(fetch) - 50} more')
    note = (
        '<sub>Updated automatically when the dataset changes. Previews are not part of the '
        'TemplateFlow Archive.</sub>'
    )
    lines += ['', note]
    return '\n'.join(lines)


def _home_page(subs: list[Submission], docs: Path) -> None:
    """The site's home page, with the submissions that could not be previewed."""
    page = docs / 'index.md'
    failed = [s for s in subs if s.problem]
    extra = ''
    if failed:
        items = '\n'.join(
            f'<li>{html.escape(s.template)} (<a href="{html.escape(s.pr_url)}">pull request '
            f'#{s.pr}</a>): {html.escape(s.problem or "")}</li>'
            for s in failed
        )
        extra = f'\n## Not previewed\n\n<ul>\n{items}\n</ul>\n'
    page.write_text(page.read_text() + extra)


def _thumbnail_sources(index: dict, store: Store, root: Path) -> None:
    """Local copies of the images thumbnails are rendered from (if small enough)."""
    import nibabel as nib

    for record in index['templates']:
        rel = record.get('thumbnail_source')
        if not rel:
            continue
        dest = root / f'tpl-{record["id"]}' / rel
        if not store.copy_to(f'tpl-{record["id"]}', rel, dest):
            continue
        if rel.endswith(('.nii', '.nii.gz')):
            try:
                header = nib.load(dest).header
                voxels = 1
                for n in header.get_data_shape():
                    voxels *= int(n)
                if voxels * header.get_data_dtype().itemsize > MAX_THUMB_SOURCE:
                    LOGGER.warning('%s: %s is too large for a thumbnail', record['id'], rel)
                    dest.unlink()
            except Exception:  # noqa: BLE001
                LOGGER.warning('%s: %s is not a readable NIfTI image', record['id'], rel)
                dest.unlink(missing_ok=True)


def build(
    site: Path,
    work: Path,
    store: Store,
    data_base_url: str,
    *,
    force: bool = False,
    site_url: str = SITE_URL,
    max_file: int = MAX_FILE,
    max_template: int = MAX_TEMPLATE,
) -> dict:
    """Build the site into ``site``. Returns ``{'changed': bool, 'comments': [...]}``."""
    from mkdocs.commands.build import build as mkdocs_build
    from mkdocs.config import load_config
    from tfgallery.thumbs import render_thumbnails

    subs = open_submissions()
    manifest = {
        'collector': __version__,
        'gallery': tfgallery.__version__,
        'templates': {s.template: {'pr': s.pr, 'commit': s.commit} for s in subs},
    }
    deployed = _deployed_manifest(site_url)
    if not force and deployed == manifest:
        LOGGER.warning('Nothing changed since the deployed site')
        return {'changed': False, 'comments': []}

    work.mkdir(parents=True, exist_ok=True)
    clones = work / 'clones'
    shutil.rmtree(clones, ignore_errors=True)
    clones.mkdir()
    available: dict[str, list[str]] = {}
    review: dict[str, dict] = {}
    comments = []
    previous = (deployed or {}).get('templates', {})
    for sub in subs:
        problems: dict[str, str] = {}
        files: list[str] = []
        if not sub.problem:
            dest = clones / sub.template
            try:
                commit = clone(sub.repo, sub.branch, dest)
                if commit != sub.commit:
                    LOGGER.warning('%s moved to %s while building', sub.template, commit)
                    sub.commit = commit
                files, problems = publish_template(sub, dest, store, work, max_file, max_template)
                available[sub.template] = files
            except Exception as error:
                LOGGER.exception('%s: could not be previewed', sub.template)
                sub.problem = f'{type(error).__name__}: {error}'[:300]
                shutil.rmtree(dest, ignore_errors=True)
        review[sub.template] = {
            'pr': sub.pr,
            'pr_url': sub.pr_url,
            'title': sub.title,
            'author': sub.author,
            'repo': sub.repo or None,
            'commit': sub.commit,
            'problems': problems,
        }
        if force or previous.get(sub.template, {}).get('commit') != sub.commit:
            comments.append({'pr': sub.pr, 'body': _comment(sub, files, problems, site_url)})
        manifest['templates'][sub.template] = {'pr': sub.pr, 'commit': sub.commit}

    # Previews of pull requests that were closed or merged
    for template in store.templates():
        if template not in available:
            LOGGER.warning('Removing the preview data of %s', template)
            store.drop(template)

    # The gallery: index, thumbnails, mkdocs
    project = work / 'project'
    shutil.rmtree(project, ignore_errors=True)
    shutil.copytree(Path(__file__).parent / 'site', project)
    data = project / 'gallery-data'
    source = DatasetSource(clones, data_base_url=data_base_url, available=available)
    index = build_index(source, data, citation_cache=work / 'citations.json', review=review)
    thumb_sources = work / 'thumb-sources'
    shutil.rmtree(thumb_sources, ignore_errors=True)
    _thumbnail_sources(index, store, thumb_sources)
    render_thumbnails(data / 'templates.json', data / 'thumbs', local_root=thumb_sources)
    _home_page(subs, project / 'docs')
    shutil.rmtree(site, ignore_errors=True)
    config = load_config(str(project / 'mkdocs.yml'), site_dir=str(site.resolve()), strict=True)
    mkdocs_build(config)
    (site / 'manifest.json').write_text(json.dumps(manifest, indent=1, sort_keys=True) + '\n')
    return {'changed': True, 'comments': comments}
