"""Build the previews: collect the submissions, publish their data, render the site."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import shutil
import stat
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import tfgallery
from tfgallery.index import build_index
from tfgallery.sources import DatasetSource, annex_key_size, valid_path

from . import MARKER, ONLINE_MARKER, PREVIEWS_BUCKET, SITE_URL, SUPERDATASET, __version__
from .annex import annexed_files, clone, read_annex_branch, resolve_urls
from .fetch import FetchError, download, verify
from .prs import Submission, open_submissions, pr_state
from .publish import Store, content_type, plan_sync
from .validation import (
    REPORT_URL,
    RULES_DOCS,
    is_image,
    report,
    summary_page,
    validate,
    validator_version,
)
from .validation import record as validation_record

LOGGER = logging.getLogger('intake')
MAX_FILE = 2 * 1000**3
MAX_TEMPLATE = 5 * 1000**3
#: Thumbnails are not rendered from images larger than this once decompressed
MAX_THUMB_SOURCE = 1000**3
NOT_NEEDED = 'not needed by the viewer'
#: Versions a deployed site was built with: when one changes, every preview is rebuilt
VERSIONS = ('collector', 'gallery', 'validator')
#: What a preview is built from
IDENTITY = ('pr', 'commit', 'annex')
TEMPLATE_NAME = re.compile(r'^tpl-[A-Za-z0-9]+$')
#: Waits before retrying a preview that could not be built (after 1, 2, 3+ failures)
BACKOFF = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
#: Fields of a record that describe a failure (the rest is the previous, working preview)
FAILURE = ('status', 'error', 'attempts', 'retry_after', 'tried')
#: Run summaries (the reports) expire after 90 days: previews are validated again before
REPORT_MAX_AGE = timedelta(days=80)
#: What the gallery shows of a validation (the page's mark and link)
GALLERY_VALIDATION = ('status', 'errors', 'warnings', 'report_url', 'ruleset', 'mode', 'summary')


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_stamp(value) -> datetime | None:
    """A time written by ``_stamp`` (None if it is not one).

    >>> _parse_stamp('2026-12-16T05:23:00Z').isoformat()
    '2026-12-16T05:23:00+00:00'
    >>> _parse_stamp('tomorrow') is None
    True
    """
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _code(text) -> str:
    """Inline code that cannot mention anyone, break out, or run long."""
    return '`' + str(text).replace('`', "'").replace('\n', ' ')[:300] + '`'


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
    downloads: dict[str, Path] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Copy a submission's previewable files to the store. Returns (available, problems).

    The files downloaded (each verified against its annex key) stay in
    ``<work>/downloads/<template>/``, listed in ``downloads`` (path: local copy), for the
    content checks; the caller deletes them.
    """
    template = sub.template
    annexed = annexed_files(dest, template)
    tracked = _tracked_files(dest, template, annexed)
    problems: dict[str, str] = {}
    wanted: dict[str, str] = {rel: _sha256(path) for rel, path in tracked.items()}
    budget = max_template
    for rel, key in sorted(annexed.items()):
        if not content_type(rel):
            problems[rel] = NOT_NEEDED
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
    folder = work / 'downloads' / template
    shutil.rmtree(folder, ignore_errors=True)
    for rel in upload:
        if rel in tracked:
            store.put(template, rel, tracked[rel], wanted[rel])
            published[rel] = wanted[rel]
            continue
        key = annexed[rel]
        local = folder / rel
        try:
            download(urls.get(key, []), key, local, max_file, guesses=guesses)
        except FetchError as error:
            problems[rel] = str(error)
            LOGGER.warning('%s: %s: %s', template, rel, error)
            continue
        if downloads is not None:
            downloads[rel] = local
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


