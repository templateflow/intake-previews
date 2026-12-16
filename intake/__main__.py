"""``python -m intake build SITE`` and ``python -m intake comment COMMENTS.json``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import SITE_URL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='intake', description=__doc__)
    parser.add_argument('-v', '--verbose', action='store_true')
    sub = parser.add_subparsers(dest='command', required=True)

    build = sub.add_parser('build', help='collect the submissions and build the site')
    build.add_argument('site', type=Path, help='output folder (the Pages artifact)')
    build.add_argument('--work', type=Path, default=Path('work'), help='scratch folder')
    store = build.add_mutually_exclusive_group(required=True)
    store.add_argument('--bucket', help='S3 bucket the preview data are published to')
    store.add_argument('--data-dir', type=Path, help='publish to a local folder instead')
    build.add_argument('--data-base-url', help='URL the data are served at (default: the bucket)')
    build.add_argument('--site-url', default=SITE_URL, help='deployed site (for its manifest)')
    build.add_argument('--force', action='store_true', help='rebuild even if nothing changed')
    build.add_argument('--comments', type=Path, help='write the PR comments to post here')
    build.add_argument(
        '--report',
        type=Path,
        help='write the validation report here (in GitHub Actions, it also goes to the '
        'summary of the run, which each preview links)',
    )
    build.add_argument(
        '--approved',
        type=Path,
        help='manifest of the approved plan: refuse to build anything else',
    )

    plan = sub.add_parser('plan', help='what a build would upload (no credentials needed)')
    plan.add_argument('--out', type=Path, help='write the planned manifest here (JSON)')
    plan.add_argument('--site-url', default=SITE_URL, help='deployed site (for its manifest)')
    plan.add_argument('--force', action='store_true', help='plan a rebuild of everything')

    comment = sub.add_parser('comment', help='post the PR comments written by build')
    comment.add_argument('comments', type=Path)

    notice = sub.add_parser('notice', help='tell new intake PRs where their preview will be')
    notice.add_argument('--site-url', default=SITE_URL, help='deployed site')

    opts = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if opts.verbose else logging.WARNING,
        format='%(levelname)s: %(message)s',
    )
    if opts.command == 'comment':
        from .comment import post_all

        return post_all(opts.comments)

    if opts.command == 'notice':
        from .comment import notify_all

        return notify_all(opts.site_url)

    if opts.command == 'plan':
        from .build import plan as run_plan

        result = run_plan(opts.site_url, opts.force)
        print(result['summary'])
        if opts.out:
            opts.out.write_text(json.dumps(result['manifest'], indent=1, sort_keys=True) + '\n')
        _github_outputs(result['changed'], result['summary'])
        return 0

    from .build import build as run_build
    from .publish import DirStore, S3Store
    from .validation import run_url

    if opts.bucket:
        store = S3Store(opts.bucket)
        base = opts.data_base_url or f'https://{opts.bucket}.s3.amazonaws.com'
    else:
        store = DirStore(opts.data_dir)
        if not opts.data_base_url:
            parser.error('--data-dir needs --data-base-url')
        base = opts.data_base_url
    approved = json.loads(opts.approved.read_text()) if opts.approved else None
    result = run_build(
        opts.site,
        opts.work,
        store,
        base,
        force=opts.force,
        site_url=opts.site_url,
        approved=approved,
        report_url=run_url(),
    )
    if opts.comments:
        opts.comments.write_text(json.dumps(result['comments'], indent=1) + '\n')
    if opts.report:
        opts.report.write_text(result['report'] + '\n')
    _github_outputs(result['changed'], result['report'] or None)
    print(f'Changed: {result["changed"]}; {len(result["comments"])} comment(s) to post')
    return 0


def _github_outputs(changed: bool, summary: str | None = None) -> None:
    """Step output ``changed`` and the job summary, when running in GitHub Actions."""
    if 'GITHUB_OUTPUT' in os.environ:
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            out.write(f'changed={"true" if changed else "false"}\n')
    if summary and 'GITHUB_STEP_SUMMARY' in os.environ:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
            out.write(summary + '\n')


if __name__ == '__main__':
    sys.exit(main())
