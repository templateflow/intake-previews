"""Read a submitted dataset with git alone: its annexed files and where to download them.

No DataLad, no git-annex and no special remote run here. The git-annex branch is read as
data: ``*.log.web`` files list the URLs registered for each key, and ``remote.log``
describes the special remotes (for OSF, the node holding files named after their keys).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from tfgallery.sources import annex_key, valid_path

LOGGER = logging.getLogger('intake')
#: Repositories larger than this (GitHub's ``size``, in kB) are not cloned
MAX_REPO_KB = 200 * 1024
_GIT_CONFIG = [
    # Never run anything the repository could configure, never fetch from local paths
    '-c',
    'core.hooksPath=/dev/null',
    '-c',
    'protocol.file.allow=never',
    '-c',
    'protocol.ext.allow=never',
    '-c',
    'submodule.recurse=false',
    # git-lfs, if installed, must not download anything
    '-c',
    'filter.lfs.smudge=',
    '-c',
    'filter.lfs.process=',
    '-c',
    'filter.lfs.required=false',
]
_OSF_NODE = re.compile(r'^[a-z0-9]{5,10}$')
GIN_REPO = re.compile(r'^https://gin\.g-node\.org/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')


def git(*args: str, cwd: Path | None = None) -> str:
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'HOME': os.environ.get('HOME', '/tmp'),  # noqa: S108
        'GIT_TERMINAL_PROMPT': '0',
        'GIT_LFS_SKIP_SMUDGE': '1',
        'GIT_CONFIG_NOSYSTEM': '1',
    }
    return subprocess.run(  # noqa: S603
        ['git', *_GIT_CONFIG, *args],  # noqa: S607
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    ).stdout


def clone(repo: str, branch: str, dest: Path) -> str:
    """Shallow clone of ``branch`` plus the git-annex branch; returns the commit."""
    git(
        'clone',
        '--quiet',
        '--depth',
        '1',
        '--single-branch',
        '--no-recurse-submodules',
        '--branch',
        branch,
        repo,
        str(dest),
    )
    try:
        git(
            'fetch',
            '--quiet',
            '--depth',
            '1',
            'origin',
            '+refs/heads/git-annex:refs/remotes/origin/git-annex',
            cwd=dest,
        )
    except subprocess.CalledProcessError:
        LOGGER.warning('%s has no git-annex branch', repo)
    return git('rev-parse', 'HEAD', cwd=dest).strip()


@dataclass
class AnnexInfo:
    """What the git-annex branch says about a dataset."""

    urls: dict[str, list[str]] = field(default_factory=dict)  # key -> URLs
    osf_nodes: list[str] = field(default_factory=list)
    gin_repos: list[str] = field(default_factory=list)  # https://gin.g-node.org/<owner>/<repo>


def parse_web_log(text: str) -> list[str]:
    """URLs currently registered in a ``<key>.log.web`` (the latest state of each wins).

    >>> parse_web_log('1700000000s 1 https://a.org/x\\n1700000001s 0 https://a.org/x\\n'
    ...               '1700000002s 1 https://b.org/y\\n')
    ['https://b.org/y']
    """
    state: dict[str, tuple[float, bool]] = {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3 or not parts[0].endswith('s'):
            continue
        try:
            stamp = float(parts[0][:-1])
        except ValueError:
            continue
        url = parts[2].strip()
        if url not in state or state[url][0] <= stamp:
            state[url] = (stamp, parts[1] == '1')
    return [url for url, (_, present) in state.items() if present]


def parse_remote_log(text: str) -> tuple[list[str], list[str]]:
    """``(OSF nodes, GIN repositories)`` of the remotes described in ``remote.log``.

    GIN repositories are git remotes published as a common data source
    (``datalad siblings configure --as-common-datasrc``).

    >>> parse_remote_log('b4ba autoenable=true externaltype=osf name=osf-storage '
    ...                  'node=grxq5 type=external timestamp=1779969956s\\n'
    ...                  'f333 autoenable=true location=https://gin.g-node.org/someone/tpl-X '
    ...                  'name=gin-src type=git timestamp=1711458903s\\n')
    (['grxq5'], ['https://gin.g-node.org/someone/tpl-X'])
    """
    latest: dict[str, tuple[float, dict[str, str]]] = {}
    for line in text.splitlines():
        uuid, _, rest = line.partition(' ')
        fields = dict(item.split('=', 1) for item in rest.split() if '=' in item)
        try:
            stamp = float(fields.get('timestamp', '0s').rstrip('s'))
        except ValueError:
            stamp = 0.0
        if uuid not in latest or latest[uuid][0] <= stamp:
            latest[uuid] = (stamp, fields)
    remotes = [f for _, f in latest.values()]
    osf = [
        f['node']
        for f in remotes
        if f.get('type') == 'external'
        and f.get('externaltype') == 'osf'
        and _OSF_NODE.match(f.get('node', ''))
    ]
    gin = [
        f['location'].rstrip('/').removesuffix('.git')
        for f in remotes
        if f.get('type') == 'git' and GIN_REPO.match(f.get('location', '').rstrip('/'))
    ]
    return osf, gin


def gin_object_url(repo: str, key: str) -> str:
    """Where a GIN repository serves the content of ``key`` (git-annex's hashdirlower layout).

    >>> url = gin_object_url('https://gin.g-node.org/templateflow/tpl-X',
    ...                      'MD5E-s1763084--04e6e6eae189c060ba17478e097c6a24.nii.gz')
    >>> url.split('/annex/')[1][:16]
    'objects/665/b98/'
    """
    digest = hashlib.md5(key.encode()).hexdigest()  # noqa: S324 (git-annex's layout, not security)
    return f'{repo}/annex/objects/{digest[:3]}/{digest[3:6]}/{key}/{key}'


def read_annex_branch(dest: Path) -> AnnexInfo:
    info = AnnexInfo()
    ref = 'refs/remotes/origin/git-annex'
    try:
        names = git('ls-tree', '-r', '--name-only', ref, cwd=dest).splitlines()
    except subprocess.CalledProcessError:
        return info
    wanted = [n for n in names if n.endswith('.log.web') or n == 'remote.log']
    for name in wanted:
        text = git('show', f'{ref}:{name}', cwd=dest)
        if name == 'remote.log':
            info.osf_nodes, info.gin_repos = parse_remote_log(text)
        else:
            key = name.rsplit('/', 1)[-1][: -len('.log.web')]
            urls = [u for u in parse_web_log(text) if u.startswith('https://')]
            if urls:
                info.urls[key] = urls
    return info


def annexed_files(dest: Path, template: str) -> dict[str, str]:
    """``{path: key}`` of the annexed files of a clone (links are read, never followed)."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(dest):
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for name in filenames:
            if name.startswith('.'):
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(dest).as_posix()
            key = annex_key(path)
            if key and valid_path(template, rel):
                found[rel] = key
    return found


#: Seconds to wait before each retry of an OSF API request
OSF_RETRY_DELAYS = (10, 30, 90)


def _get_json(url: str) -> dict:
    """GET a JSON document, retrying server errors, rate limits and network failures."""
    request = urllib.request.Request(url, headers={'User-Agent': 'templateflow-intake-previews'})  # noqa: S310 (api.osf.io only)
    for attempt in range(len(OSF_RETRY_DELAYS) + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500 or attempt == len(OSF_RETRY_DELAYS):
                raise
        except OSError:
            if attempt == len(OSF_RETRY_DELAYS):
                raise
        time.sleep(OSF_RETRY_DELAYS[attempt])
    raise AssertionError('unreachable')


def osf_files(node: str) -> dict[str, str]:
    """``{file name: download URL}`` of a public OSF node's storage (names are annex keys)."""
    url = f'https://api.osf.io/v2/nodes/{node}/files/osfstorage/?page%5Bsize%5D=100'
    found = {}
    while url:
        page = _get_json(url)
        for item in page.get('data', []):
            attrs = item.get('attributes', {})
            link = item.get('links', {}).get('download')
            if (
                attrs.get('kind') == 'file'
                and isinstance(link, str)
                and link.startswith('https://')
            ):
                found[attrs.get('name', '')] = link
        url = (page.get('links') or {}).get('next')
        if url and urllib.parse.urlsplit(url).netloc != 'api.osf.io':
            break
    return found


def resolve_urls(
    keys: set[str], info: AnnexInfo, gin_guess: str | None = None
) -> tuple[dict[str, list[str]], frozenset[str]]:
    """Candidate download URLs for each key, best first, and which of them are guesses.

    GIN (the repositories recorded in the dataset, then ``gin_guess``, the conventional
    ``gin.g-node.org/<user>/tpl-<ID>``), registered URLs, then OSF (legacy submissions).
    """
    repos = list(info.gin_repos)
    guessed = bool(gin_guess and GIN_REPO.match(gin_guess) and gin_guess not in repos)
    if guessed:
        repos.append(gin_guess)
    urls = {key: [gin_object_url(repo, key) for repo in repos] for key in keys}
    guesses = frozenset(gin_object_url(gin_guess, key) for key in keys) if guessed else frozenset()
    for key in keys:
        urls[key] += info.urls.get(key, [])
    for node in info.osf_nodes:
        try:
            listing = osf_files(node)
        except Exception as error:  # noqa: BLE001 (the files are reported as unreachable)
            LOGGER.warning('OSF node %s: %s', node, error)
            continue
        for key in keys:
            if key in listing:
                urls[key].append(listing[key])
    return urls, guesses
