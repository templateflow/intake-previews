"""The validation report: submission text quoted, sizes bounded, run URLs checked."""

import pytest
from tfmanager.validate.core import Issue

from intake.validation import record, report, run_url, summary_page


def _validation(issues, not_checked=None):
    return {
        'ruleset': '2.0.0',
        'mode': 'strict',
        'level': 'content',
        'summary': {
            'error': sum(i.severity == 'error' for i in issues),
            'warning': sum(i.severity == 'warning' for i in issues),
            'info': 0,
        },
        'issues': issues,
        'not_checked': not_checked or {},
    }


def test_report_quotes_what_comes_from_the_submission():
    hostile = Issue(
        code='TF300',
        slug='invalid-json',
        severity='error',
        message='<img src=x onerror=alert(1)> [click](https://evil.example) @someone\n# Heading',
        template='tpl-Sub',
        path='tpl-Sub_`x`\n_T1w.json',
        suggestion='`](https://evil.example)',
    )
    text = report('tpl-Sub', _validation([hostile], {'a|b`.nii.gz': '@evil\n| x |'}), 'tpl-Sub')
    lines = text.splitlines()
    (item,) = [line for line in lines if line.startswith('- **TF300**')]
    # Every text of the submission is a code span: no HTML, link, mention or heading
    assert (
        "`tpl-Sub_'x' _T1w.json`: `<img src=x onerror=alert(1)> [click](https://evil.example)"
        ' @someone # Heading`' in item
    )
    assert "(suggested: `'](https://evil.example)`)" in item
    assert not any(line.startswith('# Heading') for line in lines)
    assert "| `a\\|b'.nii.gz` | `@evil \\| x \\|` |" in lines
    # What the rule checks and how to fix it
    assert any(line.startswith('| [TF300](') and 'cannot be parsed' in line for line in lines)


def test_report_without_validator():
    assert 'could not run' in report('tpl-Sub', None, 'tpl-Sub')


def test_summary_page_fits_and_keeps_sections_whole():
    many = [
        Issue('TF300', 'invalid-json', 'error', f'problem {n}', 'tpl-Big', f'f{n}.json')
        for n in range(500)
    ]
    big = report('tpl-Big', _validation(many), 'tpl-Big')
    small = report('tpl-Small', _validation([]), 'tpl-Small')
    page = summary_page([big, small], budget=8000)
    assert len(page.encode()) <= 8000
    assert small in page
    assert page.count('<details>') == page.count('</details>')
    assert 'does not fit in the run summary' in page


@pytest.mark.parametrize(
    'env',
    [
        {'GITHUB_SERVER_URL': 'https://evil.example'},
        {'GITHUB_REPOSITORY': 'templateflow/x/../y'},
        {'GITHUB_RUN_ID': '1; rm'},
    ],
)
def test_run_url_is_checked(env):
    good = {
        'GITHUB_SERVER_URL': 'https://github.com',
        'GITHUB_REPOSITORY': 'templateflow/intake-previews',
        'GITHUB_RUN_ID': '123',
    }
    assert run_url(good) == 'https://github.com/templateflow/intake-previews/actions/runs/123'
    assert run_url({**good, **env}) is None


def test_record():
    issue = Issue('TF701', 'grid-mismatch', 'error', 'shape', 'tpl-Sub', 'x.nii.gz')
    checked = record(_validation([issue], {'y.nii.gz': 'too large'}), 'URL', 'WHEN', '0.4.0')
    assert {k: checked[k] for k in ('status', 'errors', 'warnings', 'report_url')} == {
        'status': 'fail',
        'errors': 1,
        'warnings': 0,
        'report_url': 'URL',
    }
    assert (checked['not_checked'], checked['validated'], checked['collector']) == (
        1,
        'WHEN',
        '0.4.0',
    )
    failed = record(None, 'URL', 'WHEN', '0.4.0')
    assert (failed['status'], failed['errors'], failed['report_url']) == ('not-run', None, None)
