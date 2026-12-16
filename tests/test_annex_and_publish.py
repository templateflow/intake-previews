"""Reading submitted datasets with git alone, and publishing their files."""

import hashlib
import os
import subprocess
from datetime import UTC, datetime

import pytest

from intake import MARKER, annex, build
from intake.build import _comment, publish_template
from intake.prs import Submission
from intake.publish import DirStore, S3Store

CONTENT = b'\x1f\x8b fake nifti' * 50
MD5 = hashlib.md5(CONTENT).hexdigest()  # noqa: S324
KEY = f'MD5E-s{len(CONTENT)}--{MD5}.nii.gz'
NOURL_KEY = 'MD5E-s10--0123456789abcdef0123456789abcdef.nii.gz'
NOW = datetime(2026, 12, 16, 5, 23, tzinfo=UTC)
FRESH = '2026-12-01T05:23:00Z'


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(build, '_now', lambda: NOW)


def _git(*args, cwd):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607


@pytest.fixture
def dataset(tmp_path):
    """A submission as git sees it: annex symlinks, sidecars, a git-annex branch."""
    repo = tmp_path / 'tpl-Sub'
    repo.mkdir()
    _git('init', '-q', '-b', 'main', cwd=repo)
    _git('config', 'user.email', 'test@example.org', cwd=repo)
    _git('config', 'user.name', 'Test', cwd=repo)
    (repo / 'template_description.json').write_text('{"Identifier": "Sub", "Name": "Sub"}')
    (repo / 'tpl-Sub_T1w.json').write_text('{}')
    os.symlink(f'.git/annex/objects/Ab/Cd/{KEY}/{KEY}', repo / 'tpl-Sub_T1w.nii.gz')
    os.symlink(f'.git/annex/objects/Ef/Gh/{NOURL_KEY}/{NOURL_KEY}', repo / 'tpl-Sub_T2w.nii.gz')
    os.symlink('/etc/passwd', repo / 'tpl-Sub_PD.json')
    _git('add', '-A', cwd=repo)
    _git('commit', '-q', '-m', 'init', cwd=repo)
    # The git-annex branch, as the clone's remote-tracking ref
    _git('checkout', '-q', '--orphan', 'annex', cwd=repo)
    _git('rm', '-q', '-rf', '--cached', '.', cwd=repo)
    branch = tmp_path / 'annex-branch'
    (branch / 'a12' / 'b34').mkdir(parents=True)
    (branch / 'a12' / 'b34' / f'{KEY}.log.web').write_text(
        '1700000000s 1 https://good.example.org/t1w.nii.gz\n'
        '1700000000s 1 http://insecure.example.org/t1w.nii.gz\n'
    )
    (branch / 'remote.log').write_text(
        'b4ba autoenable=true externaltype=osf name=osf-storage node=grxq5 type=external '
        'timestamp=1779969956s\n'
        'f333 autoenable=true location=https://gin.g-node.org/someone/tpl-Sub name=gin-src '
        'type=git timestamp=1711458903s\n'
        'e111 location=file:///etc name=local type=git timestamp=1711458903s\n'
    )
    work = {'GIT_DIR': str(repo / '.git'), 'GIT_WORK_TREE': str(branch)}
    env = {**os.environ, **work}
    subprocess.run(['git', 'add', '-A'], env=env, check=True)  # noqa: S607
    subprocess.run(['git', 'commit', '-q', '-m', 'annex'], env=env, check=True)  # noqa: S607
    _git('update-ref', 'refs/remotes/origin/git-annex', 'annex', cwd=repo)
    _git('checkout', '-q', '-f', 'main', cwd=repo)
    return repo


def test_annexed_files_and_branch(dataset, monkeypatch):
    monkeypatch.setattr(annex, 'osf_files', lambda node: {})
    files = annex.annexed_files(dataset, 'tpl-Sub')
    assert files == {'tpl-Sub_T1w.nii.gz': KEY, 'tpl-Sub_T2w.nii.gz': NOURL_KEY}
    info = annex.read_annex_branch(dataset)
    assert info.urls == {KEY: ['https://good.example.org/t1w.nii.gz']}
    assert info.osf_nodes == ['grxq5']
    assert info.gin_repos == ['https://gin.g-node.org/someone/tpl-Sub']
    urls, guesses = annex.resolve_urls({KEY}, info, 'https://gin.g-node.org/other/tpl-Sub')
    assert guesses == {annex.gin_object_url('https://gin.g-node.org/other/tpl-Sub', KEY)}
    # GIN first (recorded, then guessed), then the registered URL; OSF is listed later
    assert [u.split('/annex/')[0] for u in urls[KEY][:2]] == [
        'https://gin.g-node.org/someone/tpl-Sub',
        'https://gin.g-node.org/other/tpl-Sub',
    ]
    assert urls[KEY][2] == 'https://good.example.org/t1w.nii.gz'