def _rules_section(validation: dict | None) -> list[str]:
    """The comment's report of the TemplateFlow rules: a mark, and a link to the full report.

    ``validation`` is the preview's record (``validation.record``); the full list of
    issues is in the summary of the run that validated it (``report_url``).
    """
    lines = ['', '#### TemplateFlow rules', '']
    status = (validation or {}).get('status')
    if status not in ('pass', 'fail'):
        return [*lines, 'The rules could not be checked (see the run log).']
    url = validation.get('report_url')
    link = f' ([full report]({url}))' if isinstance(url, str) and REPORT_URL.fullmatch(url) else ''
    errors, warnings = validation.get('errors') or 0, validation.get('warnings') or 0
    counted = f'{warnings} warning{"s" if warnings != 1 else ""}'
    if status == 'pass':
        lines.append(f':white_check_mark: **Validation passed**: no errors, {counted}{link}.')
    else:
        counted = f'{errors} error{"s" if errors != 1 else ""}, {counted}'
        lines.append(f':x: **{counted}**, which the intake refuses{link}.')
    level = 'with' if validation.get('level') == 'content' else 'without'
    skipped = validation.get('not_checked') or 0
    images = (
        f'; {skipped} image{"s" if skipped != 1 else ""} not checked (the report says why)'
        if skipped
        else ''
    )
    how = (
        f'Rule set {_code(validation.get("ruleset") or "?")}, '
        f'{validation.get("mode") or "strict"} mode, {level} the image data{images}. '
        f'[What each rule means]({RULES_DOCS}).'
    )
    return [*lines, '', how]


def _comment(
    sub: Submission,
    available: list[str],
    problems: dict[str, str],
    site_url: str,
    validation: dict | None = None,
    failure: dict | None = None,
) -> str:
    """The PR comment: the preview link, what is missing from it, and the rules report.

    ``failure`` (the template's record, when it could not be built) says when it is
    tried again.
    """
    code = _code
    lines = [MARKER, f'### Preview of {code(sub.template)}', '']
    if sub.problem:
        lines += [f'The preview could not be built: {code(sub.problem)}', '']
        if failure and failure.get('retry_after'):
            n = failure.get('attempts', 1)
            retry = (
                f'It is tried again automatically after {failure["retry_after"]} '
                f'({n} failed attempt{"s" if n != 1 else ""} so far).'
            )
            lines += [retry, '']
    else:
        source = f'{sub.user}/{sub.template}@{(sub.commit or "")[:7]}'
        built = f'Built from {code(source)}: {len(available)} files in the preview.'
        lines += [f'**{site_url}/templates/{sub.id}/**', '', built]
        fetch = {rel: why for rel, why in problems.items() if why != NOT_NEEDED}
        if fetch:
            lines += ['', 'Not in the preview:', '']
            lines += [f'- {code(rel)}: {code(why)}' for rel, why in sorted(fetch.items())[:50]]
            if len(fetch) > 50:
                lines.append(f'- and {len(fetch) - 50} more')
        lines += _rules_section(validation)
    note = (
        '<sub>Updated automatically when the dataset changes. Previews are not part of the '
        'TemplateFlow Archive.</sub>'
    )
    lines += ['', note]
    return '\n'.join(lines)


def _online(sub: Submission, available: list[str], missing: int, site_url: str) -> str | None:
    """The comment announcing that this version of the preview is online (None if not built).

    Its marker carries the version (the dataset's two heads and the number of files missing
    from the preview), so it is posted once per version, however often the site is rebuilt.
    """
    if sub.problem or not available:
        return None
    identity = json.dumps({**_identity(sub), 'missing': missing}, sort_keys=True)
    version = hashlib.sha256(identity.encode()).hexdigest()[:16]
    source = f'{sub.user}/{sub.template}@{(sub.commit or "")[:7]}'
    return '\n'.join(
        [
            f'{ONLINE_MARKER} {version} -->',
            f'The preview of {_code(sub.template)} is online: **{site_url}/templates/{sub.id}/**',
            '',
            f'Built from {_code(source)}.',
        ]
    )


def _home_page(docs: Path, failed: list[tuple[Submission, dict]], held: dict, dupes) -> None:
    """The site's home page, with the submissions that are not previewed, and why.

    ``failed``: the submissions that could not be built, with their record; ``held``: the
    previews whose pull request is no longer listed (kept until it is closed); ``dupes``:
    pull requests proposing a template that an earlier one proposes.
    """
    page = docs / 'index.md'
    esc = html.escape
    items = []
    for sub, record in failed:
        retry = record.get('retry_after')
        when = f' Tried again after {esc(retry)}.' if retry else ''
        items.append(
            f'<li>{esc(sub.template)} (<a href="{esc(sub.pr_url)}">pull request #{sub.pr}</a>): '
            f'{esc((sub.problem or "").rstrip("."))}.{when}</li>'
        )
    for template, record in sorted(held.items()):
        pr = record.get('pr')
        link = (
            f'<a href="https://github.com/{SUPERDATASET}/pull/{pr}">pull request #{pr}</a>'
            if isinstance(pr, int)
            else 'no pull request'
        )
        items.append(
            f'<li>{esc(template)} ({link}): no longer listed among the open intake pull '
            'requests. Its data are kept until the pull request is closed.</li>'
        )
    extra = ''
    if items:
        extra += '\n## Not previewed\n\n<ul>\n' + '\n'.join(items) + '\n</ul>\n'
    if dupes:
        rows = '\n'.join(
            f'<li>{esc(sub.template)}: <a href="{esc(sub.pr_url)}">pull request #{sub.pr}</a> '
            f'also proposes it; the preview shows pull request #{sub.duplicate_of}.</li>'
            for sub in dupes
        )
        extra += f'\n## Proposed more than once\n\n<ul>\n{rows}\n</ul>\n'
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


