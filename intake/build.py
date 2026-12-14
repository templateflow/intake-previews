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
from pathlib import Path

import tfgallery
from tfgallery.index import build_index
from tfgallery.sources import DatasetSource, annex_key_size, valid_path

from . import MARKER, ONLINE_MARKER, PREVIEWS_BUCKET, SITE_URL, __version__
from .annex import annexed_files, clone, read_annex_branch, resolve_urls
from .fetch import FetchError, download
from .prs import Submission, open_submissions
from .publish import Store, content_type, plan_sync
from .validation import validate, validator_version

LOGGER = logging.getLogger('intake')
MAX_FILE = 2 * 1000**3
MAX_TEMPLATE = 5 * 1000**3
#: Thumbnails are not rendered from images larger than this once decompressed
MAX_THUMB_SOURCE = 1000**3
NOT_NEEDED = 'not needed by the viewer'
RULES_DOCS = 'https://www.templateflow.org/contributing/validation/'
#: Issues listed in a PR comment (the table counts all of them)
MAX_LISTED = 30
#: Versions a deployed site was built with: when one changes, every preview is rebuilt
VERSIONS = ('collector', 'gallery', 'validator')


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


def _rules_section(validation: dict | None) -> list[str]:
    """The comment's report of the TemplateFlow rules (``tfmgr validate --mode strict``)."""
    lines = ['', '#### TemplateFlow rules', '']
    if validation is None:
        return [*lines, 'The rules could not be checked (see the run log).']
    counts = validation['summary']
    errors, warnings = counts.get('error', 0), counts.get('warning', 0)
    status = (
        f'**{errors} error{"s" if errors != 1 else ""}**, which the intake refuses'
        if errors
        else 'No errors'
    )
    lines.append(
        f'{status}; {warnings} warning{"s" if warnings != 1 else ""} '
        f'(rule set {_code(validation["ruleset"])}, {validation["mode"]} mode, without '
        f'the image data). [What each rule means]({RULES_DOCS}).'
    )
    issues = [
        i
        for i in validation['issues']
        if re.fullmatch(r'TF[0-9]{3}', i.get('code', ''))
        and re.fullmatch(r'[a-z0-9-]+', i.get('slug', ''))
        and i.get('severity') in ('error', 'warning')
    ]
    if not issues:
        return lines
    rules: dict[tuple[str, str, str], int] = {}
    for i in issues:
        rule = (i['severity'], i['code'], i['slug'])
        rules[rule] = rules.get(rule, 0) + 1
    lines += ['', '| Rule | Severity | Files |', '|---|---|---|']
    for (severity, code, slug), n in sorted(rules.items()):
        lines.append(f'| [{code}]({RULES_DOCS}#{code.lower()}) {slug} | {severity} | {n} |')
    lines += ['', '<details><summary>Issues</summary>', '']
    for i in issues[:MAX_LISTED]:
        hint = f' Suggested: {_code(i["suggestion"])}' if i.get('suggestion') else ''
        where = _code(i.get('path') or i.get('template') or '')
        lines.append(f'- {i["code"]} {where}: {_code(i.get("message", ""))}{hint}')
    if len(issues) > MAX_LISTED:
        lines.append(f'- and {len(issues) - MAX_LISTED} more')
    lines += ['', '</details>']
    return lines


def _comment(
    sub: Submission,
    available: list[str],
    problems: dict[str, str],
    site_url: str,
    validation: dict | None = None,
) -> str:
    """The PR comment: the preview link, what is missing from it, and the rules report."""
    code = _code
    lines = [MARKER, f'### Preview of {code(sub.template)}', '']
    if sub.problem:
        lines += [f'The preview could not be built: {code(sub.problem)}', '']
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


def plan(site_url: str = SITE_URL, force: bool = False) -> dict:
    """What a build would do: the open submissions, compared with the deployed site.

    Returns ``{'changed', 'manifest', 'deployed', 'subs', 'summary'}``; ``summary`` is the
    Markdown a reviewer reads before approving the upload.
    """
    subs = open_submissions()
    manifest = {
        'collector': __version__,
        'gallery': tfgallery.__version__,
        'validator': validator_version(),
        'templates': {s.template: _identity(s) for s in subs},
    }
    deployed = _deployed_manifest(site_url)
    changed = force or not _same_build(deployed, manifest) or bool(_retries(deployed, manifest))
    return {
        'changed': changed,
        'manifest': manifest,
        'deployed': deployed,
        'subs': subs,
        'summary': plan_summary(subs, deployed, manifest, changed),
    }


