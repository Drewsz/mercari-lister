# Contracts: guide for package authors

`contracts/` is what we agree on, `fakes/` is a working stand-in for all of it. Only the integrator
edits either. Your gate is `make check`; run it before you hand over.

This repo is public. Never write a chat ID, user name, key, secret name or real seller detail into
a tracked file. `config.local.toml`, `docs/plan.md`, `fixtures/real/` and `labels/` are gitignored.

Contents: [Packs](#packs) · [How pack words match](#how-pack-words-match) ·
[Code packages](#code-packages) · [Rules](#rules-checked-by-make-check) · [Flow](#flow) ·
[Fakes](#fakes) · [Fixtures and labels](#fixtures-and-labels) · [Changes](#asking-for-a-change)

## Packs

You own `packs/<id>.yaml` and `packs/<id>.cases.jsonl`. The format is `Pack` and `PackCase` in
`packs.py`; unknown and repeated keys are errors. Check yours with

    uv run python -m contracts.validate gba-sp

It checks the schema, then **runs your cases** with the real matching rules, so you need not wait
for the filters package. Values below are invented:

```yaml
format: 1
id: gba-sp                      # an id from TRACKED_MODELS
name: Game Boy Advance SP
models:
  - id: ags-001                 # base models: exactly the ids TRACKED_MODELS lists for your pack
    model_number: AGS-001
    name: Game Boy Advance SP   # shown in alerts, not matched
    aliases: [ゲームボーイアドバンスSP, GBA SP]
    sold_keywords: ゲームボーイアドバンスSP 本体   # the one daily sold search
    cites: [src-a]
  - id: ags-101                 # an import: its own id and a flag, neither modded nor fake
    model_number: AGS-101
    name: Game Boy Advance SP (backlit)
    variant_of: ags-001
    pricing: base               # compare with ags-001
    flag: Import with a backlit screen, or a reshell
    check_yourself: true        # optional: mark every alert "check yourself"
    cites: [src-a]
  - id: ags-001-example-edition # a limited edition with its own price
    model_number: AGS-S-XX
    name: Example edition
    aliases: [サンプル限定版]
    variant_of: ags-001
    pricing: own                # never compared with ags-001 and never in its median
    cites: [src-b]
searches:                       # polled every 5 min; at most MAX_SEARCHES[id] (1 or 2)
  - {keywords: ゲームボーイアドバンスSP 本体, price_min_jpy: 1000, price_max_jpy: 20000}
other_names: [ゲームボーイミクロ]   # consoles that are not yours but share your wording
words:                          # additions to COMMON_WORDS; leave out what you do not need
  skip: [充電器のみ]              # drop when in the title
  skip_anywhere: []             # drop when in title or description
  fake: []                      # drop: openly a copy
  junk: []                      # mark
  junk_in_description: []       # mark, description only
  mods_hardware: []             # mark: shell, screen, backlight
  mods_firmware: []             # mark: CFW, HENkaku, Enso
  bundle: []                    # mark
  exceptions: []                # phrases that cancel a match inside them
seller_wording:
  - {phrase: 通電のみ確認, meaning: only checked that it powers on}
faults:
  - {sign: cracked hinge, where: photo, severity: major, cites: [src-a]}
fake_signs: []                  # {sign, where: text|photo|both, cites}; must be stated
reshell_signs: []
complete: {required: [console, battery, battery cover], optional: [charger, box, manual]}
sources:                        # every `cites` names one of these
  - {id: src-a, url: "https://example.com/a", note: model numbers}
  - {id: src-b, url: "https://example.com/b", note: edition list}
```

Cases: at least 30 lines, at least 5 that pass and 5 that drop. Invent the listings. With
`drop_reason` null every other field is checked, so `model_id: null` means "cannot tell".

```json
{"case_id": "charger-only", "title": "GBA SP 充電器のみ", "price_jpy": 1200, "expect": {"drop_reason": "skip_word"}}
{"case_id": "junk-sp", "title": "GBA SP 本体", "description": "部品取りにどうぞ", "price_jpy": 1500, "expect": {"model_id": "ags-001", "junk": true}}
```

Which kind of model entry?

| Case | Write |
|---|---|
| Edition number or colour, same value as the plain unit (`PCHJ-10001`) | an alias of the base model (`PCHJ`) |
| Limited edition that sells for more | variant, `pricing: own`. No extra search: it is priced only from what turns up on the base model's sold page, so usually "not enough data", and it alerts under the owner's max price |
| Genuine import | variant, `pricing: base`, `flag`; add `check_yourself` if photos must be checked |
| Another console with similar wording | `other_names` |

## How pack words match

The code is `matching.py`; its docstring is the full text. The filters package must use it.

1. Text is normalised: full-width to ordinary characters, lower case, runs of spaces to one space.
2. Latin letters and digits have edges: `Enso` is not in `sensor`, `PSP-100` is not in `PSP-1000`,
   `CFW` is in `CFW導入`. Japanese has none: 箱のみ is in 空箱のみ.
3. Words match exactly, spaces included. Names (`model_number`, `aliases`, `other_names`) ignore
   spaces, hyphens, `_` and ・: `PSP-3000` finds `psp 3000` and `PSP3000`.
4. **Scope.** Common skip words count in the title only. In a description 部品取り marks junk, and
   互換品 or 箱のみ say nothing.
5. **Exceptions** are the only handling of negation. A phrase in `words.exceptions` cancels every
   match lying wholly inside it: your words, common words, names. The same word elsewhere in the
   text still counts. `ダウンロードソフトのみ` cancels the common ソフトのみ.
6. **のみ.** A skip word ending in のみ is also cancelled when a flaw follows directly (欠, なし,
   傷, 痛, 破損, 汚, 付...): 箱のみ欠品 and 箱のみ傷あり are consoles; 箱のみ and `箱のみ 傷あり`
   (with a space) are boxes. This holds for your own words too (電池カバーのみ欠品).
7. **Names: the longest wins.** A name inside a longer matched name does not count. List `3DS LL`
   and `2DS LL` in `other_names`, and `DS LL` is safe as an alias of the DSi LL. Same for GBA and
   GBA SP, ゲームボーイ and ゲームボーイカラー.
8. **Model.** The title decides if it names one, else the description. A variant beats its own
   base. Two different models left: `model_id` null, the judge decides. Only `other_names` in the
   title: dropped as `wrong_model`.
9. Mods mark, they never drop, and firmware is kept apart from hardware (`mod_kinds`), so that
   custom firmware is never called a reshell. Bare バックライト marks nothing.

| Text | Result |
|---|---|
| 箱のみ | dropped |
| title `GBA SP 本体`, description `充電器は互換品です` | passes, no mark |
| 部品取り in the title / in the description | dropped / junk |
| ジャンクではありません | not junk |
| まとめ / まとめ買い割引あり | bundle / nothing |

## Code packages

You own `src/dealfinder/<name>/` and `tests/<name>/`. Export the factory from your `__init__.py`,
with exactly the parameters in `wiring.py`; a test checks this as soon as the package exists.

| Package | Implements (`interfaces.py`) | Factory | Must hold |
|---|---|---|---|
| `store` | `Store` on `schema.sql` | `create_store` | the only user of the app database |
| `filters` | `ListingFilter` | `create_filter` | same answers as `matching.reference_result`, which it may call |
| `dedup` | `Deduper` | `create_deduper` | perceptual photo hash; reads the store only |
| `pricing` | `PricingEngine` | `create_pricing` | the only place that decides on alerts |
| `judge` | `SpendLedger` (`ledger.py`, on `ledger.sql`), `PaidAI` (`client.py`), `Judge` | `create_ledger`, `create_paid_ai`, `create_judge` | SDK in `client.py` only |
| `telegram` | `TelegramBot` | `create_telegram` | httpx in `transport.py` only, which refuses any host but Telegram's: test that |
| `pipeline` | `Pipeline` | `create_pipeline` | the only caller of source, judge and notifier |
| `source_mercari` | `ListingSource` | `create_source` | the only code that reaches Mercari |
| `ops` | `main()`; also owns `src/dealfinder/__main__.py`, the start script, launchd, Dockerfile, logs | none | joins everything; makes the seller salt once |

Already real, use them and do not write your own: `clock.SystemClock`,
`ratelimit.MercariRateLimiter` (F1 needs it before the pipeline exists), `matching`, `rules` (total
price, 70%, 10%, late, night pace, cost), `privacy.hash_seller_id`, `verdict.VERDICT_JSON_SCHEMA`,
`config`, `packs`, `fixtures`.

Units and time: yen are `int`; dollars are integer micro-dollars; datetimes are aware UTC; a "day"
(AI cap, request cap, price refresh) is a JST day. Errors are in `errors.py`.

## Rules checked by `make check`

- Imports go one way: your package → `contracts`. Never another package of ours; only `ops` may.
  Never `fakes` from `src/`.
- Outside `source_mercari`: no network library, socket, child process (`ops` may), dynamic import
  or Mercari host name. Other third-party packages than those in `guards.py` fail.
- `anthropic` only in `judge/client.py`.
- No `datetime.now`, `time.sleep`, `asyncio.sleep`: take a `Clock`.
- Tests cannot open a connection, not even to localhost. A test that needs a child process takes
  `@pytest.mark.allow_subprocess`; the child is *not* blocked, so it must not use the network.
- Ruff and strict mypy. All dependencies are already in `pyproject.toml`.

## Flow

The pipeline, for each poll (every 5 min, every 10 from 02:00 to 06:00 JST):

1. Nothing at all while paused or blocked. `SourceBlocked`: save `blocked_reason`, send a notice,
   stop all Mercari traffic. No automatic retry, also not after a restart; `/pause off` clears it.
2. `search` each pack's searches, page 1. After a gap (sleep, outage) go on to page 2, 3... until a
   listing is known, at most `catch_up_max_pages`.
3. Skip if `is_seen`, or if `check_summary` drops it (not saved: the check is free).
4. `fetch_detail`, `check_detail`, first photo, `photo_hash`, `Deduper.check`, then `save_listing`,
   dropped listings and suppressed relists included, so they are not opened again. Check before
   saving, or the listing finds itself.
5. First read: `judge(FIRST)` with up to 4 photos, then `decide`.
6. If that says ALERT, second read: `judge(SECOND)` with up to 10 photos, then `decide` again with
   the second verdict, which replaces the first.
7. ALERT: `create_alert`. TOO_EXPENSIVE: `put_watch`. Anything else: done.

Judge errors: a failed first read means `verdict=None` (text only, so "check yourself"); a failed
second read means the first verdict with `unconfirmed=True`. `BudgetExceeded` and `AIUnavailable`
also send one TEXT_ONLY notice per JST day.

Sending: `mark_sending` (committed) → `send_alert` → `mark_sent`. `NotDelivered` → `mark_pending`,
try later. `DeliveryUnknown`, or SENDING found at start-up: leave it and show it in /status. So a
restart never repeats an alert. `late` is set just before sending.

Re-reads: each due watch entry gets `fetch_detail`. Gone, sold or older than 30 days: remove. Total
fell: decide again with the stored verdict, second read if it was never done, trigger PRICE_DROP.
Otherwise move `next_read_at` by 6 h.

Prices, once per JST day: one SOLD page per base model → `classify_sold` with the pack id →
`record_sold` → `refresh` for the base model and each `pricing: own` variant. Then `purge`.

No successful poll for 15 min (not paused, not blocked, not just woken): one NO_POLL notice, then
RECOVERED when it works again.

Photos count against the Mercari limit, one request each. Pass image bytes to Claude and Telegram,
never Mercari URLs.

## Fakes

```python
from fakes import make_world


async def test_something(tmp_path):
    w = make_world(tmp_path)  # clock, config, packs, source, store, pricing, judge...
    w.source.change("m90000000001", price_jpy=4000)
    w.telegram.fail_with = NotDelivered("offline")
    w.clock.jump(timedelta(hours=8))  # the Mac slept
```

Use the fake of everything except your own package. `make_world(tmp_path, auto_clock=False)` makes
sleeps wait for `await w.clock.advance(seconds)`. `FakeStore` and `FakePricing` follow the
documented behaviour, so your tests can be run against both them and the real thing. The fake
packs have the real model ids and invented content.

## Fixtures and labels

One JSON file per listing, `ListingFixture` in `fixtures.py`, the same format for the 20 invented
ones (`fakes/fixtures/`) and the recorded ones (`fixtures/real/<pack>/`, with photo files beside
them). Recorded search pages are `<name>.page.json`. Tests must pass when `fixtures/real/` and
`labels/` are absent.

`labels/<pack>-<a|b>.jsonl`, one `Label` per line. `bad_kind` goes with `must_not_pass`. A working
modded or reshelled unit is `must_not_pass` / `modded`: it may alert, but not as good.

```json
{"fixture_id": "m12345678901", "label": "must_not_pass", "bad_kind": "junk", "model_id": "ags-001"}
```

## Asking for a change

Do not edit `contracts/`, `fakes/`, `Makefile` or `pyproject.toml`. Write
`contracts/requests/<agent>.md`: what you need, why, the smallest change that would do, and what you
do meanwhile. Then carry on against the current contract.