def plan(site_url: str = SITE_URL, force: bool = False) -> dict:
    """What a build would do: the open submissions, compared with the deployed site.

    Returns ``{'changed', 'manifest', 'deployed', 'subs', 'held', 'closed', 'summary'}``.
    ``manifest`` holds what each preview is built from (the plan a reviewer approves);
    ``held`` the deployed records of previews whose pull request is no longer listed but
    not closed either (kept as they are); ``closed`` the previews whose pull request is
    closed (their data are deleted); ``summary`` is the Markdown a reviewer reads before
    approving the upload.
    """
    now = _now()
    subs = open_submissions()
    previewed = [s for s in subs if not s.duplicate_of]
    deployed = _deployed_manifest(site_url)
    before = _records(deployed)
    # A preview whose pull request is not listed is deleted only once GitHub says, for that
    # pull request, that it is closed (a listing can miss it, or fail)
    held, closed = {}, []
    for template in sorted(set(before) - {s.template for s in previewed}):
        if pr_state(before[template].get('pr')) == 'closed':
            closed.append(template)
        else:
            held[template] = before[template]
    manifest = {
        'collector': __version__,
        'gallery': tfgallery.__version__,
        'validator': validator_version(),
        'templates': {
            **{s.template: _identity(s) for s in previewed},
            **{t: {k: record.get(k) for k in IDENTITY} for t, record in held.items()},
        },
        'duplicates': _duplicates(subs),
    }
    changes = {s.template: _change(_identity(s), before.get(s.template), now) for s in previewed}
    changed = (
        force
        or _versions_changed(deployed, manifest)
        or any(due for due, _ in changes.values())
        or bool(closed)
        or (deployed or {}).get('duplicates', {}) != manifest['duplicates']
    )
    return {
        'changed': bool(changed),
        'manifest': manifest,
        'deployed': deployed,
        'subs': subs,
        'held': held,
        'closed': closed,
        'summary': plan_summary(subs, deployed, manifest, changed, changes, held, closed),
    }


def _records(deployed: dict | None) -> dict[str, dict]:
    """The records of the deployed manifest (only well-formed template names are kept).

    >>> _records({'templates': {'tpl-A': {'pr': 1}, '../x': {}, 'tpl-B': 'odd'}})
    {'tpl-A': {'pr': 1}}
    """
    templates = (deployed or {}).get('templates')
    return {
        t: record
        for t, record in (templates.items() if isinstance(templates, dict) else [])
        if isinstance(t, str) and TEMPLATE_NAME.match(t) and isinstance(record, dict)
    }


def _identity(sub: Submission) -> dict:
    """What a preview is built from: the pull request and the dataset's two branch heads."""
    return {'pr': sub.pr, 'commit': sub.commit, 'annex': sub.annex}


def _same_identity(a: dict | None, b: dict | None) -> bool:
    return {k: (a or {}).get(k) for k in IDENTITY} == {k: (b or {}).get(k) for k in IDENTITY}


def _duplicates(subs: list[Submission]) -> dict[str, list[int]]:
    """``{template: [pull requests]}`` of the later pull requests proposing a template."""
    found: dict[str, list[int]] = {}
    for sub in subs:
        if sub.duplicate_of:
            found.setdefault(sub.template, []).append(sub.pr)
    return {t: sorted(prs) for t, prs in sorted(found.items())}


def _versions_changed(deployed: dict | None, manifest: dict) -> bool:
    return not deployed or any(deployed.get(k) != manifest[k] for k in VERSIONS)


