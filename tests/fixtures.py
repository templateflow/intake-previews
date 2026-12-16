"""A submitted dataset, ``tpl-Fixture``, as the collector sees it after a clone.

A git repository whose images are annexed (symbolic links into ``.git/annex/objects``,
without the content), with a ``git-annex`` branch (as the clone's remote-tracking ref)
that records a URL for each key (``*.log.web``) and the contributor's GIN repository
(``remote.log``). The images are tiny NIfTI files made with nibabel; their content is in
``Dataset.content``, served by a fake downloader.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

TEMPLATE = 'tpl-Fixture'
DATA_URL = 'https://data.example.org/tpl-Fixture'
GIN = 'https://gin.g-node.org/someone/tpl-Fixture'

README = (
    '# tpl-Fixture\n\n'
    'A template made for the tests of the intake previews: a T1-weighted average and a '
    'brain mask on a grid of four by four by four voxels of one millimeter, centred on the '
    'origin. Its images are annexed: the clone has their keys, and a fake downloader serves '
    'their content from the URLs recorded in the git-annex branch.\n'
)
DESCRIPTION = {
    'Identifier': 'Fixture',
    'Name': 'A template made for the tests',
    'Authors': ['Doe J'],
    'Acknowledgements': 'None.',
    'BIDSVersion': '1.11.0',
    'TemplateFlowVersion': '2.0.0',
    'HowToAcknowledge': 'Cite the TemplateFlow paper.',
    'License': 'CC0-1.0',
    'ReferencesAndLinks': ['https://doi.org/10.1038/s41592-022-01681-2'],
    'Species': 'Homo sapiens',
    'res': {'1': {'origin': [-2.0, -2.0, -2.0], 'shape': [4, 4, 4], 'zooms': [1.0, 1.0, 1.0]}},
}


def nifti(data=None) -> bytes:
    """A small gzipped NIfTI image, RAS, 1 mm, on the grid of the ``res-1`` block.

    ``data`` defaults to a 4x4x4 int16 image with a few distinct values.
    """
    import nibabel as nb
    import numpy as np

    if data is None:
        data = (np.arange(64).reshape((4, 4, 4)) % 7 + 1).astype('int16')
    affine = np.diag([1.0, 1.0, 1.0, 1.0])
    affine[:3, 3] = -2.0
    img = nb.Nifti1Image(data, affine)
    img.header.set_xyzt_units('mm')
    img.set_qform(affine, code=1)
    img.set_sform(affine, code=4)
    raw = io.BytesIO()
    img.to_file_map({'image': nb.FileHolder(fileobj=raw), 'header': nb.FileHolder(fileobj=raw)})
    return gzip.compress(raw.getvalue(), mtime=0)


def mask() -> bytes:
    """A brain mask (uint8) for the same grid."""
    import numpy as np

    data = np.zeros((4, 4, 4), dtype='uint8')
    data[1:3, 1:3, 1:3] = 1
    return nifti(data)


def annex_key(content: bytes, suffix: str = '.nii.gz') -> str:
    return f'MD5E-s{len(content)}--{hashlib.md5(content).hexdigest()}{suffix}'  # noqa: S324


def _git(*args: str, cwd: Path, env: dict | None = None) -> str:
    return subprocess.run(  # noqa: S603
        ['git', '-c', 'commit.gpgsign=false', *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


@dataclass
class Dataset:
    """The dataset on disk, and what the fake GitHub and downloader serve for it."""

    path: Path
    content: dict[str, bytes] = field(default_factory=dict)  # annex key -> bytes
    keys: dict[str, str] = field(default_factory=dict)  # path -> annex key

    @property
    def commit(self) -> str:
        return _git('rev-parse', 'HEAD', cwd=self.path)

    @property
    def annex(self) -> str:
        return _git('rev-parse', 'refs/remotes/origin/git-annex', cwd=self.path)

    def add_image(self, rel: str, content: bytes) -> None:
        """Annex ``content`` at ``rel`` (a symbolic link) and record its URL; commit."""
        key = annex_key(content)
        self.content[key] = content
        self.keys[rel] = key
        link = self.path / rel
        link.unlink(missing_ok=True)
        depth = rel.count('/')
        os.symlink(f'{"../" * depth}.git/annex/objects/Xx/Yy/{key}/{key}', link)
        self._annex_branch()
        _git('add', '-A', cwd=self.path)
        _git('commit', '-q', '-m', f'add {rel}', cwd=self.path)

    def write(self, rel: str, text: str) -> None:
        """Commit a file tracked by git."""
        (self.path / rel).write_text(text)
        _git('add', '-A', cwd=self.path)
        _git('commit', '-q', '-m', f'edit {rel}', cwd=self.path)

    def _annex_branch(self) -> None:
        """Rewrite the git-annex branch: one ``<key>.log.web`` per key, and ``remote.log``."""
        tree = self.path.parent / f'{self.path.name}-annex-branch'
        tree.mkdir(exist_ok=True)
        for key in self.content:
            digest = hashlib.md5(key.encode()).hexdigest()  # noqa: S324
            folder = tree / digest[:3] / digest[3:6]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f'{key}.log.web').write_text(f'1700000000s 1 {DATA_URL}/{key}\n')
        (tree / 'remote.log').write_text(
            f'f333 autoenable=true location={GIN} name=gin-src type=git timestamp=1711458903s\n'
        )
        env = {
            **os.environ,
            'GIT_DIR': str(self.path / '.git'),
            'GIT_WORK_TREE': str(tree),
            'GIT_INDEX_FILE': str(self.path / '.git' / 'annex-index'),
        }
        _git('add', '-A', cwd=tree, env=env)
        parent = ['-p', self.annex] if self._has_annex() else []
        tree_sha = _git('write-tree', cwd=tree, env=env)
        commit = _git('commit-tree', tree_sha, *parent, '-m', 'update', cwd=tree, env=env)
        _git('update-ref', 'refs/remotes/origin/git-annex', commit, cwd=self.path)

    def _has_annex(self) -> bool:
        try:
            self.annex  # noqa: B018
        except subprocess.CalledProcessError:
            return False
        return True


def make_dataset(root: Path) -> Dataset:
    """``tpl-Fixture``: metadata in git, a T1w image and a brain mask in the annex."""
    path = root / TEMPLATE
    path.mkdir(parents=True)
    _git('init', '-q', '-b', 'main', cwd=path)
    _git('config', 'user.email', 'test@example.org', cwd=path)
    _git('config', 'user.name', 'Test', cwd=path)
    (path / 'template_description.json').write_text(json.dumps(DESCRIPTION, indent=2))
    (path / 'LICENSE').write_text('SPDX-License-Identifier: CC0-1.0\n')
    (path / 'README.md').write_text(README)
    (path / 'CHANGES').write_text('2.0.0 (2026-12-16)\n\n  * First release.\n')
    (path / 'tpl-Fixture_res-1_T1w.json').write_text('{"Description": "T1w average"}\n')
    _git('add', '-A', cwd=path)
    _git('commit', '-q', '-m', 'init', cwd=path)
    dataset = Dataset(path)
    dataset.add_image('tpl-Fixture_res-1_T1w.nii.gz', nifti())
    dataset.add_image('tpl-Fixture_res-1_desc-brain_mask.nii.gz', mask())
    return dataset