def test_local_clones_are_refused(dataset, tmp_path):
    with pytest.raises(subprocess.CalledProcessError):
        annex.clone(f'file://{dataset}', 'main', tmp_path / 'clone')
    with pytest.raises(subprocess.CalledProcessError):
        annex.clone(str(dataset), 'main', tmp_path / 'clone2')


def test_publish_template(dataset, tmp_path, monkeypatch):
    def fake_download(urls, key, dest, max_bytes, guesses=frozenset()):
        # Only the registered URL serves content (GIN does not have these files)
        if not any(u.startswith('https://good.example.org/') for u in urls):
            raise build.FetchError('no public URL is registered for it')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(CONTENT)
        return urls[0]

    monkeypatch.setattr(build, 'download', fake_download)
    monkeypatch.setattr(annex, 'osf_files', lambda node: {})
    store = DirStore(tmp_path / 'store')
    sub = Submission('tpl-Sub', 1, 'u', 't', 'a', 'someone', 'r', 'main', 'c' * 40)
    files, problems = publish_template(sub, dataset, store, tmp_path / 'work')
    assert files == ['template_description.json', 'tpl-Sub_T1w.json', 'tpl-Sub_T1w.nii.gz']
    assert problems == {'tpl-Sub_T2w.nii.gz': 'no public URL is registered for it'}
    # The symlink to /etc/passwd was neither read nor published
    assert not (tmp_path / 'store' / 'tpl-Sub' / 'tpl-Sub_PD.json').exists()
    assert (tmp_path / 'store' / 'tpl-Sub' / 'tpl-Sub_T1w.nii.gz').read_bytes() == CONTENT

    # A second run does not download what is published already (failures are retried)
    def again(urls, key, dest, max_bytes, guesses=frozenset()):
        if key == KEY:
            pytest.fail('downloaded again')
        raise build.FetchError('no public URL is registered for it')

    monkeypatch.setattr(build, 'download', again)
    files2, problems2 = publish_template(sub, dataset, store, tmp_path / 'work')
    assert files2 == files
    assert problems2 == problems


class FakeS3:
    def __init__(self):
        self.calls = []

    def upload_file(self, source, bucket, key, ExtraArgs):
        self.calls.append(('upload', key, ExtraArgs))

    def delete_objects(self, Bucket, Delete):
        self.calls.append(('delete', [o['Key'] for o in Delete['Objects']]))


def test_s3_store_refuses_other_buckets_and_paths(tmp_path):
    with pytest.raises(ValueError, match='only'):
        S3Store('templateflow', client=FakeS3())
    store = S3Store('templateflow-previews', client=FakeS3())
    (tmp_path / 'f').write_bytes(b'x')
    for template, rel in (('../templateflow', 'x'), ('tpl-Sub', '../../x'), ('tpl-Sub', '/abs')):
        with pytest.raises(ValueError, match='refusing'):
            store.put(template, rel, tmp_path / 'f', 'id')
    with pytest.raises(ValueError, match='refusing'):
        store.delete('templateflow', ['tpl-MNI152NLin2009cAsym'])
    assert store.client.calls == []


def test_s3_uploads_are_never_html(tmp_path):
    client = FakeS3()
    store = S3Store('templateflow-previews', client=client)
    (tmp_path / 'f').write_bytes(b'x')
    store.put('tpl-Sub', 'tpl-Sub_T1w.nii.gz', tmp_path / 'f', KEY)
    store.put('tpl-Sub', 'tpl-Sub_T1w.json', tmp_path / 'f', 'sha256:x')
    (_, key, args), (_, _, args2) = client.calls
    assert key == 'tpl-Sub/tpl-Sub_T1w.nii.gz'
    assert args['ContentType'] == 'application/gzip'
    assert args['ContentDisposition'] == 'attachment'
    assert args2['ContentType'] == 'text/plain; charset=utf-8'
    store.delete('tpl-Sub', [f'f{i}' for i in range(1500)])
    assert [len(c[1]) for c in client.calls[2:]] == [1000, 500]


