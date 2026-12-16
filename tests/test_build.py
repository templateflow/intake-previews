"""``build()`` end to end: a submission is cloned, published, validated and rendered.

The network is faked: GitHub's API (``prs.api``, ``prs.paginate``), the clone (a copy of
the ``tpl-Fixture`` dataset of ``fixtures.py``), the downloads (the fixture's content,
served from the URLs its git-annex branch records), the deployed manifest (the one the
previous build wrote) and the citations. Data are published to a ``DirStore``, and the
site is built by mkdocs in strict mode.
"""

import base64
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from fixtures import DATA_URL, TEMPLATE, make_dataset

from intake import MARKER, SUPERDATASET, build, prs
from intake.fetch import FetchError
from intake.publish import DirStore

T0 = datetime(2026, 12, 16, 5, 23, tzinfo=UTC)
PR = 7
TOML = '[github]\nuser = "someone"\n'


class FakeGitHub:
    """The intake pull requests and the contributor's dataset, as the REST API shows them."""

    def __init__(self, dataset):
        self.dataset = dataset
        self.open = {PR: 'tpl-Fixture.toml'}  # listed pull requests: number -> file
        self.bases = {}
        self.states = {}  # GET pulls/N (default: open if listed)
        self.calls = []

    def _pull(self, number):
        return {
            'number': number,
            'base': {'ref': self.bases.get(number, 'tpl-intake')},
            'head': {'repo': {'full_name': 'someone/templateflow'}, 'sha': 'f' * 40},
            'user': {'login': 'someone'},
            'title': f'ADD: {TEMPLATE}',
        }

    def paginate(self, path, **params):
        self.calls.append(path)
        if path == f'repos/{SUPERDATASET}/pulls':
            return [self._pull(n) for n in sorted(self.open)]
        number = int(path.split('/')[-2])
        return [{'filename': self.open[number], 'status': 'added'}]

    def api(self, path, method='GET', body=None, **params):
        self.calls.append(path)
        if path.startswith(f'repos/{SUPERDATASET}/pulls/'):
            number = int(path.rsplit('/', 1)[-1])
            default = 'open' if number in self.open else 'closed'
            return {'state': self.states.get(number, default)}
        if path == 'repos/someone/templateflow/contents/tpl-Fixture.toml':
            return {'size': len(TOML), 'content': base64.b64encode(TOML.encode()).decode()}
        if path == f'repos/someone/{TEMPLATE}':
            return {'default_branch': 'main'}
        if path == f'repos/someone/{TEMPLATE}/commits/main':
            return {'sha': self.dataset.commit}
        if path == f'repos/someone/{TEMPLATE}/branches/git-annex':
            return {'commit': {'sha': self.dataset.annex}}
        raise AssertionError(f'unexpected API call: {path}')


class World:
    """One deployment: the dataset, GitHub, the store, the site, and the clock."""

    def __init__(self, tmp_path, monkeypatch):
        self.dataset = make_dataset(tmp_path / 'contributor')
        self.github = FakeGitHub(self.dataset)
        self.store = DirStore(tmp_path / 'store')
        self.site = tmp_path / 'site'
        self.work = tmp_path / 'work'
        self.now = T0
        self.clone_error = None
        self.downloads = []
        monkeypatch.setattr(prs, 'api', self.github.api)
        monkeypatch.setattr(prs, 'paginate', self.github.paginate)
        monkeypatch.setattr(build, 'clone', self.clone)
        monkeypatch.setattr(build, 'download', self.download)
        monkeypatch.setattr(build, '_deployed_manifest', lambda url: self.manifest())
        monkeypatch.setattr(build, '_now', lambda: self.now)
        monkeypatch.setattr('tfgallery.citations.prefetch', lambda refs, cache, **kw: None)

    def clone(self, repo, branch, dest):
        assert (repo, branch) == (f'https://github.com/someone/{TEMPLATE}', 'main')
        if self.clone_error:
            raise self.clone_error
        shutil.copytree(self.dataset.path, dest, symlinks=True)
        return self.dataset.commit

    def download(self, urls, key, dest, max_bytes, guesses=frozenset()):
        if f'{DATA_URL}/{key}' not in urls:
            raise FetchError('no public URL is registered for it')
        self.downloads.append(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.dataset.content[key])
        return f'{DATA_URL}/{key}'

    def manifest(self):
        path = self.site / 'manifest.json'
        return json.loads(path.read_text()) if path.exists() else None

    def record(self):
        return self.manifest()['templates'][TEMPLATE]

    def build(self, **kwargs):
        return build.build(self.site, self.work, self.store, 'https://data.example.org', **kwargs)

    def stored(self):
        root = self.store.root / TEMPLATE
        return sorted(p.name for p in root.iterdir()) if root.exists() else []

    def home(self):
        return (self.site / 'index.html').read_text()


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


IMAGES = ['tpl-Fixture_res-1_T1w.nii.gz', 'tpl-Fixture_res-1_desc-brain_mask.nii.gz']


