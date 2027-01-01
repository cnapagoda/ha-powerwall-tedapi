"""Build-time fixes so the pages in docs/ render on the website as they do on GitHub.

The Markdown files stay as they are; nothing here changes them on disk.
"""
from __future__ import annotations

import re

REPO = "https://github.com/cnapagoda/ha-powerwall-tedapi"
ALERTS = {"NOTE": "note", "TIP": "tip", "IMPORTANT": "info", "WARNING": "warning", "CAUTION": "danger"}

_OUTSIDE = re.compile(r"\]\(\.\./([^)#\s]+)(#[^)\s]*)?\)")
_ALERT = re.compile(r"^> \[!(\w+)\]\s*\n((?:>.*(?:\n|$))*)", re.MULTILINE)
_DETAILS = re.compile(r"<details(?![^>]*markdown=)")


def _outside(match: re.Match[str]) -> str:
    path, anchor = match.group(1), match.group(2) or ""
    kind = "tree" if path.endswith("/") else "blob"
    return f"]({REPO}/{kind}/main/{path}{anchor})"


def _alert(match: re.Match[str]) -> str:
    kind = ALERTS.get(match.group(1).upper(), "note")
    body = [re.sub(r"^> ?", "", line) for line in match.group(2).splitlines()]
    return f"!!! {kind}\n\n" + "\n".join(f"    {line}" if line else "" for line in body) + "\n"


def on_page_markdown(markdown: str, **_: object) -> str:
    """Point links that leave docs/ at GitHub, and turn GitHub notes into site notes."""
    markdown = _OUTSIDE.sub(_outside, markdown)
    markdown = _ALERT.sub(_alert, markdown)
    return _DETAILS.sub('<details markdown="1"', markdown)