def test_comments_cannot_mention_or_inject():
    sub = Submission('tpl-Sub', 7, 'u', 't', 'a', 'someone', 'r', 'main', 'c' * 40)
    body = _comment(sub, ['a'], {'x.nii.gz': 'HTTP 404 from @evil `code` <b>'}, 'https://site')
    assert "`HTTP 404 from @evil 'code' <b>`" in body
    assert body.startswith(MARKER)
    assert '**https://site/templates/Sub/**' in body


REPORT = 'https://github.com/templateflow/intake-previews/actions/runs/42'


def _checked(**fields):
    base = {
        'status': 'fail',
        'errors': 2,
        'warnings': 1,
        'report_url': REPORT,
        'ruleset': '2.0.0',
        'mode': 'strict',
        'level': 'content',
        'not_checked': 0,
    }
    return {**base, **fields}


def test_rules_in_comments_are_a_mark_and_a_link():
    sub = Submission('tpl-Sub', 7, 'u', 't', 'a', 'someone', 'r', 'main', 'c' * 40)
    body = _comment(sub, ['a'], {}, 'https://site', _checked())
    assert f':x: **2 errors, 1 warning**, which the intake refuses ([full report]({REPORT})).' in (
        body
    )
    assert 'Rule set `2.0.0`, strict mode, with the image data.' in body
    assert '[What each rule means](https://www.templateflow.org/contributing/validation/)' in body
    # No list of issues: they are in the report
    assert '<details>' not in body

    body = _comment(sub, ['a'], {}, 'https://site', _checked(status='pass', errors=0))
    passed = ':white_check_mark: **Validation passed**: no errors, 1 warning'
    assert f'{passed} ([full report]({REPORT})).' in body
    body = _comment(sub, ['a'], {}, 'https://site', _checked(not_checked=3))
    assert '3 images not checked (the report says why)' in body
    for status in ('not-run', None):
        body = _comment(sub, ['a'], {}, 'https://site', _checked(status=status))
        assert 'could not be checked' in body
        assert 'full report' not in body
    assert 'could not be checked' in _comment(sub, ['a'], {}, 'https://site', None)


@pytest.mark.parametrize(
    'url',
    [
        'javascript:alert(1)',
        'https://github.com/evil/intake-previews/actions/runs/1',
        f'{REPORT})[x](https://evil.example',
        f'{REPORT}\n@evil',
        None,
    ],
)
def test_comment_links_only_run_reports(url):
    sub = Submission('tpl-Sub', 7, 'u', 't', 'a', 'someone', 'r', 'main', 'c' * 40)
    body = _comment(sub, ['a'], {}, 'https://site', _checked(report_url=url))
    assert 'full report' not in body
    assert 'evil' not in body
    assert ':x: **2 errors, 1 warning**, which the intake refuses.' in body
    body = _comment(sub, ['a'], {}, 'https://site', _checked(ruleset='`x` @evil\n# h'))
    assert "Rule set `'x' @evil # h`" in body


def test_validate_reads_neither_data_nor_links(dataset):
    from intake.validation import validate

    result = validate(dataset)
    assert (result['mode'], result['level']) == ('strict', 'content')
    codes = {i.code for i in result['issues']}
    # No LICENSE, no README.md; template_description.json misses required fields
    assert {'TF504', 'TF340', 'TF301'} <= codes
    assert result['summary']['error'] > 0
    # tpl-Sub_PD.json links to /etc/passwd: never read
    assert not any('root:' in str(i) for i in result['issues'])
    # Images without verified content are not opened, and the report says why
    assert result['not_checked'] == {
        'tpl-Sub_T1w.nii.gz': 'its content was not downloaded',
        'tpl-Sub_T2w.nii.gz': 'its content was not downloaded',
    }


