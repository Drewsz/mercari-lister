"""Shows what each usual price is made of, so that it can be checked by eye:

    python -m dealfinder.pricing.audit DATABASE [MODEL_ID ...]

Read-only: the file is opened so that nothing can be written, and no other file is touched. It
prints seller text (titles), so keep the output to yourself.
"""

import sqlite3
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

from contracts.clock import SystemClock
from contracts.config import DealConfig
from contracts.models import PriceKind, SoldSample
from dealfinder.pricing.engine import counted, median_jpy


def report(path: Path, models: Sequence[str], deal: DealConfig, now: datetime) -> list[str]:
    since = (now - timedelta(days=deal.sold_window_days)).isoformat(timespec="microseconds")
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        # A database from before titles were kept has no such column.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(sold_samples)")}
        title = "title" if "title" in columns else "NULL AS title"
        rows = db.execute(
            f"""SELECT listing_id, model_id, kind, total_jpy, seen_sold_at, {title}
            FROM sold_samples WHERE seen_sold_at >= ? ORDER BY model_id, kind DESC, total_jpy""",  # noqa: S608
            (since,),
        ).fetchall()
    finally:
        db.close()
    samples = [SoldSample(**dict(row)) for row in rows]
    lines = []
    for model_id in sorted({s.model_id for s in samples if not models or s.model_id in models}):
        for kind in PriceKind:
            lines += _one(
                model_id,
                kind,
                [s for s in samples if (s.model_id, s.kind) == (model_id, kind)],
                deal,
            )
    return lines or ["no sold samples"]


def _one(model_id: str, kind: PriceKind, samples: list[SoldSample], deal: DealConfig) -> list[str]:
    used = counted(samples, deal.min_sales)
    enough = len(used) >= deal.min_sales
    middle = f"¥{median_jpy([s.total_jpy for s in used]):,}" if enough else "not enough data"
    lines = ["", f"{model_id} {kind.value}: {middle}, from {len(used)} of {len(samples)} samples"]
    for s in samples:
        if s.title is None:
            title = "(read before titles were kept)"
        else:
            title = s.title or "(title emptied after 30 days)"
        mark = " " if s in used else "x"  # x = does not count
        lines.append(f"  {mark} {s.total_jpy:>7,}  {s.seen_sold_at:%m-%d}  {title}")
    return lines


def main(arguments: Sequence[str]) -> int:
    if not arguments or arguments[0].startswith("-"):
        sys.stdout.write(f"{__doc__}\n")
        return 2
    path = Path(arguments[0])
    if not path.is_file():
        sys.stdout.write(f"no such file: {path}\n")
        return 1
    lines = report(path, arguments[1:], DealConfig(), SystemClock().now())
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
