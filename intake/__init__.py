"""Previews of the templates proposed to the TemplateFlow Archive.

Every open pull request on templateflow/templateflow that adds a ``tpl-<ID>.toml`` names a
contributor's DataLad dataset (``github.com/<user>/tpl-<ID>``). The collector clones it
with git only, finds where each annexed file can be downloaded (the GIN repository the
dataset records, registered URLs, or the OSF node of a legacy submission), copies the files
to the previews bucket after checking them against their annex key, and builds the gallery
site for them.

Submissions are untrusted: nothing from them is executed, symlinks are never followed,
downloads only go to public https hosts, and every file must match its checksum.
"""

__version__ = '0.3.0'

SUPERDATASET = 'templateflow/templateflow'
#: The branch of the superdataset intake pull requests go to
INTAKE_BRANCH = 'tpl-intake'
SITE_URL = 'https://www.templateflow.org/intake-previews'
#: The only bucket the collector ever writes to (credentials may reach others)
PREVIEWS_BUCKET = 'templateflow-previews'
#: Identifies the bot's comment on an intake pull request (the preview, updated in place)
MARKER = '<!-- templateflow-intake-preview -->'
#: Identifies the first comment on an intake pull request (where and when its preview comes)
NOTICE_MARKER = '<!-- templateflow-intake-notice -->'
#: Starts each comment announcing that a version of a preview is online (then its version)
ONLINE_MARKER = '<!-- templateflow-intake-online'
