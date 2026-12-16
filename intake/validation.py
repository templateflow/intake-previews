"""The TemplateFlow rules (``tfmgr validate``) on a submission, and the report of each run.

The intake (templateflow/actions-intake) refuses a template with errors under the strict
rules, so the previews check the same rules and tell the contributor what to fix. Names,
layout, metadata, tables, licenses and atlases are read from the clone; image content is
read only from downloads verified against their annex key (``content``), never through the
clone's symbolic links (see ``tfmanager.tree``). Images without verified content, and
those whose header declares more voxel data than ``MAX_IMAGE``, are not checked, and the
report says why.

The full report of a run (one section per template validated) goes to the summary of the
GitHub Actions run (``$GITHUB_STEP_SUMMARY``); each preview stores its status, counts and
the run's URL, and the page and the pull request comment link to that report.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
from pathlib import Path

LOGGER = logging.getLogger('intake')
MODE = 'strict'
LEVEL = 'content'
#: Images whose header declares more voxel data than this are not opened
MAX_IMAGE = 2 * 1000**3
#: Files whose content the content level reads
IMAGES = ('.nii.gz', '.nii', '.label.gii')
#: Keep the summary of a run below GitHub's limit (1 MiB per step)
SUMMARY_BUDGET = 900 * 1024
RULES_DOCS = 'https://www.templateflow.org/contributing/validation/'
#: The only reports linked: the summary of a GitHub Actions run of templateflow
REPORT_URL = re.compile(
    r'https://github\.com/templateflow/(?!\.+/)[A-Za-z0-9._-]+/actions/runs/\d+'
)
_RUN_ID = re.compile(r'^[0-9]+$')
_REPO = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')


def validator_version() -> str:
    import tfmanager

    return tfmanager.__version__


def is_image(path: str) -> bool:
    """Whether the content level reads the file.

    >>> is_image('tpl-X_res-1_T1w.nii.gz'), is_image('tpl-X_hemi-L_den-1k_dseg.label.gii')
    (True, True)
    >>> is_image('tpl-X_res-1_T1w.json'), is_image('tpl-X_hemi-L_den-1k_white.surf.gii')
    (False, False)
    """
    return path.endswith(IMAGES)


def declared_size(path: Path) -> int | None:
    """Bytes of voxel data a NIfTI header declares (None if the header cannot be read)."""
    import nibabel as nib

    try:
        header = nib.load(path).header
        voxels = 1
        for n in header.get_data_shape():
            voxels *= int(n)
        return voxels * header.get_data_dtype().itemsize
    except Exception:  # noqa: BLE001 (the image checks report unreadable images)
        return None


def _verified_tree(dest: Path, content: dict[str, Path], skipped: set[str]):
    """The clone, whose annexed images open from their verified downloads only."""
    from tfmanager.tree import DirectoryTree

    class VerifiedTree(DirectoryTree):
        def local_path(self, path: str) -> Path | None:
            if path in skipped:
                return None
            if path in content:
                return content[path]
            # Regular files in git (never links); annexed files without content: None
            return super().local_path(path)

    return VerifiedTree(dest, trusted=False)


def validate(
    dest: Path,
    content: dict[str, Path] | None = None,
    unavailable: dict[str, str] | None = None,
) -> dict | None:
    """Check the template at ``dest`` (``None`` if the validator failed).

    ``content`` maps the paths of annexed files to their downloads, verified against their
    annex key; ``unavailable`` says why other files have no content (for the report).

    Returns ``{'ruleset', 'mode', 'level', 'summary': {'error', 'warning', 'info'},
    'issues': [Issue], 'not_checked': {path: reason}}``, issues most severe first.
    """
    from tfmanager.ruleset import load_ruleset
    from tfmanager.tree import visible
    from tfmanager.validate import summary, validate_template
    from tfmanager.validate.core import sort_issues

    content = dict(content or {})
    unavailable = unavailable or {}
    skipped: dict[str, str] = {}
    tree = _verified_tree(dest, content, set())
    for path in visible(tree.files()):
        if not path.endswith(('.nii.gz', '.nii')):
            continue
        local = tree.local_path(path)
        size = declared_size(local) if local is not None else None
        if size is not None and size > MAX_IMAGE:
            skipped[path] = (
                f'its header declares {size / 1e9:.1f} GB of voxel data (images over '
                f'{MAX_IMAGE / 1e9:.0f} GB are not opened)'
            )
    tree = _verified_tree(dest, content, set(skipped))
    try:
        issues = validate_template(tree, mode=MODE, level=LEVEL)
    except Exception:  # a validator bug must not take the preview down
        LOGGER.exception('%s: could not be validated', dest.name)
        return None
    not_checked = {}
    for path in sorted(p for p in visible(tree.files()) if is_image(p)):
        if path in skipped:
            not_checked[path] = skipped[path]
        elif tree.local_path(path) is None:
            not_checked[path] = unavailable.get(path) or 'its content was not downloaded'
    return {
        'ruleset': load_ruleset().version,
        'mode': MODE,
        'level': LEVEL,
        'summary': summary(issues),
        'issues': list(sort_issues(issues)),
        'not_checked': not_checked,
    }


def status(validation: dict | None) -> str:
    """``pass`` (no errors), ``fail``, or ``not-run``."""
    if not validation:
        return 'not-run'
    return 'fail' if validation['summary'].get('error', 0) else 'pass'


def record(validation: dict | None, report_url: str | None, when: str, collector: str) -> dict:
    """What a preview keeps of its validation (and gives the gallery): status, counts, link.

    ``when`` (a UTC time) dates the report: run summaries expire, so old reports are
    validated again.
    """
    summary = (validation or {}).get('summary', {})
    return {
        'status': status(validation),
        'errors': summary.get('error', 0) if validation else None,
        'warnings': summary.get('warning', 0) if validation else None,
        'report_url': report_url if validation else None,
        'ruleset': (validation or {}).get('ruleset'),
        'mode': (validation or {}).get('mode'),
        'level': (validation or {}).get('level'),
        'summary': dict(summary),
        'not_checked': len((validation or {}).get('not_checked', {})),
        'validated': when,
        'validator': validator_version(),
        'collector': collector,
    }


def run_url(env: dict[str, str] | None = None) -> str | None:
    """The URL of the current GitHub Actions run, whose summary holds the reports.

    >>> run_url({'GITHUB_SERVER_URL': 'https://github.com',
    ...          'GITHUB_REPOSITORY': 'templateflow/intake-previews', 'GITHUB_RUN_ID': '42'})
    'https://github.com/templateflow/intake-previews/actions/runs/42'
    >>> run_url({}) is None
    True
    """
    env = os.environ if env is None else env
    server = env.get('GITHUB_SERVER_URL', '')
    repo = env.get('GITHUB_REPOSITORY', '')
    run = env.get('GITHUB_RUN_ID', '')
    if server != 'https://github.com' or not _REPO.match(repo) or not _RUN_ID.match(run):
        return None
    return f'{server}/{repo}/actions/runs/{run}'


# -- The report (Markdown, for the run summary) --------------------------------------------


def _plain(text, limit: int = 300, cell: bool = False) -> str:
    """Text from a submission (paths, messages) as inline code: no Markdown, no mentions.

    >>> print(_plain('a`b|c\\n@d', cell=True))
    `a'b\\|c @d`
    """
    text = str(text).replace('`', "'").replace('\n', ' ').replace('\r', ' ')[:limit]
    return '`' + (text.replace('|', '\\|') if cell else text) + '`'


def _neutral(issue):
    """The issue with every text from the submission quoted as code.

    The markdown reporter of tfmanager 26.0.1 writes paths and suggestions in code spans
    and messages as they are: messages are quoted here, backticks and line breaks taken out.
    """
    clean = lambda v: None if v is None else str(v).replace('`', "'").replace('\n', ' ')[:300]  # noqa: E731
    return dataclasses.replace(
        issue,
        message=_plain(issue.message),
        path=clean(issue.path),
        suggestion=clean(issue.suggestion),
    )


def _rules(issues, body: str) -> list[str]:
    """What each rule reported means, and how to fix it (if the reporter does not say)."""
    from tfmanager.ruleset import load_ruleset

    ruleset = load_ruleset()
    codes = sorted({i.code for i in issues if i.severity != 'info'})
    rules = []
    for code in codes:
        try:
            rules.append(ruleset.rule(code))
        except Exception:  # noqa: BLE001, S112 (an unknown code: nothing to explain)
            continue
    if not rules or all(r.summary and r.summary in body for r in rules):
        return []
    cell = lambda text: str(text or '').replace('|', '\\|').replace('\n', ' ')  # noqa: E731
    lines = ['', '| Rule | What it checks | How to fix it |', '|---|---|---|']
    for rule in rules:
        link = f'[{rule.code}]({RULES_DOCS}#{rule.code.lower()}) {rule.slug}'
        lines.append(f'| {link} | {cell(rule.summary)} | {cell(rule.fix)} |')
    return lines


def report(template: str, validation: dict | None, heading: str) -> str:
    """The section of the run summary for one template (``heading``: its title line)."""
    lines = [f'### {heading}', '']
    if validation is None:
        return '\n'.join([*lines, 'The validator could not run (see the log of this job).'])
    from tfmanager.validate import render

    issues = [_neutral(i) for i in validation['issues']]
    meta = {'ruleset': validation['ruleset'], 'mode': validation['mode']}
    body = render(issues, 'markdown', meta)
    lines += [body, *_rules(issues, body)]
    not_checked = validation['not_checked']
    if not_checked:
        n = len(not_checked)
        lines += [
            '',
            f'<details><summary>{n} image{"s" if n != 1 else ""} not checked</summary>',
            '',
            '| File | Why |',
            '|---|---|',
        ]
        lines += [
            f'| {_plain(p, cell=True)} | {_plain(why, cell=True)} |'
            for p, why in not_checked.items()
        ]
        lines += ['', '</details>']
    return '\n'.join(lines)


def _truncate(text: str, limit: int) -> str:
    """``text`` cut at a line break to fit ``limit`` bytes, saying so."""
    data = text.encode()
    if len(data) <= limit:
        return text
    note = (
        '\n\n*The rest of this report does not fit in the run summary: run '
        '`tfmgr validate --mode strict --level content` on the dataset for all of it.*'
    )
    keep = data[: max(0, limit - len(note.encode()) - 20)].decode(errors='ignore')
    keep = keep[: keep.rfind('\n')] if '\n' in keep else ''
    if keep.count('<details>') > keep.count('</details>'):
        keep += '\n\n</details>'
    return keep + note


def summary_page(sections: list[str], budget: int = SUMMARY_BUDGET) -> str:
    """The run summary: every section, the longest ones cut so that all fit ``budget``.

    >>> page = summary_page(['Q' * 50, 'B\\n' * 2000, 'Z' * 50], budget=1000)
    >>> len(page.encode()) <= 1000, page.count('Q'), page.count('Z'), 0 < page.count('B') < 500
    (True, 50, 50, True)
    """
    header = '## Validation of the submissions\n\n'
    remaining = budget - len(header.encode()) - 2 * len(sections)
    sizes = [len(s.encode()) for s in sections]
    allowed = [0] * len(sections)
    for n, i in enumerate(sorted(range(len(sections)), key=sizes.__getitem__)):
        allowed[i] = min(sizes[i], remaining // (len(sections) - n))
        remaining -= allowed[i]
    return header + '\n\n'.join(_truncate(s, a) for s, a in zip(sections, allowed, strict=True))
