"""The owner's sentence -> a proposed watch. The owner confirms it; nothing is saved here."""

import json
from typing import Any

from pydantic import ValidationError

from contracts.config import AIConfig
from contracts.errors import AIBadResponse
from contracts.interfaces import PaidAI
from contracts.models import AIRequest, WatchSpec
from contracts.verdict import WATCH_JSON_SCHEMA
from contracts.watches import make_target
from contracts.wiring import Packs

SYSTEM = """\
You turn one sentence from the owner of a deal-alert app into the settings of a watch: a saved \
search on a Japanese second-hand marketplace. The owner writes in any language and checks your \
proposal before it is used. Set only what the sentence asks for. For everything it does not \
mention, keep the current value, or the default for a new watch.

Finding the product
- name: a short name for the product, in the owner's words, at most 80 characters.
- pack_id: the app has packs of expert knowledge, listed below. Set the id if the pack covers the \
product the owner wants, otherwise null. A pack for a related or similar product does not fit.
- With a pack: leave phrases empty, unless the owner names search words. If he wants only certain \
models, put their ids in models. muted_models: models he does not want to hear about. \
model_limits: a price for one model only. Use only ids from the list.
- Without a pack: models, muted_models and model_limits stay empty, and phrases must be filled.
- phrases: 1 to 3 searches, each written as Japanese sellers write titles: brand and model number, \
or the usual Japanese name. A title must hold all the words of a phrase to count, so keep each \
phrase short, and leave out condition, colour, size and price. Give a second phrase only for a \
really different spelling, such as the Japanese one beside the Latin one.
- exclude: words that rule out a listing when they are in its title, in Japanese as sellers write \
them. Only for things the owner says he does not want.

Money, always whole yen ("15k" is 15000)
- "under N", "up to N", "at most N": set price_max_jpy and max_total_jpy both to N.
- "from N", "at least N": price_min_jpy. A range sets all three.
- A limit for broken or untested units: max_junk_total_jpy.
- "30% below the usual price": percent_of_usual 70. "Half the usual price": 50.
- An amount in another currency: do not convert it, leave the price as it is.

What the owner accepts
- conditions: the marketplace's grades: new, like_new, good (no visible wear), fair (some wear), \
poor (worn), bad. Give every grade he accepts: "good or better" is new, like_new, good. Empty \
means all.
- min_seller_stars: 1 to 5, only if he asks for it.
- allow_junk: false if he wants no broken or untested units. allow_modded: false if he wants only \
unmodified ones. allow_bundles: false if he wants the product alone. allow_check_yourself: false \
only if he wants no doubtful alerts.
- must_have: at most 5 other requirements that need a look at the photos or the description, such \
as colour, size, box or accessories. One per line, in the owner's words, at most 80 characters.
- priority: "high" or "low" only if he says how important it is.

If there is no current watch and the sentence names no product, return an empty name."""


class ClaudeWatchParser:
    def __init__(self, paid_ai: PaidAI, packs: Packs, ai: AIConfig) -> None:
        self._paid_ai = paid_ai
        self._packs = packs
        self._read = ai.first_read

    async def propose(self, text: str, current: WatchSpec | None) -> WatchSpec:
        response = await self._paid_ai.complete(
            AIRequest(
                purpose="watch_text",
                ai_model=self._read.model,
                system=SYSTEM,
                trusted_text=self._notes(text, current),
                untrusted_text="",
                json_schema=WATCH_JSON_SCHEMA,
                max_output_tokens=self._read.max_output_tokens,
                effort=self._read.effort,
            )
        )
        spec, problem = self._checked(response.data, current)
        if spec is None:
            raise AIBadResponse(f"not a usable watch: {problem}")
        return spec

    def _notes(self, text: str, current: WatchSpec | None) -> str:
        lines = ["Packs (id: what it covers; models):"]
        for pack in self._packs.values():
            models = "; ".join(f"{m.id} = {m.name} ({m.model_number})" for m in pack.models)
            lines.append(f"- {pack.id}: {pack.name}, {pack.product}; {models}")
        if not self._packs:
            lines.append("none")
        if current is None:
            defaults = WatchSpec(name="new", phrases=("new",)).model_dump(mode="json")
            shown = {k: v for k, v in defaults.items() if k not in ("name", "phrases", "pack_id")}
            lines += ["", "This is a new watch. The defaults:"]
        else:
            shown = current.model_dump(mode="json")
            lines += ["", "The owner is editing this watch. Return all of it, with his changes:"]
        lines += [json.dumps(shown, ensure_ascii=False), "", "The owner's sentence:", text]
        return "\n".join(lines)

    def _checked(
        self, data: dict[str, object], current: WatchSpec | None
    ) -> tuple[WatchSpec | None, str]:
        try:
            spec = WatchSpec.model_validate(_lower_codes(data))
        except ValidationError as e:  # its text quotes the sentence, so name only our fields
            fields = {str(x["loc"][0]) for x in e.errors() if x["loc"]}
            return None, ", ".join(sorted(fields & set(WatchSpec.model_fields))) or "contradiction"
        pack = self._packs.get(spec.pack_id) if spec.pack_id else None
        if spec.pack_id and pack is None:
            return None, "unknown pack"
        try:
            make_target("new", spec, pack)
        except ValueError:
            return None, "unknown model or price range"
        # A new ceiling is also the always-alert line, even if Claude filled in only the first.
        before = (current.price_max_jpy, current.max_total_jpy) if current else (None, None)
        if spec.price_max_jpy not in (None, before[0]) and spec.max_total_jpy == before[1]:
            spec = spec.model_copy(update={"max_total_jpy": spec.price_max_jpy})
        return spec, ""


def _lower_codes(data: dict[str, Any]) -> dict[str, Any]:
    """Haiku 5.5 may change the capitals of enum values and ids; ours are all lower case."""

    def lower(value: Any) -> Any:
        if isinstance(value, list):
            return [lower(x) for x in value]
        return value.strip().lower() if isinstance(value, str) else value

    codes = ("pack_id", "models", "muted_models", "conditions", "priority")
    fixed = {k: lower(v) if k in codes else v for k, v in data.items()}
    if isinstance(limits := fixed.get("model_limits"), list):
        fixed["model_limits"] = [
            {**x, "model_id": lower(x.get("model_id"))} if isinstance(x, dict) else x
            for x in limits
        ]
    return fixed
