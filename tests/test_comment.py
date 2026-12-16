"""The bot's comments: posted once, updated only when they differ, announced per version."""

import json

import pytest

from intake import MARKER, NOTICE_MARKER, ONLINE_MARKER, comment, prs
from intake.build import _online
from intake.prs import Submission

BOT = 'templateflow-intake[bot]'


class FakeGitHub:
    """Pull requests, their files and comments, as the REST API lists them."""

    def __init__(self):
        self.pulls = []
        self.files = {}
        self.comments = {}
        self.calls = []

    def pr(self, number, files, comments=(), base='tpl-intake'):
        self.pulls.append({'number': number, 'base': {'ref': base}})
        self.files[number] = [{'filename': f, 'status': 'added'} for f in files]
        self.comments[number] = [
            {
                'id': 100 * number + i,
                'body': body,
                'user': {'login': login, 'type': 'User' if '[bot]' not in login else 'Bot'},
                'html_url': f'c{i}',
            }
            for i, (login, body) in enumerate(comments)
        ]

    def paginate(self, path, **params):
        parts = path.split('/')
        if parts[-1] == 'pulls':
            return self.pulls
        if parts[-1] == 'files':
            return self.files[int(parts[-2])]
        return self.comments[int(parts[-2])]

    def api(self, path, method='GET', body=None, **params):
        self.calls.append((method, path, body['body']))
        if method == 'POST':
            number = int(path.split('/')[-2])
            item = {
                'id': len(self.calls),
                'body': body['body'],
                'user': {'login': BOT, 'type': 'Bot'},
                'html_url': f'new{len(self.calls)}',
            }
            self.comments[number].append(item)
            return item
        cid = int(path.split('/')[-1])  # PATCH: edit the comment in place
        for item in (c for items in self.comments.values() for c in items):
            if item['id'] == cid:
                item['body'] = body['body']
                return item
        raise KeyError(cid)


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(comment, 'paginate', fake.paginate)
    monkeypatch.setattr(prs, 'paginate', fake.paginate)
    monkeypatch.setattr(comment, 'api', fake.api)
    monkeypatch.setenv('INTAKE_APP_SLUG', 'templateflow-intake')
    return fake


def test_notice_once_per_intake_pr(github):
    github.pr(1, ['tpl-Foo.toml'])
    github.pr(2, ['tpl-Bar.toml'], [(BOT, f'{MARKER}\nPreview')])
    github.pr(3, ['README.md'])
    github.pr(4, ['tpl-Baz.toml'], [('someone', f'{NOTICE_MARKER} quoted by a person')])
    github.pr(5, ['tpl-Qux.toml'], [('other-app[bot]', f'{NOTICE_MARKER} another app')])
    github.pr(6, ['tpl-Quux.toml'], base='master')
    comment.notify_all('https://example.org/previews')
    posted = [(path, body) for method, path, body in github.calls if method == 'POST']
    # PR 2 has a preview comment, PR 3 is not an intake PR, PR 6 does not go to tpl-intake;
    # comments by a person or by another app are not the App's
    assert [path.split('/')[-2] for path, _ in posted] == ['1', '4', '5']
    assert '**https://example.org/previews/templates/Foo/**' in posted[0][1]
    github.calls.clear()
    comment.notify_all('https://example.org/previews')
    assert github.calls == []


def _submission(commit='a' * 40):
    return Submission(
        template='tpl-Foo',
        pr=1,
        pr_url='',
        title='',
        author='someone',
        user='someone',
        repo='https://github.com/someone/tpl-Foo',
        commit=commit,
        annex='b' * 40,
    )


def test_online_comment_versions():
    sub = _submission()
    first = _online(sub, ['tpl-Foo_res-1_T1w.nii.gz'], 0, 'https://example.org/p')
    assert first.startswith(ONLINE_MARKER)
    assert '**https://example.org/p/templates/Foo/**' in first
    assert _online(sub, ['x'], 0, 'u').splitlines()[0] == first.splitlines()[0]
    assert _online(sub, ['x'], 1, 'u').splitlines()[0] != first.splitlines()[0]
    assert _online(_submission('c' * 40), ['x'], 0, 'u').splitlines()[0] != first.splitlines()[0]
    assert _online(sub, [], 0, 'u') is None
    sub.problem = 'not a dataset'
    assert _online(sub, ['x'], 0, 'u') is None


def test_post_all_changes_only_what_differs(github, tmp_path):
    github.pr(1, ['tpl-Foo.toml'], [(BOT, f'{NOTICE_MARKER}\nNotice')])
    online = _online(_submission(), ['x'], 0, 'https://example.org/p')
    path = tmp_path / 'comments.json'
    path.write_text(json.dumps([{'pr': 1, 'body': f'{MARKER}\nv1', 'online': online}]))

    comment.post_all(path)
    assert [m for m, *_ in github.calls] == ['POST', 'POST']  # preview comment, announcement
    assert 'Details: [the preview comment](new1).' in github.calls[1][2]

    github.calls.clear()
    comment.post_all(path)  # nothing changed: nothing posted
    assert github.calls == []

    path.write_text(json.dumps([{'pr': 1, 'body': f'{MARKER}\nv2', 'online': online}]))
    comment.post_all(path)  # the report changed, the version online did not
    assert [m for m, *_ in github.calls] == ['PATCH']

    github.calls.clear()
    newer = _online(_submission('c' * 40), ['x'], 0, 'https://example.org/p')
    path.write_text(json.dumps([{'pr': 1, 'body': f'{MARKER}\nv2', 'online': newer}]))
    comment.post_all(path)  # a new version online: announced
    assert [m for m, *_ in github.calls] == ['POST']


def test_not_built_is_not_announced(github, tmp_path):
    github.pr(1, ['tpl-Foo.toml'])
    path = tmp_path / 'comments.json'
    path.write_text(json.dumps([{'pr': 1, 'body': f'{MARKER}\nfailed', 'online': None}]))
    comment.post_all(path)
    assert [m for m, *_ in github.calls] == ['POST']


def test_comments_need_the_app_login(github, tmp_path, monkeypatch):
    """Without the App's slug, its comments cannot be told apart: nothing is posted."""
    github.pr(1, ['tpl-Foo.toml'])
    monkeypatch.delenv('INTAKE_APP_SLUG')
    path = tmp_path / 'comments.json'
    path.write_text(json.dumps([{'pr': 1, 'body': f'{MARKER}\nv1', 'online': None}]))
    with pytest.raises(RuntimeError, match='INTAKE_APP_SLUG'):
        comment.post_all(path)
    with pytest.raises(RuntimeError, match='INTAKE_APP_SLUG'):
        comment.notify_all('https://example.org/previews')
    monkeypatch.setenv('INTAKE_APP_SLUG', 'Bad Slug[bot]')
    with pytest.raises(RuntimeError, match='INTAKE_APP_SLUG'):
        comment.post_all(path)
    assert github.calls == []


def test_another_apps_marker_is_not_edited(github, tmp_path):
    """A comment with the marker by another app (or a person) is never edited."""
    github.pr(1, ['tpl-Foo.toml'], [('other-app[bot]', f'{MARKER}\nspoofed')])
    path = tmp_path / 'comments.json'
    path.write_text(json.dumps([{'pr': 1, 'body': f'{MARKER}\nv1', 'online': None}]))
    comment.post_all(path)
    assert [m for m, *_ in github.calls] == ['POST']
    assert github.comments[1][0]['body'] == f'{MARKER}\nspoofed'
