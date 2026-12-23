"""A misread price or model would cost the owner money or alerts."""

from pathlib import Path

import pytest

from contracts.errors import AIBadResponse
from contracts.models import WatchSpec
from dealfinder.judge import create_watch_parser
from fakes import make_world


async def test_under_n_sets_both_prices_and_edits_keep_the_rest(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    parser = create_watch_parser(w.paid_ai, w.packs, w.config.ai)
    plain = WatchSpec(name="Lens", phrases=("50mm F1.8",), allow_junk=False)
    reply = plain.model_dump(mode="json") | {"price_max_jpy": 15000, "priority": "High"}
    w.paid_ai.answers += [reply, reply]
    new = await parser.propose("lens under 15,000", None)
    assert (new.price_max_jpy, new.max_total_jpy) == (15000, 15000)
    current = plain.model_copy(update={"price_max_jpy": 15000, "max_total_jpy": 9000})
    w.paid_ai.answers[0] = reply | {"max_total_jpy": 9000}
    assert (await parser.propose("important", current)).max_total_jpy == 9000
    assert "The owner's sentence:\nimportant" in w.paid_ai.requests[-1].trusted_text


async def test_unknown_packs_and_models_and_no_product_are_refused(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    parser = create_watch_parser(w.paid_ai, w.packs, w.config.ai)
    pack = next(iter(w.packs))
    good = WatchSpec(name="x1", pack_id=pack).model_dump(mode="json")
    for change in ({"pack_id": "nope"}, {"models": ["nope"]}, {"name": ""}):
        w.paid_ai.answers.append(good | change)
        with pytest.raises(AIBadResponse) as caught:
            await parser.propose("SENTENCE", None)
        assert caught.value.__context__ is None
