"""What happened to a listing, or what a watch set aside. Read-only, also while the app runs.

    python -m dealfinder.ops.why m12345678901     one listing, for every watch that met it
    python -m dealfinder.ops.why w2               what the watch set aside, the cheapest first
    python -m dealfinder.ops.why w2 too_dear 50   only one reason, and how many lines

It prints titles: they are the sellers' words. Do not paste them into a tracked file.
"""

import json
import os
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from contracts.config import ENV_CONFIG_PATH, load_config
from contracts.errors import ConfigError
from contracts.models import AsideReason, SetAside
from dealfinder.store import Lookup

STATE_KEY = "pipeline"
LINES = 30
_WATCH = re.compile(r"w\d+")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        sys.stdout.write(__doc__ or "")
        return 0
    try:
        config = load_config(Path(os.environ.get(ENV_CONFIG_PATH) or "config.local.toml"))
        look = Lookup(config.storage.db_path)
    except ConfigError as e:
        sys.stderr.write(f"{e}\n")
        return 78
    try:
        if _WATCH.fullmatch(args[0]):
            reason = next((AsideReason(a) for a in args[1:] if a in set(AsideReason)), None)
            count = next((int(a) for a in args[1:] if a.isdigit()), LINES)
            text = of_watch(look, args[0], reason, count)
        else:
            text = of_listing(look, args[0])
    finally:
        look.close()
    sys.stdout.write(text + "\n")
    return 0


def _line(e: SetAside) -> str:
    limit = f", compared with {e.limit_jpy:,} yen" if e.limit_jpy is not None else ""
    return (
        f"{e.listing_id}  {e.price_jpy:>7,} yen  {e.at:%m-%d %H:%M}  {e.reason.value}: "
        f"{e.detail}{limit}\n    {e.title}"
    )


def of_watch(look: Lookup, watch_id: str, reason: AsideReason | None, count: int) -> str:
    found = look.asides(watch_id=watch_id, unopened=True)
    kinds = Counter(e.reason.value for e in found)
    name = look.watch_names().get(watch_id, "unknown watch")
    lines = [f"{watch_id} ({name}): {len(found)} set aside and not opened since: {dict(kinds)}"]
    chosen = [e for e in found if reason in (None, e.reason)]
    lines += [_line(e) for e in chosen[:count]]
    if len(chosen) > count:
        lines.append(f"... and {len(chosen) - count} dearer ones")
    return "\n".join(lines)


def of_listing(look: Lookup, listing_id: str) -> str:
    lines = []
    saved = json.loads(look.state(STATE_KEY) or "{}")
    for record in look.records(listing_id):
        watch_id = record.watch_id
        lines.append(
            f"{watch_id}: opened, first on {record.first_seen_at:%Y-%m-%d %H:%M} UTC, last total "
            f"{record.last_total_jpy:,} yen\n    {record.title or '(title purged)'}"
        )
        found = look.filter_result(listing_id, watch_id)
        if found and found.drop_reason:
            words = ", ".join(found.matched_words)
            lines.append(f"  dropped by its text: {found.drop_reason.value} {words}")
        elif found:
            marks = [m for m in ("junk", "bundle", "modded") if getattr(found, m)]
            lines.append(f"  passed the filter as {found.model_id or 'no model'} {marks or ''}")
        for result in look.results(listing_id, watch_id):
            v = result.verdict
            lines.append(
                f"  {result.stage.value} read {result.judged_at:%m-%d %H:%M}: {v.item_kind.value},"
                f" model {v.model_id}, works {v.works.value}; {'; '.join(v.reasons[:3])}"
            )
        if record.alerted_at:
            lines.append(
                f"  alerted {record.alerted_at:%m-%d %H:%M} at {record.alerted_total_jpy:,} yen"
            )
    for entry in look.rereads(listing_id):
        lines.append(
            f"{entry.watch_id}: a near miss at {entry.last_total_jpy:,} yen, read again "
            f"{entry.next_read_at:%m-%d %H:%M} UTC"
        )
    for watch_id, state, total, at in look.alerts(listing_id):
        lines.append(f"{watch_id}: alert at {total:,} yen, {state}, made {at[:16]}")
    lines += [
        f"{e.watch_id}: set aside\n  {_line(e)}" for e in look.asides(listing_ids=[listing_id])
    ]
    for c in saved.get("queue", {}).values():
        if c.get("listing_id") == listing_id:
            lines.append(
                f"{c['watch_id']}: waits in the queue since {c['found_at'][:16]} at "
                f"{c.get('price_jpy')} yen, {c.get('attempts', 0)} attempts"
                f"{', an older one' if c.get('backlog') else ''}"
            )
    for search, left in saved.get("left", {}).items():
        if listing_id in left:
            lines.append(
                f"{search}: left alone on its page unless it gets cheaper than {left[listing_id]}"
            )
    if listing_id in saved.get("refused", []):
        lines.append("Mercari refused its page: it is never asked for again")
    return "\n".join(lines) or f"{listing_id}: no search of this app has kept anything about it"


if __name__ == "__main__":
    sys.exit(main())