def _same_build(approved: dict | None, manifest: dict) -> bool:
    """Whether ``approved`` (a plan) and ``manifest`` build the same previews."""
    if not approved or _versions_changed(approved, manifest):
        return False
    before = approved.get('templates', {})
    return (
        set(before) == set(manifest['templates'])
        and all(_same_identity(before[t], ident) for t, ident in manifest['templates'].items())
        and approved.get('duplicates', {}) == manifest.get('duplicates', {})
    )


def _change(ident: dict, old: dict | None, now: datetime) -> tuple[bool, str]:
    """Whether a preview is due to be built, and why (for the plan).

    ``old`` is the deployed record: a preview that could not be built is retried once its
    wait is over, or as soon as its pull request or dataset changes.
    """
    if not old:
        return True, 'new'
    if old.get('status') == 'failed':
        attempts = old.get('attempts', 1)
        failed = f'failed {attempts} time{"s" if attempts != 1 else ""}'
        if not _same_identity(old.get('tried'), ident):
            return True, f'{failed}, changed since: retry'
        retry = _parse_stamp(old.get('retry_after'))
        if retry and now < retry:
            return False, f'{failed}, next retry after {old["retry_after"]}'
        return True, f'{failed}: retry'
    if old.get('commit') != ident['commit']:
        was = old.get('commit') or ''
        return True, f'updated (was {was[:7]})' if was else 'updated'
    if old.get('pr') != ident['pr']:
        return True, f'now proposed by #{ident["pr"]}'
    if old.get('annex') != ident['annex']:
        return True, 'data locations updated (git-annex branch)'
    missing = old.get('missing')
    if isinstance(missing, int) and missing > 0:
        return True, f'retry {missing} files that could not be downloaded'
    if not isinstance(old.get('validation'), dict):
        return True, 'validate (no report yet)'
    if _stale(old['validation'], now):
        return True, f'validate again (report older than {REPORT_MAX_AGE.days} days)'
    return False, 'unchanged'


def _stale(validation: dict | None, now: datetime) -> bool:
    """Whether a preview's report is older than ``REPORT_MAX_AGE`` (or undated)."""
    when = _parse_stamp((validation or {}).get('validated'))
    return when is None or now - when > REPORT_MAX_AGE


def _reusable(old: dict | None, ident: dict, downloaded: bool, now: datetime) -> dict | None:
    """The previous validation of a preview, if it still holds (else None).

    It holds when nothing it checked changed: the same dataset and pull request, no new
    downloads, the same validator and collector, and a report that has not expired.
    """
    validation = (old or {}).get('validation')
    if (
        (old or {}).get('status') != 'ok'
        or not isinstance(validation, dict)
        or downloaded
        or not _same_identity(old, ident)
        or validation.get('validator') != validator_version()
        or validation.get('collector') != __version__
        or _stale(validation, now)
    ):
        return None
    return validation


def _content(
    sub: Submission,
    dest: Path,
    store: Store,
    work: Path,
    files: list[str],
    downloads: dict[str, Path],
    problems: dict[str, str],
) -> tuple[dict[str, Path], dict[str, str]]:
    """Verified content of the images, for the content checks, and why others have none.

    The images downloaded by this run, and those published by earlier runs, read back
    from the store and checked against their annex key again.
    """
    annexed = annexed_files(dest, sub.template)
    content = {rel: path for rel, path in downloads.items() if is_image(rel)}
    unavailable = dict(problems)
    folder = work / 'downloads' / sub.template
    for rel in files:
        if rel in content or rel not in annexed or not is_image(rel):
            continue
        local = folder / rel
        if store.copy_to(sub.template, rel, local) and verify(local, annexed[rel]):
            content[rel] = local
        else:
            local.unlink(missing_ok=True)
            unavailable[rel] = 'its published copy could not be read back and verified'
    return content, unavailable