def test_plan_summary_and_approval(monkeypatch, tmp_path):
    sub = Submission(
        'tpl-Sub',
        7,
        'https://github.com/templateflow/templateflow/pull/7',
        't',
        'a',
        'someone',
        'https://github.com/someone/tpl-Sub',
        'main',
        'c' * 40,
    )
    monkeypatch.setattr(build, 'open_submissions', lambda: [sub])
    deployed = {
        'collector': build.__version__,
        'gallery': build.tfgallery.__version__,
        'validator': build.validator_version(),
        'templates': {
            'tpl-Sub': {'pr': 7, 'commit': 'b' * 40},
            'tpl-Gone': {'pr': 5, 'commit': 'd' * 40},
        },
    }
    monkeypatch.setattr(build, '_deployed_manifest', lambda url: deployed)
    monkeypatch.setattr(build, 'pr_state', {5: 'closed'}.get)
    result = build.plan('https://site')
    assert result['changed']
    assert (
        '| `tpl-Sub` | [#7](https://github.com/templateflow/templateflow/pull/7) | '
        '`someone/tpl-Sub@ccccccc` | updated (was bbbbbbb) |' in result['summary']
    )
    assert 'closed or merged (their preview data are deleted): `tpl-Gone`' in result['summary']
    assert result['closed'] == ['tpl-Gone']
    assert 's3://templateflow-previews' in result['summary']

    # A plan approved before the dataset moved again is refused: nothing is uploaded
    stale = {'templates': {'tpl-Sub': {'pr': 7, 'commit': 'e' * 40}}}
    store = DirStore(tmp_path / 'store')
    with pytest.raises(build.PlanChanged):
        build.build(tmp_path / 'site', tmp_path / 'work', store, 'x', approved=stale)
    assert not (tmp_path / 'store' / 'tpl-Sub').exists()

    # Nothing changed: nothing to approve
    deployed['templates'] = {
        'tpl-Sub': {'pr': 7, 'commit': 'c' * 40, 'validation': {'validated': FRESH}}
    }
    result = build.plan('https://site')
    assert not result['changed']
    assert 'nothing to upload' in result['summary']

    # A new validator rebuilds every preview (and updates every comment)
    deployed['validator'] = '0.0.1'
    result = build.plan('https://site')
    assert result['changed']
    assert f'validator {build.validator_version()}: every preview is rebuilt' in result['summary']


def test_plan_retries_incomplete_previews_and_follows_the_annex_branch(monkeypatch):
    sub = Submission(
        'tpl-Sub',
        7,
        'https://github.com/templateflow/templateflow/pull/7',
        't',
        'a',
        'someone',
        'https://github.com/someone/tpl-Sub',
        'main',
        'c' * 40,
        annex='a' * 40,
    )
    monkeypatch.setattr(build, 'open_submissions', lambda: [sub])
    monkeypatch.setattr(build, 'pr_state', lambda pr: 'open')
    versions = {
        'collector': build.__version__,
        'gallery': build.tfgallery.__version__,
        'validator': build.validator_version(),
    }
    same = {'pr': 7, 'commit': 'c' * 40, 'annex': 'a' * 40, 'validation': {'validated': FRESH}}

    # Complete and unchanged: nothing to do
    deployed = {**versions, 'templates': {'tpl-Sub': {**same, 'missing': 0}}}
    monkeypatch.setattr(build, '_deployed_manifest', lambda url: deployed)
    assert not build.plan('https://site')['changed']

    # Files could not be downloaded last time: retried
    deployed['templates']['tpl-Sub']['missing'] = 24
    result = build.plan('https://site')
    assert result['changed']
    assert 'retry 24 files that could not be downloaded' in result['summary']

    # Data moved (e.g. to GIN): only the git-annex branch changed
    deployed['templates']['tpl-Sub'] = {**same, 'annex': 'b' * 40, 'missing': 0}
    result = build.plan('https://site')
    assert result['changed']
    assert 'data locations updated (git-annex branch)' in result['summary']


def test_plan_validates_again_before_the_report_expires(monkeypatch):
    sub = Submission(
        'tpl-Sub',
        7,
        'https://github.com/templateflow/templateflow/pull/7',
        't',
        'a',
        'someone',
        'https://github.com/someone/tpl-Sub',
        'main',
        'c' * 40,
    )
    monkeypatch.setattr(build, 'open_submissions', lambda: [sub])
    monkeypatch.setattr(build, 'pr_state', lambda pr: 'open')
    record = {'pr': 7, 'commit': 'c' * 40, 'annex': None, 'missing': 0, 'status': 'ok'}
    deployed = {
        'collector': build.__version__,
        'gallery': build.tfgallery.__version__,
        'validator': build.validator_version(),
        'templates': {'tpl-Sub': {**record, 'validation': {'validated': '2026-09-28T05:23:00Z'}}},
    }
    monkeypatch.setattr(build, '_deployed_manifest', lambda url: deployed)
    assert not build.plan('https://site')['changed']  # 79 days old
    deployed['templates']['tpl-Sub']['validation']['validated'] = '2026-09-26T05:23:00Z'
    result = build.plan('https://site')
    assert result['changed']
    assert 'validate again (report older than 80 days)' in result['summary']
    # Records written before reports existed are validated
    deployed['templates']['tpl-Sub'] = record
    assert 'validate (no report yet)' in build.plan('https://site')['summary']