def _identity(sub: Submission) -> dict:
    """What a preview is built from: the pull request and the dataset's two branch heads."""
    return {'pr': sub.pr, 'commit': sub.commit, 'annex': sub.annex}


def _same_build(deployed: dict | None, manifest: dict) -> bool:
    """Whether the deployed site was built from the same submissions and versions."""
    if not deployed:
        return False
    if any(deployed.get(k) != manifest[k] for k in VERSIONS):
        return False
    before = deployed.get('templates', {})
    keys = ('pr', 'commit', 'annex')
    return set(before) == set(manifest['templates']) and all(
        {k: before[t].get(k) for k in keys} == {k: ident.get(k) for k in keys}
        for t, ident in manifest['templates'].items()
    )


def _retries(deployed: dict | None, manifest: dict) -> dict[str, int]:
    """Open submissions whose deployed preview misses files (downloads to retry)."""
    before = (deployed or {}).get('templates', {})
    return {
        t: before[t]['missing']
        for t in manifest['templates']
        if isinstance(before.get(t, {}).get('missing'), int) and before[t]['missing'] > 0
    }


def plan_summary(
    subs: list[Submission], deployed: dict | None, manifest: dict, changed: bool
) -> str:
    """The plan in Markdown (only validated identifiers, logins and commits appear in it)."""
    before = (deployed or {}).get('templates', {})
    lines = ['## Intake previews: plan', '']
    if not changed:
        return '\n'.join(
            [*lines, 'Nothing changed since the deployed site: nothing to upload.', '']
        )
    lines += ['| Template | Pull request | Dataset | Change |', '|---|---|---|---|']
    retries = _retries(deployed, manifest)
    for sub in subs:
        old = before.get(sub.template, {})
        commit = (sub.commit or '')[:7]
        if sub.problem:
            change = 'cannot be previewed (see the run log)'
        elif not old.get('commit'):
            change = 'new'
        elif old['commit'] != sub.commit:
            change = f'updated (was {old["commit"][:7]})'
        elif old.get('annex') != sub.annex:
            change = 'data locations updated (git-annex branch)'
        elif sub.template in retries:
            change = f'retry {retries[sub.template]} files that could not be downloaded'
        else:
            change = 'unchanged'
        dataset = f'`{sub.user}/{sub.template}@{commit}`' if sub.user else '-'
        lines.append(f'| `{sub.template}` | [#{sub.pr}]({sub.pr_url}) | {dataset} | {change} |')
    gone = sorted(set(before) - set(manifest['templates']))
    if gone:
        lines += [
            '',
            'Pull requests closed or merged (their preview data are deleted): '
            + ', '.join(f'`{t}`' for t in gone),
        ]
    if any((deployed or {}).get(k) != manifest[k] for k in VERSIONS):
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
) -> dict:
    """Build the site into ``site``. Returns ``{'changed': bool, 'comments': [...]}``.

    With ``approved`` (the manifest of the plan a reviewer approved), the build refuses to
    run if the submissions changed since: nothing is uploaded that was not reviewed.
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
        return {'changed': False, 'comments': []}

    work.mkdir(parents=True, exist_ok=True)
    clones = work / 'clones'
    shutil.rmtree(clones, ignore_errors=True)
    clones.mkdir()
    available: dict[str, list[str]] = {}
    review: dict[str, dict] = {}
    comments = []
    for sub in subs:
        problems: dict[str, str] = {}
        files: list[str] = []
        validation = None
        if not sub.problem:
            dest = clones / sub.template
            try:
                commit = clone(sub.repo, sub.branch, dest)
                if commit != sub.commit:
                    LOGGER.warning('%s moved to %s while building', sub.template, commit)
                    sub.commit = commit
                validation = validate(dest)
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
            'validation': (
                {k: validation[k] for k in ('ruleset', 'mode', 'summary')} if validation else None
            ),
        }
        missing = sum(1 for why in problems.values() if why != NOT_NEEDED)
        # Every submission's comments: posting them changes only what differs on the PR
        comments.append(
            {
                'pr': sub.pr,
                'body': _comment(sub, files, problems, site_url, validation),
                'online': _online(sub, files, missing, site_url),
            }
        )
        # Files that could not be downloaded are retried by the next runs
        manifest['templates'][sub.template] = {**_identity(sub), 'missing': missing}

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