def plan_summary(
    subs: list[Submission],
    deployed: dict | None,
    manifest: dict,
    changed: bool,
    changes: dict[str, tuple[bool, str]] | None = None,
    held: dict | None = None,
    closed: list[str] | None = None,
) -> str:
    """The plan in Markdown (only validated identifiers, logins and commits appear in it)."""
    lines = ['## Intake previews: plan', '']
    if not changed:
        return '\n'.join(
            [*lines, 'Nothing changed since the deployed site: nothing to upload.', '']
        )
    lines += ['| Template | Pull request | Dataset | Change |', '|---|---|---|---|']
    for sub in subs:
        commit = (sub.commit or '')[:7]
        _, change = (changes or {}).get(sub.template, (True, ''))
        if sub.duplicate_of:
            change = f'not previewed: #{sub.duplicate_of} proposes it too'
        elif sub.problem:
            change = f'cannot be previewed (see the run log); {change}'
        dataset = f'`{sub.user}/{sub.template}@{commit}`' if sub.user else '-'
        lines.append(f'| `{sub.template}` | [#{sub.pr}]({sub.pr_url}) | {dataset} | {change} |')
    if held:
        lines += [
            '',
            'Pull requests not listed but not closed (their previews are kept as they are): '
            + ', '.join(f'`{t}`' for t in sorted(held)),
        ]
    if closed:
        lines += [
            '',
            'Pull requests closed or merged (their preview data are deleted): '
            + ', '.join(f'`{t}`' for t in closed),
        ]
    if _versions_changed(deployed, manifest):
        rebuilt = (
            f'Collector {manifest["collector"]}, gallery {manifest["gallery"]}, '
            f'validator {manifest["validator"]}'
        )
        lines += ['', f'{rebuilt}: every preview is rebuilt.']
    approve = (
        'Approving the `previews-upload` deployment uploads the data of these submissions to '
        f'`s3://{PREVIEWS_BUCKET}` (and nowhere else) and redeploys the site.'
    )
    lines += ['', approve, '']
    return '\n'.join(lines)


class PlanChanged(RuntimeError):
    """The submissions changed between the approved plan and the upload."""


