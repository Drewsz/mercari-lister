"""How well the photo hash tells pictures apart. Not a test; run it after changing photo.py:

uv run python -m tests.dedup.measure_photo_hash 300
"""
# ruff: noqa: S311 - repeatable pictures, not secrets

import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from random import Random

from dealfinder.dedup.photo import MAX_DIFFERENCE, hash_photo, photo_difference
from tests.dedup.scenes import Shot, encode, other_shot, photograph, reupload

FIRST_SEED = 100_000  # not the seeds used while choosing the algorithm


def measure(seed: int) -> dict[str, float]:
    rng = Random(seed)
    plain = seed % 2 == 0
    original = photograph(seed, Shot(0), plain=plain)
    others = {
        f"same picture, cut up to {cut:.0%} a side": reupload(original, rng, cut)
        for cut in (0, 0.03, 0.05, 0.08)
    }
    for name, looseness in (("by hand", 1), ("half as far off", 0.5), ("fixed camera", 0)):
        shot = other_shot(rng, 1, looseness)
        others[f"other unit, {name}"] = encode(photograph(seed, shot, plain=plain))
    others["another scene"] = encode(photograph(seed + 1_000_000, Shot(0), plain=plain))
    first = hash_photo(encode(original))
    return {name: photo_difference(first, hash_photo(data)) for name, data in others.items()}


def main(scenes: int) -> None:
    found = defaultdict(list)
    with ProcessPoolExecutor() as pool:
        for result in pool.map(measure, range(FIRST_SEED, FIRST_SEED + scenes)):
            for name, difference in result.items():
                found[name].append(difference)
    limits = (MAX_DIFFERENCE - 0.02, MAX_DIFFERENCE, MAX_DIFFERENCE + 0.02)
    head = "".join(f"  <={limit:.2f}" for limit in limits)
    sys.stdout.write(f"{'share that matches at a limit of':36}{head}   min   median  max\n")
    for name, values in found.items():
        values.sort()
        shares = "".join(f"{sum(v <= x for v in values) / scenes:8.1%}" for x in limits)
        spread = f"{values[0]:.3f}  {values[scenes // 2]:.3f}  {values[-1]:.3f}"
        sys.stdout.write(f"{name:36}{shares}   {spread}\n")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 300)
