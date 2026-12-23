"""scripts/convert_to_v2.py on recorded files. The packs in packs/ were converted with it."""

import json
import runpy
from pathlib import Path

from contracts.fixtures import load_fixtures, load_search_pages

ROOT = Path(__file__).resolve().parents[2]
LISTING = {
    "listing_id": "m1",
    "url": "https://listings.example.invalid/item/m1",
    "title": "x",
    "price_jpy": 100,
    "status": "on_sale",
    "sold_at": None,
    "observed_at": "2026-12-20T12:00:00Z",
}


def test_recorded_files(tmp_path: Path) -> None:
    detail = LISTING | {
        "description": "x", "photo_urls": [], "seller_hash": "0" * 32, "seller_rating": None,
    }  # fmt: skip
    fixture = {
        "format": 1, "fixture_id": "m1", "origin": "recorded", "pack_id": "some-pack",
        "listing": detail, "photos": [], "expect": None,
    }  # fmt: skip
    page = {
        "query": {"keywords": "x"}, "fetched_at": "2026-12-20T12:00:00Z",
        "listings": [LISTING], "has_more": False,
    }  # fmt: skip
    (tmp_path / "m1.json").write_text(json.dumps(fixture))
    (tmp_path / "a.page.json").write_text(json.dumps(page))
    main = runpy.run_path(str(ROOT / "scripts" / "convert_to_v2.py"))["main"]
    for _ in range(2):  # safe to repeat
        main([str(tmp_path)])
        assert load_fixtures(tmp_path)[0].group == "some-pack"
        assert len(load_search_pages(tmp_path)[0].listings) == 1
