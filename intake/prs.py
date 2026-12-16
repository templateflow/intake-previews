"""The templates proposed in open pull requests on the superdataset."""

from __future__ import annotations

import base64
import logging
import re
import tomllib
from dataclasses import asdict, dataclass

from . import INTAKE_BRANCH, SUPERDATASET
from .github import api, paginate

LOGGER = logging.getLogger('intake')
#: The only change an intake pull request makes
INTAKE_FILE = re.compile(r'^tpl-([A-Za-z0-9]+)\.toml$')
#: GitHub logins: alphanumerics and single inner hyphens, at most 39 characters
LOGIN = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$')
_SHA = re.compile(r'^[0-9a-f]{40}$')
_MAX_TOML = 4096


@dataclass
class Submission:
    """One proposed template."""

    template: str  # tpl-<ID>
    pr: int
    pr_url: str
    title: str
    author: str
    user: str  # owner of the dataset repository
    repo: str  # https://github.com/<user>/tpl-<ID>
    branch: str | None = None
    commit: str | None = None
    annex: str | None = None  # head of the git-annex branch (where data locations are recorded)
    problem: str | None = None  # why it cannot be previewed at all
    duplicate_of: int | None = None  # the earlier pull request proposing the same template

    @property
    def id(self) -> str:
        return self.template[4:]

    def as_dict(self) -> dict:
        return asdict(self)


def parse_intake_toml(text: str) -> str:
    """The dataset owner named by an intake ``tpl-<ID>.toml``.

    >>> parse_intake_toml('[github]\\nuser = "someone"\\n')
    'someone'
    >>> parse_intake_toml('[github]\\nuser = "../../evil"\\n')
    Traceback (most recent call last):
    ...
    ValueError: not a GitHub login: '../../evil'
    """
    user = tomllib.loads(text).get('github', {}).get('user')
    if not isinstance(user, str) or not LOGIN.match(user):
        raise ValueError(f'not a GitHub login: {user!r}')
    return user


def intake_file(files: list[dict]) -> str | None:
    """The ``tpl-<ID>.toml`` an intake PR adds, if that is its only change.

    >>> intake_file([{'filename': 'tpl-Foo.toml', 'status': 'added'}])
    'tpl-Foo.toml'
    >>> intake_file([{'filename': 'tpl-Foo.toml', 'status': 'added'},
    ...              {'filename': 'README.md', 'status': 'modified'}]) is None
    True
    >>> intake_file([{'filename': 'tpl-../x.toml', 'status': 'added'}]) is None
    True
    """
    if len(files) != 1 or files[0].get('status') != 'added':
        return None
    name = files[0].get('filename', '')
    return name if INTAKE_FILE.match(name) else None


def _read_toml(pr: dict, name: str) -> str:
    head = pr.get('head') or {}
    repo = (head.get('repo') or {}).get('full_name')
    sha = head.get('sha')
    if not repo or not sha:
        raise ValueError('the pull request branch no longer exists')
    item = api(f'repos/{repo}/contents/{name}', ref=sha)
    if not isinstance(item, dict) or item.get('size', _MAX_TOML + 1) > _MAX_TOML:
        raise ValueError(f'{name} is missing or too large')
    return base64.b64decode(item['content']).decode('utf-8')


def _dataset_head(user: str, template: str) -> tuple[str, str, str | None]:
    """Default branch, its head, and the head of the git-annex branch (if any).

    Moving the data (e.g. to GIN) changes only the git-annex branch: both heads identify
    what a preview was built from.
    """
    info = api(f'repos/{user}/{template}')
    branch = info['default_branch']
    commit = api(f'repos/{user}/{template}/commits/{branch}')['sha']
    if not _SHA.match(commit):
        raise ValueError(f'unexpected commit {commit!r}')
    try:
        annex = api(f'repos/{user}/{template}/branches/git-annex')['commit']['sha']
    except Exception:  # noqa: BLE001 (no git-annex branch: nothing annexed)
        annex = None
    return branch, commit, annex if annex and _SHA.match(annex) else None


def is_intake_pr(pr: dict) -> bool:
    """Whether a pull request goes to the intake branch (where templates are proposed).

    >>> is_intake_pr({'base': {'ref': 'tpl-intake'}}), is_intake_pr({'base': {'ref': 'master'}})
    (True, False)
    """
    return ((pr.get('base') or {}).get('ref')) == INTAKE_BRANCH


def intake_pulls() -> list[dict]:
    """The open pull requests to the intake branch, oldest first."""
    pulls = paginate(f'repos/{SUPERDATASET}/pulls', state='open', base=INTAKE_BRANCH)
    return sorted((p for p in pulls if is_intake_pr(p)), key=lambda p: p['number'])


def pr_state(number: int) -> str | None:
    """``open`` or ``closed`` (merged pull requests are closed), None if unknown.

    Read from the pull request itself (``GET pulls/N``), not from a listing: preview data
    are deleted only on this answer.
    """
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return None
    try:
        state = api(f'repos/{SUPERDATASET}/pulls/{number}').get('state')
    except Exception as error:  # noqa: BLE001 (unknown: the data are kept)
        LOGGER.warning('PR #%d: could not read its state: %s', number, error)
        return None
    return state if state in ('open', 'closed') else None


def open_submissions(only: set[int] | None = None) -> list[Submission]:
    """Every open intake PR, sorted by template.

    One pull request per template is previewed, the earliest; later pull requests proposing
    the same template are returned with ``duplicate_of`` set (and a ``problem``), so that
    they are listed rather than silently replacing the preview.
    """
    found: dict[str, Submission] = {}
    duplicates: list[Submission] = []
    for pr in intake_pulls():
        number = pr['number']
        if only and number not in only:
            continue
        name = intake_file(paginate(f'repos/{SUPERDATASET}/pulls/{number}/files'))
        if not name:
            continue
        template = name[: -len('.toml')]
        author = (pr.get('user') or {}).get('login') or ''
        sub = Submission(
            template=template,
            pr=number,
            pr_url=f'https://github.com/{SUPERDATASET}/pull/{number}',
            title=str(pr.get('title') or '')[:300],
            author=author if LOGIN.match(author) else '',
            user='',
            repo='',
        )
        try:
            sub.user = parse_intake_toml(_read_toml(pr, name))
            sub.repo = f'https://github.com/{sub.user}/{template}'
            sub.branch, sub.commit, sub.annex = _dataset_head(sub.user, template)
        except Exception as error:  # noqa: BLE001 (reported on the PR, never fatal)
            LOGGER.warning('PR #%d: %s', number, error)
            sub.problem = f'Could not find the dataset: {error}'
        if template in found:
            first = found[template].pr
            LOGGER.warning(
                '%s is proposed by #%d and #%d: previewing #%d', template, first, number, first
            )
            sub.duplicate_of = first
            sub.problem = (
                f'{template} is also proposed by pull request #{first}, whose preview is shown: '
                'one of the two pull requests should be closed'
            )
            duplicates.append(sub)
            continue
        found[template] = sub
    return sorted([*found.values(), *duplicates], key=lambda s: (s.template.lower(), s.pr))