def test_success(world):
    result = world.build()
    assert result['changed']
    assert set(IMAGES) <= set(world.stored())
    assert '_manifest.json' in world.stored()
    page = (world.site / 'templates' / 'Fixture' / 'index.html').read_text()
    assert f'Pull request #{PR}' in page
    record = world.record()
    assert record['status'] == 'ok'
    assert (record['pr'], record['commit'], record['annex'], record['missing']) == (
        PR,
        world.dataset.commit,
        world.dataset.annex,
        0,
    )
    (comment,) = result['comments']
    assert comment['pr'] == PR
    assert comment['body'].startswith(MARKER)
    assert comment['online']
    assert 'Not previewed' not in world.home()

    # Nothing changed: nothing to do, and nothing downloaded again
    assert not build.plan()['changed']
    assert not world.build()['changed']
    world.github.calls.clear()
    world.dataset.write('CHANGES', '2.0.0 (2026-12-16)\n\n  * First release, edited.\n')
    world.downloads.clear()
    assert world.build()['changed']
    assert world.downloads == []


def test_transient_failure_keeps_data(world):
    world.build()
    before = world.record()
    data = world.stored()
    world.dataset.write('CHANGES', '2.0.1\n\n  * A fix.\n')
    world.clone_error = subprocess.CalledProcessError(128, ['git', 'clone'], 'HTTP 502')
    world.now = T0 + timedelta(days=1)
    result = world.build()
    assert result['changed']
    # The data stay, and so does the record of what they were built from
    assert world.stored() == data
    record = world.record()
    assert record['status'] == 'failed'
    assert (record['commit'], record['annex'], record['missing']) == (
        before['commit'],
        before['annex'],
        0,
    )
    assert record['tried']['commit'] == world.dataset.commit
    assert record['attempts'] == 1
    assert record['retry_after'] == '2026-12-17T06:23:00Z'
    assert 'CalledProcessError' in record['error']
    (comment,) = result['comments']
    assert 'The preview could not be built' in comment['body']
    assert 'tried again automatically after 2026-12-17T06:23:00Z' in comment['body']
    assert comment['online'] is None
    home = world.home()
    assert 'Not previewed' in home
    assert 'Tried again after 2026-12-17T06:23:00Z' in home


def test_retry_after_backoff(world):
    world.build()
    world.dataset.write('CHANGES', '2.0.1\n\n  * A fix.\n')
    world.clone_error = OSError('Connection reset by peer')
    world.build()
    assert world.record()['attempts'] == 1

    # Within the wait: nothing to do
    world.now = T0 + timedelta(minutes=30)
    result = build.plan()
    assert not result['changed']
    assert 'Nothing changed' in result['summary']

    # After the wait: retried; failing again waits longer (6 hours, then 24)
    world.now = T0 + timedelta(hours=2)
    result = build.plan()
    assert result['changed']
    assert 'failed 1 time: retry' in result['summary']
    world.build()
    assert world.record()['attempts'] == 2
    assert world.record()['retry_after'] == '2026-12-16T13:23:00Z'
    world.now = T0 + timedelta(hours=9)
    world.build()
    assert (world.record()['attempts'], world.record()['retry_after']) == (
        3,
        '2026-12-17T14:23:00Z',
    )

    # A rebuild for another reason (here a duplicate pull request) does not retry it early
    world.now = T0 + timedelta(hours=10)
    world.clone_error = None
    world.github.open[9] = 'tpl-Fixture.toml'
    assert world.build()['changed']
    assert world.record()['attempts'] == 3
    del world.github.open[9]

    # Pushing to the dataset retries it at once
    world.dataset.write('CHANGES', '2.0.2\n\n  * Another fix.\n')
    world.clone_error = None
    assert 'changed since: retry' in build.plan()['summary']
    world.build()
    record = world.record()
    assert record['status'] == 'ok'
    assert record['commit'] == world.dataset.commit
    assert not {'error', 'attempts', 'retry_after', 'tried'} & set(record)
    assert (world.site / 'templates' / 'Fixture' / 'index.html').exists()


def test_closed_pr_deletes(world):
    world.build()
    data = world.stored()

    # No longer listed, but GitHub says it is open: the data and the record stay
    del world.github.open[PR]
    world.github.states[PR] = 'open'
    result = world.build(force=True)
    assert result['changed']
    assert world.stored() == data
    assert world.record()['commit'] == world.dataset.commit
    assert 'no longer listed among the open intake pull' in world.home()
    assert not build.plan()['changed']

    # GitHub cannot tell: kept
    world.github.states[PR] = 'unknown'
    assert not build.plan()['changed']
    assert world.stored() == data

    # Closed (or merged): deleted
    world.github.states[PR] = 'closed'
    plan = build.plan()
    assert plan['changed']
    assert plan['closed'] == [TEMPLATE]
    world.build()
    assert world.stored() == []
    assert TEMPLATE not in world.manifest()['templates']


def test_only_tpl_intake_and_duplicates_listed(world):
    world.github.open[9] = 'tpl-Fixture.toml'
    world.github.open[11] = 'tpl-Fixture.toml'
    world.github.bases[11] = 'master'
    result = world.build()
    # The earlier pull request is previewed; the later one is listed, not swapped in
    assert world.record()['pr'] == PR
    assert world.manifest()['duplicates'] == {TEMPLATE: [9]}
    home = world.home()
    assert 'Proposed more than once' in home
    assert 'pull request #9</a> also proposes it; the preview shows pull request #7' in home
    bodies = {c['pr']: c['body'] for c in result['comments']}
    assert set(bodies) == {PR, 9}
    assert 'also proposed by pull request #7' in bodies[9]
    # The pull request to another branch is not a submission
    assert 11 not in bodies
    assert not build.plan()['changed']

    # A new duplicate changes the site
    world.github.open[12] = 'tpl-Fixture.toml'
    assert build.plan()['changed']
