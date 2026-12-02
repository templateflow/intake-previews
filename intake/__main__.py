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

    comment = sub.add_parser('comment', help='post the PR comments written by build')
    comment.add_argument('comments', type=Path)

    opts = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if opts.verbose else logging.WARNING,
        format='%(levelname)s: %(message)s',
    )
    if opts.command == 'comment':
        from .comment import post_all

        return post_all(opts.comments)

    from .build import build as run_build
    from .publish import DirStore, S3Store

    if opts.bucket:
        store = S3Store(opts.bucket)
        base = opts.data_base_url or f'https://{opts.bucket}.s3.amazonaws.com'
    else:
        store = DirStore(opts.data_dir)
        if not opts.data_base_url:
            parser.error('--data-dir needs --data-base-url')
        base = opts.data_base_url
    result = run_build(opts.site, opts.work, store, base, force=opts.force, site_url=opts.site_url)
    if opts.comments:
        opts.comments.write_text(json.dumps(result['comments'], indent=1) + '\n')
    if 'GITHUB_OUTPUT' in os.environ:
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            out.write(f'changed={"true" if result["changed"] else "false"}\n')
    print(f'Changed: {result["changed"]}; {len(result["comments"])} comment(s) to post')
    return 0


if __name__ == '__main__':
    sys.exit(main())
