"""Optional revision keys for notices with a stable ID.

Use the fingerprint for revision comparison and include the notice identity
in the notification key, for example:

    revision = content_fingerprint(title, body)
    key = f"notice:{notice_id}:{revision}"
    store.add_notification("notice", title, body, dedupe_key=key)

Keep the original text for display. Scope the ID by source if needed.
"""

import hashlib
import json
import re

_LEADING_MARKERS = re.compile(r"^(?:\[[^\[\]]+\])+")


def normalize_revision_text(text: str) -> str:
    """Ignore whitespace and consecutive leading [markers] in a title."""
    return _LEADING_MARKERS.sub("", "".join(text.split()))


def content_fingerprint(title: str, body: str = "") -> str:
    """Return a stable revision digest. Brackets in the body are content."""
    fields = (normalize_revision_text(title), "".join(body.split()))
    encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