def _failed(old: dict | None, sub: Submission, error: str, now: datetime) -> dict:
    """The record of a preview that could not be built: the previous one, marked failed.

    The previous record (what the published data were built from) is kept, so that the
    data stay and the preview is retried: after 1, 6, then every 24 hours.
    """
    record = {k: v for k, v in (old or {}).items() if k not in FAILURE}
    attempts = (old or {}).get('attempts', 0) if (old or {}).get('status') == 'failed' else 0
    attempts = (attempts if isinstance(attempts, int) else 0) + 1
    wait = BACKOFF[min(attempts, len(BACKOFF)) - 1]
    record.update(
        pr=sub.pr,
        status='failed',
        error=error[:300],
        attempts=attempts,
        retry_after=_stamp(now + wait),
        tried=_identity(sub),
    )
    return record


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
    approved: dict | None = None,
    report_url: str | None = None,
) -> dict:
    """Build the site into ``site``. Returns ``{'changed', 'comments', 'report'}``.

    With ``approved`` (the manifest of the plan a reviewer approved), the build refuses to
    run if the submissions changed since: nothing is uploaded that was not reviewed.

    Each submission is validated at the content level, on its downloads verified against
    their annex keys. ``report`` is the full report (Markdown, one section per template
    validated by this run) for the summary of the run at ``report_url``, which each
    preview links. A preview whose dataset did not change keeps its validation, and its
    link to an earlier run, until that report is ``REPORT_MAX_AGE`` old.

    A submission that cannot be built (its dataset cannot be found or cloned, or its data
    cannot be published) keeps its published data and its previous record, marked
    ``failed``; it is retried after a wait (``BACKOFF``), or as soon as it changes. Data
    are deleted only for pull requests that GitHub says are closed.
    """
    from mkdocs.commands.build import build as mkdocs_build
    from mkdocs.config import load_config
    from tfgallery.thumbs import render_thumbnails

    current = plan(site_url, force)
    subs, manifest = current['subs'], current['manifest']
    if approved is not None and not _same_build(approved, manifest):
        raise PlanChanged(
            'The submissions changed after the plan was approved: nothing was uploaded. '
            'Run the workflow again to review the new plan.'
        )
    if not current['changed']:
        LOGGER.warning('Nothing changed since the deployed site')
        return {'changed': False, 'comments': [], 'report': ''}

    now = _now()
    before = _records(current['deployed'])
    work.mkdir(parents=True, exist_ok=True)
    clones = work / 'clones'
    shutil.rmtree(clones, ignore_errors=True)
    clones.mkdir()
    available: dict[str, list[str]] = {}
    review: dict[str, dict] = {}
    records: dict[str, dict] = dict(current['held'])
    failed: list[tuple[Submission, dict]] = []
    comments = []
    sections = []
    for sub in subs:
        if sub.duplicate_of:
            comments.append(
                {'pr': sub.pr, 'body': _comment(sub, [], {}, site_url), 'online': None}
            )
            continue
        old = before.get(sub.template)
        due, _ = _change(_identity(sub), old, now)
        if old and old.get('status') == 'failed' and not due and not force:
            # Still waiting before the next attempt: the record and the data stay as they are
            sub.problem = sub.problem or old.get('error') or 'could not be built'
            records[sub.template] = old
            failed.append((sub, old))
            body = _comment(sub, [], {}, site_url, failure=old)
            comments.append({'pr': sub.pr, 'body': body, 'online': None})
            continue
        dest = clones / sub.template
        problems: dict[str, str] = {}
        files: list[str] = []
        downloads: dict[str, Path] = {}
        try:
            if sub.problem:
                raise _NotFound(sub.problem)
            commit = clone(sub.repo, sub.branch, dest)
            if commit != sub.commit:
                LOGGER.warning('%s moved to %s while building', sub.template, commit)
                sub.commit = commit
            files, problems = publish_template(
                sub, dest, store, work, max_file, max_template, downloads
            )
            checked = _reusable(old, _identity(sub), bool(downloads), now)
            if checked is None:
                content, unavailable = _content(sub, dest, store, work, files, downloads, problems)
                result = validate(dest, content, unavailable)
                checked = validation_record(result, report_url, _stamp(now), __version__)
                sections.append(report(sub.template, result, _heading(sub)))
        except Exception as error:
            if not isinstance(error, _NotFound):
                LOGGER.exception('%s: could not be previewed', sub.template)
                sub.problem = f'{type(error).__name__}: {error}'[:300]
            shutil.rmtree(dest, ignore_errors=True)
            record = _failed(old, sub, sub.problem, now)
            records[sub.template] = record
            failed.append((sub, record))
            body = _comment(sub, [], {}, site_url, failure=record)
            comments.append({'pr': sub.pr, 'body': body, 'online': None})
            continue
        finally:
            # Verified downloads are kept only while the template is validated
            shutil.rmtree(work / 'downloads' / sub.template, ignore_errors=True)
        available[sub.template] = files
        review[sub.template] = {
            'pr': sub.pr,
            'pr_url': sub.pr_url,
            'title': sub.title,
            'author': sub.author,
            'repo': sub.repo or None,
            'commit': sub.commit,
            'problems': problems,
            'validation': {k: checked.get(k) for k in GALLERY_VALIDATION},
        }
        missing = sum(1 for why in problems.values() if why != NOT_NEEDED)
        # Every submission's comments: posting them changes only what differs on the PR
        comments.append(
            {
                'pr': sub.pr,
                'body': _comment(sub, files, problems, site_url, checked),
                'online': _online(sub, files, missing, site_url),
            }
        )
        # Files that could not be downloaded are retried by the next runs
        records[sub.template] = {
            **_identity(sub),
            'missing': missing,
            'status': 'ok',
            'validation': checked,
        }

    # Previews of pull requests that GitHub says are closed (or merged)
    for template in current['closed']:
        LOGGER.warning('Removing the preview data of %s (pull request closed)', template)
        store.drop(template)
    orphans = sorted(set(store.templates()) - set(records) - set(current['closed']))
    if orphans:
        LOGGER.warning('Data without a known pull request (kept): %s', ', '.join(orphans))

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
    dupes = [s for s in subs if s.duplicate_of]
    _home_page(project / 'docs', failed, current['held'], dupes)
    shutil.rmtree(site, ignore_errors=True)
    config = load_config(str(project / 'mkdocs.yml'), site_dir=str(site.resolve()), strict=True)
    mkdocs_build(config)
    deployed = {**manifest, 'templates': dict(sorted(records.items()))}
    (site / 'manifest.json').write_text(json.dumps(deployed, indent=1, sort_keys=True) + '\n')
    return {
        'changed': True,
        'comments': comments,
        'report': summary_page(sections) if sections else '',
    }


def _heading(sub: Submission) -> str:
    """The title of a template's section of the run summary (validated names only)."""
    source = f'{sub.user}/{sub.template}@{(sub.commit or "")[:7]}'
    return f'{sub.template}: [pull request #{sub.pr}]({sub.pr_url}), `{source}`'


class _NotFound(Exception):
    """The submission's dataset could not be found (``Submission.problem`` says why)."""
