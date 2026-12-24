"""Keeps what is needed to repair the parser after an answer that could not be read.

Of a page only its structure: tags, test ids, and whether texts known to us occur. No listing text,
no names, no addresses of anything. Of a photo the first bytes, enough to name its format."""

import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from selectolax.lexbor import LexborHTMLParser, LexborNode

from contracts.interfaces import Clock
from contracts.retention import write
from dealfinder.source_mercari import parse
from dealfinder.source_mercari.browser import CHALLENGE_FRAME, REFUSAL_WORDS

MAX_FILES = 10
MAX_LINES = 5_000
PHOTO_BYTES = 64
KEEP = timedelta(days=3)

_HIDDEN = {"script", "style", "noscript", "template"}
_STAMP = "%Y%m%dT%H%M%S%f"
_OURS = re.compile(r"(\d{8}T\d{12})-(page|photo)\.txt(\.tmp)?")
_log = logging.getLogger(__name__)


def outline(html: str, *, path: str, status: int | None, reason: str) -> str:
    """`path` without the query, `reason` in our own words."""
    tree = LexborHTMLParser(html)
    lines = [f"path: {path}", f"status: {status or 'unknown'}", f"failed: {reason}"]
    frames = [f.attributes.get("src") or "" for f in tree.css("iframe")]
    lines.append(f"challenge frame: {_yes(any(CHALLENGE_FRAME.search(f) for f in frames))}")
    lines.append(f"password field: {_yes(tree.css_first('input[type=password]') is not None)}")
    structure = _structure(tree.root)
    title = tree.css_first("title")
    text = f"{title.text() if title else ''} {parse.visible_text(tree)}"  # takes scripts out
    lines += [f"text {known}: {_yes(known in text)}" for known in (*parse.GONE, parse.NO_RESULTS)]
    lines += [
        f"refusal {words}: {_yes(re.search(words, text, re.IGNORECASE) is not None)}"
        for words in REFUSAL_WORDS
    ]
    return "\n".join([*lines, "", *structure, ""])


def _structure(root: LexborNode | None) -> list[str]:
    lines: list[str] = []
    todo = [(root, 0)] if root is not None else []
    while todo and len(lines) < MAX_LINES:
        node, depth = todo.pop()
        test_id = node.attributes.get("data-testid")
        lines.append(" " * depth + (node.tag or "?") + (f" [{test_id}]" if test_id else ""))
        if node.tag != "svg":
            children = [c for c in node.iter() if c.tag not in _HIDDEN]
            todo += [(c, depth + 1) for c in reversed(children)]
    return lines


def _yes(found: bool) -> str:
    return "yes" if found else "no"


class Unread:
    def __init__(self, folder: Path | None, clock: Clock) -> None:
        self._folder = folder
        self._clock = clock

    def keep_page(self, html: str, *, path: str, status: int | None, reason: str) -> None:
        """Never raises: the caller is counting unreadable pages, and that must go on."""
        if not html or self._folder is None:
            return
        try:
            text = outline(html, path=path, status=status, reason=reason)
        except Exception as e:
            _log.warning("an unread page could not be described: %s", type(e).__name__)
            return
        self._keep("page", text)

    def keep_photo(self, content: bytes, said: str) -> None:
        start = content[:PHOTO_BYTES].hex(" ")
        self._keep("photo", f"type: {said}\nsize: {len(content)}\nstart: {start}\n")

    def expire(self) -> None:
        """Never raises: these files must not stop the app."""
        if self._folder is None:
            return
        try:
            ours = sorted(p for p in self._folder.glob("*") if _OURS.fullmatch(p.name))
            now = self._clock.now()
            for index, path in enumerate(ours):
                made = datetime.strptime(path.name.partition("-")[0], _STAMP).replace(tzinfo=UTC)
                if now - made > KEEP or index < len(ours) - MAX_FILES:
                    path.unlink(missing_ok=True)
        except (OSError, ValueError) as e:
            _log.warning("old unread answers not deleted: %s", type(e).__name__)

    def _keep(self, kind: str, text: str) -> None:
        if self._folder is None:
            return
        try:
            self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            stamp = self._clock.now().astimezone(UTC).strftime(_STAMP)
            write(self._folder / f"{stamp}-{kind}.txt", text.encode(errors="replace"))
        except OSError as e:
            _log.warning("an unread answer was not kept: %s", type(e).__name__)
        self.expire()
