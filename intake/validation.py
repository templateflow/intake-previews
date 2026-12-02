"""The TemplateFlow rules (``tfmgr validate``) on a submission's clone.

The intake (templateflow/actions-intake) refuses a template with errors under the strict
rules, so the previews check the same rules and tell the contributor what to fix. The
clone has no data: names, layout, metadata, tables, licenses and atlases are checked,
image content is not. Symbolic links are never followed (see ``tfmanager.tree``).
"""

from __future__ import annotations

import logging
from pathlib import Path

LOGGER = logging.getLogger('intake')
MODE = 'strict'
LEVEL = 'metadata'


def validator_version() -> str:
    import tfmanager

    return tfmanager.__version__


def validate(dest: Path) -> dict | None:
    """Errors and warnings of the template at ``dest`` (``None`` if it could not be checked).

    Returns ``{'ruleset', 'mode', 'summary': {'error', 'warning', 'info'}, 'issues': [...]}``
    with the errors and warnings, most severe first.
    """
    from tfmanager.ruleset import load_ruleset
    from tfmanager.tree import DirectoryTree
    from tfmanager.validate import summary, validate_template
    from tfmanager.validate.core import sort_issues

    try:
        issues = validate_template(DirectoryTree(dest), mode=MODE, level=LEVEL)
    except Exception:  # a validator bug must not take the preview down
        LOGGER.exception('%s: could not be validated', dest.name)
        return None
    return {
        'ruleset': load_ruleset().version,
        'mode': MODE,
        'summary': summary(issues),
        'issues': [i.as_dict() for i in sort_issues(issues) if i.severity != 'info'],
    }
