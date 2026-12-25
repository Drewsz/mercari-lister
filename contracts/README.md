# Contracts: guide for package authors

`contracts/` is what we agree on, `fakes/` is a working stand-in for all of it. Only the integrator
edits either. Your gate is `make check`; run it before you hand over.

This repo is public. Never write a chat ID, user name, key, secret name or real seller detail into
a tracked file. `config.local.toml`, `docs/plan.md`, `fixtures/real/` and `labels/` are gitignored.

Contents: [Watches](#watches) · [Packs](#packs) · [How words match](#how-words-match) ·
[Code packages](#code-packages) · [Rules](#rules-checked-by-make-check) · [Flow](#flow) ·
[Telegram](#telegram) · [Fakes](#fakes) · [Fixtures and labels](#fixtures-and-labels) ·
[Changes](#asking-for-a-change)

## Watches

A **watch** is something the owner is looking for, and the core of the app. He adds, edits, pauses
and deletes watches in Telegram; no file is edited and nothing is restarted. A **pack** is optional
expert knowledge about a kind of product, which a watch may refer to. The core knows no product:
`tests/contracts/test_product_neutral.py` fails if shared code names one.

| Name | What it is |
|---|---|
| `Watch`, `WatchSpec` | what the owner said, as stored (`models.py`) |
| `Pack` | a file in `packs/`, read once at start-up |
| `Target` | the two joined and ready for work: what filters, pricing, judge and pipeline use |
| `Targets` | watch id → `Target`, always up to date (`watches.py`) |

**Look a target up in `Targets` every time you need it.** Do not copy it, or index it when your
object is built: that is how an edit reaches you without a restart. KeyError means it was deleted.

Without a pack, a watch has one model, whose id is the watch id; its search phrases say what the
product is; the judge gets the owner's name for it and his must-haves. Everything else is the same.

Listings, verdicts, alerts and the re-read list are filed under (listing, watch). Usual prices are
filed under the model, so watches on one pack share them.

**Edits.** A change counts from the next poll or decision:

| | In the queue or under way | Re-read list | Alerts not sent yet | Usual prices |
|---|---|---|---|---|
| Edit | judged by the new rules | checked again soon, from stored data | sent | kept |
| Edit of phrases or pack | as above | emptied | sent | deleted, unless a pack's |
| Pause | dropped | kept, not read while paused | cancelled | kept |
| Delete | dropped | emptied | cancelled | kept |

After an edit, listings that did not alert may deserve another look, without paying twice. For each
of `store.unalerted(watch_id)` decide again from `get_stored`: an ALERT goes on the re-read list, due
now, so that the page is opened once before it is sent; one that passes the filter but was never
judged is `forget`-ed and so counts as new; the rest stay as they are. If the words or the pack
changed, forget them all. A new name or priority changes nothing. A listing
that alerted does not alert twice. A must-have added later is not covered by a stored verdict: if
`JudgeResult.must_have` differs from the target's, read again. A deleted watch can be brought back.

**Shares.** All active watches share the fixed limits, by priority (`rules.py`):

- Searches: `poll_plan`. Every 15 minutes, the fastest pace, while the day's search pages suffice.
  Above that LOW watches slow down first, HIGH ones last. The bot shows the plan before and after a
  change. `max_active_searches` is the end: pause something first.
- Second AI reads: `share_of` and `may_spend`. A watch is sure of its share and may use what others
  leave over.
- Opened listings: no shares; the watches take turns (Work order).
- No active watch: no request to Mercari at all.

**What "one request" means.** One page or photo opened by us. That is what 1 per 5 s and 7,000 a
day count. Behind one page the browser fetches many files (about 200, 86 with images blocked), so
the real load is far higher. Block images in page loads, and do not raise the pace.

## Packs

`packs/<id>.yaml` with `packs/<id>.cases.jsonl`, for any kind of product; a new one needs no code.
The format is `Pack` and `PackCase` in `packs.py`; unknown and repeated keys are errors. Check with

    uv run python -m contracts.validate <pack-id>

It checks the schema, then **runs the cases** with the real matching rules. Files of format 1 are
converted by `scripts/convert_to_v2.py`. Values below are invented:

```yaml
format: 2
id: headphones
name: Sony WH-1000X
product: wireless over-ear headphones   # told to the judge
can_be_tested: true             # it can be switched on, so "does it work" needs an answer
models:
  - id: wh-1000xm4              # base model
    model_number: WH-1000XM4
    name: Sony WH-1000XM4       # shown in alerts, not matched
    aliases: [1000XM4]
    sold_keywords: WH-1000XM4   # the one daily sold search
    cites: [src-a]
  - id: wh-1000xm4-import       # an import: its own id and a flag, neither modded nor fake
    model_number: WH-1000XM4/E
    name: Sony WH-1000XM4, import
    variant_of: wh-1000xm4
    pricing: base               # compare with the base model
    flag: Import
    check_yourself: true        # optional: mark every alert "check yourself"
    cites: [src-a]
  - id: wh-1000xm4-gold         # a limited edition with its own price
    model_number: WH-1000XM4GOLD
    name: Example edition
    variant_of: wh-1000xm4
    pricing: own                # never compared with the base model and never in its median
    cites: [src-b]
searches:                       # 1 to 3
  - {keywords: WH-1000XM4, price_min_jpy: 3000, price_max_jpy: 40000}
other_names: [WF-1000XM4]       # products that are not this one but share its wording
family_names: [WH-1000X]        # too vague to tell the model; saves a title from wrong_model
search_names: [ソニーヘッドホン]   # other spellings; a title with none of all these is opened last
words:                          # additions to COMMON_WORDS; leave out what you do not need
  skip: [片側のみ]                # drop when in the title
  skip_anywhere: []             # drop when in title or description
  accessory: [イヤーパッド, ケース] # drop when in a title that offers no unit (本体, 付き...)
  fake: []                      # drop: openly a copy
  junk: []                      # mark
  junk_in_description: []       # mark, description only
  mods: {battery: [バッテリー交換済]} # mark; the kinds are yours to name
  bundle: []                    # mark
  exceptions: []                # phrases that cancel a match inside them
seller_wording:
  - {phrase: 通電のみ確認, meaning: only checked that it powers on}
faults:
  - {sign: cracked hinge, where: photo, severity: major, cites: [src-a]}
fake_signs: []                  # {sign, where: text|photo|both, cites}; must be stated
alteration_signs: []            # changed by someone other than the maker
model_signs: []                 # optional: how to tell the models apart
complete: {required: [headphones], optional: [case, cable, box]}
extras:                         # optional: add-ons worth money, each with its own usual price
  - id: stand-01                # unique among all models and extras
    name: charging stand        # told to the judge, shown in alerts
    names: [充電スタンド]         # how sellers name it
    sold_keywords: 充電スタンド   # one more sold page a day
    counts_if: with its cable   # told to the judge: what it needs to be worth its price
    skip: [ケーブルなし]          # sold titles with these are not the extra alone and complete
    cites: [src-a]
sources:                        # every `cites` names one of these
  - {id: src-a, url: "https://example.com/a", note: model numbers}
  - {id: src-b, url: "https://example.com/b", note: edition list}
```

Cases: at least 30 lines, at least 5 that pass and 5 that drop. Invent the listings. With
`drop_reason` null every other field is checked, so `model_id: null` means "cannot tell".

```json
{"case_id": "case-only", "title": "WH-1000XM4 ケースのみ", "price_jpy": 1200, "expect": {"drop_reason": "skip_word"}}
{"case_id": "junk", "title": "WH-1000XM4 本体", "description": "部品取りにどうぞ", "price_jpy": 3500, "expect": {"model_id": "wh-1000xm4", "junk": true}}
```

Which kind of model entry?

| Case | Write |
|---|---|
| Colour or edition number worth the same as the plain unit | an alias of the base model |
| Limited edition that sells for more | variant, `pricing: own`. No extra search: it is priced only from what turns up on the base model's sold page, so usually "not enough data", and it alerts under the owner's max price |
| Genuine import | variant, `pricing: base`, `flag`; add `check_yourself` if photos must be checked |
| Another product with similar wording | `other_names` |

## How words match

The code is `matching.py`; its docstring is the full text with examples. In short:

1. Words match exactly, spaces included. Names (`model_number`, `aliases`, `other_names`,
   `family_names`, a watch's phrases) ignore spaces, hyphens, `_` and ・. Latin letters and digits
   have edges; Japanese has none.
2. `skip`, `accessory` and the owner's exclude words count in the title only. In a description
   部品取り marks junk, and 互換品 or 箱のみ say nothing.
3. Exceptions are the only handling of negation: a phrase cancels every match lying inside it.
4. のみ: 箱のみ欠品 and 本体と箱のみ offer the unit; 箱のみ is a box.
5. Names: the longest wins. The title decides if it names a model, else the description. A variant
   beats its base. Two models left: null. Only `other_names` in the title: `wrong_model`.
6. Mods, junk and bundle mark; they never drop.
7. A junk mark is `as_is` when it rests only on `AS_IS_WORDS` (ジャンク, 現状品, 現状渡し: often
   just "no returns") in the description, and the text has none of `FLAW_WORDS` (難あり,
   訳あり...). A junk word in the title is never as-is.
8. Sold titles (`classify_sold`), with a pack: the title must offer the unit, by 本体 or 動作品 or a
   model number; one that names something sold beside the product (`_EXTRAS`, `_SPARES`) needs
   本体 or 動作品. A lot (`lot_size`: "3台") is never a sample. A title that names one of the
   pack's `extras` and no model is a sample for that extra, held to the extra's own `skip` words.
   Measured on 485 opened listings that the old rule would have taken as samples: 216 were not
   the product by Claude's reading; the new rule takes 244, of which 12 are not.

## Code packages

You own `src/dealfinder/<name>/` and `tests/<name>/`. Export the factory from your `__init__.py`,
with exactly the parameters in `wiring.py`; a test checks this as soon as the package exists.

| Package | Implements (`interfaces.py`) | Factory | Must hold |
|---|---|---|---|
| `store` | `Store` on `schema.sql` | `create_store` | the only writer of the app database; converts older versions (`database.MIGRATIONS`) |
| `filters` | `ListingFilter` | `create_filter` | the answers of `matching.filter_listing` and `classify_sold`, which it may call |
| `dedup` | `Deduper` | `create_deduper` | perceptual photo hash; reads the store only |
| `pricing` | `PricingEngine` | `create_pricing` | the only place that decides on alerts |
| `judge` | `SpendLedger` (`ledger.py`, on `ledger.sql`), `PaidAI` (`client.py`), `Judge`, `WatchParser` | `create_ledger`, `create_paid_ai`, `create_judge`, `create_watch_parser` | SDK in `client.py` only |
| `telegram` | `TelegramBot` | `create_telegram` | httpx in `transport.py` only, which refuses any host but Telegram's: test that |
| `pipeline` | `Pipeline` | `create_pipeline` | the only caller of source, judge and notifier |
| `source_mercari` | `ListingSource` | `create_source` | the only code that reaches Mercari |
| `ops` | `main()`; also owns `src/dealfinder/__main__.py`, the start script, launchd, Dockerfile, logs | none | joins everything; makes the seller salt once; `Targets` and `seed_watches` |

Already real, use them and do not write your own: `clock.SystemClock`,
`ratelimit.MercariRateLimiter`, `matching`, `watches`, `rules` (total price, 70%, 10%, pace, shares,
late, cost), `privacy.hash_seller_id`, `verdict.VERDICT_JSON_SCHEMA`,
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

The pipeline, for each active watch at its own pace (`poll_plan`, `poll_interval`):

1. Nothing at all while paused, blocked or without an active watch. `SourceBlocked`: save
   `blocked_reason`, send a notice, stop all Mercari traffic. No automatic retry, also not after a
   restart. Only the owner's `/pause off` clears it; then call `source.clear_block()`.
   Pages that cannot be read but show no sign of a refusal are no block yet: after three in a row
   (`SourceUnreadable`) one test search every 15 minutes, nothing else. A readable one ends it;
   four more unreadable ones are a block. The owner agreed to this on 2026-12-24.
   `ListingRefused` (403 for one listing's data, no sign of a block on the page): no request for 15
   minutes, then only a search until one works. A second within an hour is a block. The owner agreed
   to this on 2026-12-24; a CAPTCHA, a login, a 429 or any other 403 is a block at once, as before.
2. `search` the target's searches, page 1. If it shows no listing that was known before, after a
   stop or because more was listed than it holds, go on to page 2, 3... until one is known, at
   most `catch_up_max_pages`.
3. Skip if `is_seen` for this watch, or if `check_summary` drops it (not saved: the check is free).
4. If `may_spend` allows: `fetch_detail`, `check_detail`, first photo, `photo_hash`,
   `Deduper.check`, then `save_listing`, dropped listings and suppressed relists included, so they
   are not opened again. Check before saving, or the listing finds itself. POSSIBLE_RELIST goes on,
   with `AlertDraft.possible_relist`.
5. First read: `judge(FIRST)` with up to 4 photos, then `decide`.
6. If that says ALERT and `may_spend` allows, second read: `judge(SECOND)` with up to 10 photos,
   then `decide` again with the second verdict and `DealInput.second_read`, which replaces the
   first, except that `instructions_in_listing` stays true if either read said so.
   The same when the first decision is not ALERT only because of a junk mark that is
   `FilterResult.as_is`: if `decide` with the first verdict and `second_read=True` would say
   ALERT, the second read is made, within the same daily limit, and decides. Without it the unit
   stays junk; `unconfirmed` is not set, since no alert was due.
7. ALERT: `create_alert`. TOO_EXPENSIVE: `put_reread`. Anything else: done.

If two watches find the same listing, one opened page may serve both.

Work order. One budget, `max_requests_per_day`, and one order:

1. Searches. The search pages still due before 00:00 JST are kept back before anything else is
   asked, so the app never goes blind before the day ends.
2. Sold pages of models without a price.
3. Listings, as the hour allows: what is left after 1, divided by the hours left; what an hour does
   not use carries over. The watch with the fewest openings today goes next, so a broad watch
   cannot starve the rest. It opens, in this order: price drops and deals by the look of them (the
   title names the model and the price would alert), new or already on sale; then other new
   listings, for 3 hours.
   A new deal of a watch that is not far above the average goes before all of this and may use up
   to half of what later hours would have.
   Photos follow the price: 4 for the first read if the total could alert, else 1. A verdict on one
   photo never decides an alert; the listing is read again with 4.
4. Other listings that were on sale before the watch looked, and titles that are hardly the
   product (`matching.looks_like_extra`): only when nothing of 3 waits, again by turns.
5. Daily prices, then re-reads.
6. With nothing else to do, by day, and with no more than a quarter of the day's requests: pages
   2 to `catch_up_max_pages` of each search every 3 hours, then near misses within 15% of their
   line every 2 hours. The further pages show listings that left page 1 long ago: one opened
   before whose price fell is read again at once, one never opened is opened if it could alert as
   it is (5 of a watch at a time), and the rest is set aside for nothing.

After a stop, when many searches are due at once, one deal by the look of it is opened between
two searches, so that it does not wait for all their pages. A title that offers a unit without
naming the model is such a deal if it would alert as any wanted model. Of the listings that are
neither new nor such deals at most 300 a day are opened: a new search or a long stop brings
hundreds at once, and each costs a read by Claude.

A page that failed three times is tried once a day more, twice; then it is left alone.

A listing is never dropped for its age while a search still shows it: it waits until it is opened,
out of reach, or gone from the search page for a day.

Comments: the item page's questions and answers go to Claude with the description. The seller's
answers count as the seller's word, the newest first of all; others only ask. No names are kept.
A new answer of the seller voids the stored verdict, as an edit does. The free word filters do not
look at comments.

After an alert its page is opened again 1, 4, 12 and 24 hours later, while it is on sale. If the
seller has changed the listing or written a comment, Claude reads it anew. One FOLLOW_UP notice, with
sound, if it no longer alerts or if `works` differs from what the owner was told; else silence. Apart
from these nobody opens a listing again for a comment alone.

A refused listing: whatever page of a listing brought a block is never asked for again, also after the
owner has lifted the block. That costs one listing at most, and spares a second stop for the same one.

Lots and extras: the verdict says how many units there are (`units`) and which of the pack's
`extras` come with them. `decide` takes the usual price `units` times, as junk if the worst unit
does not work or was not tested, and adds `rules.EXTRA_PERCENT` of each extra's NORMAL usual price.
`DealDecision.worth_jpy` is for the whole listing, so everything that compares it with `total_jpy`
stays as it was. Before a listing is opened only its title is known: `reach.reach_price` divides
the price by `lot_size` and takes off what the named extras would add, and that is the price the
out-of-reach rule below sees. Once the page is open, a junk mark that is `as_is` does not put the
listing out of reach at the price of a working unit (`surely_junk`).

Price first: the search page already shows the price, and opening a listing costs a page
and a photo, or more if it may alert. A listing is out of reach when its price is above the highest price at which it could
alert (for any wanted model it may be, by its title) divided by 0.7: for a plain watch, above the
usual price. It is not opened, judged or recorded, so a lower price on a later search page, or an
edit, makes it new. If only its own page shows that it is out of reach, neither photos nor a read
are paid for. A price that cannot be worked out yet puts nothing out of reach.

While a model has no usual price yet, no max applies and today's tries at its sold page are not
used up, its listings wait in the queue: reading them could not lead to an alert.

Judge errors. `BudgetExceeded` and an unusable answer on the first read mean `verdict=None` (text
only, so "check yourself"); on the second read, the first verdict with `unconfirmed=True`.
`AIUnavailable` or a timeout on the first read is not an answer: the listing goes back to the queue
and is tried again after 5 minutes, up to 3 times, then text only. The TEXT_ONLY notice, and the same
words in /status, only after 3 failures over 10 minutes; at most once per JST day.

Sending: `mark_sending` (committed) → `send_alert` → `mark_sent`. `NotDelivered` → `mark_pending`,
try later. `DeliveryUnknown`, or SENDING found at start-up: leave it and show it in /status. So a
restart never repeats an alert. `late` is set just before sending. `silent` is `rules.is_quiet`.
Alerts already decided go out while blocked, but not while paused. When a waiting alert is cancelled
because its watch was paused or deleted, the listing goes back to other active watches that found it.

Price on the search page: when a search shows a listing that was opened before below its stored
total, it is re-read at once, whether or not it is on the re-read list.

Re-read list: only what is within 1.4 times the price at which it would alert.

A usual price that rose (compared at the start and after each sold page, so a rise during a stop
counts too) is treated like an edit of the watches that use it, without the owner: every stored
listing first seen in the last 14 days that did not alert is decided again from what is stored,
free of charge, and what would alert now has its page opened before ordinary new listings: 20 of a
watch at a time, the same page twice at most. What the searches left unopened as too dear is
looked at anew.

Set aside: whatever a search showed and nobody judged is stored with title, price, reason and
time (`Store.set_aside`, `SetAside`): dropped by which word, too dear against which limit, dropped
from a full queue, given up after failures, refused, gone. `purge` deletes it after 30 days.
`python -m dealfinder.ops.why <watch or listing id>` shows it, read-only. What a full queue dropped
is looked at anew when the queue has room again.

Morning report: one DAILY notice at the first step after 08:00 JST, silent, with yesterday's and
last night's figures (`DayReport`): what was opened and why nothing or little came, the nearest
misses with their links, stops and their cause. The same figures for today are in /status.

Re-reads: each due entry of an active watch gets `fetch_detail`. Gone, sold or older than 30 days:
remove. Title, description, condition or photos changed: the stored verdicts are about another text,
so run `check_detail` and the reads again before any alert. Total fell: decide again with the stored
verdict, second read if it was never done, trigger PRICE_DROP. Otherwise move `next_read_at` by 6 h.

Prices, once per JST day, and soon after a watch is added: for each of `Targets.price_jobs()` one
SOLD page → `classify_sold` → `record_sold` → `drop_sold` → `refresh`. Then `purge`. Mercari shows
no time of sale, so the 60 days count from when we first saw the listing sold. A pack's extras
have a job each. Each sample keeps its title (30 days, like all seller text) so that
`python -m dealfinder.pricing.audit <database>` can show what a usual price is made of; it opens
the file read-only. `drop_sold` deletes stored samples that the page shows again and that
`classify_sold` now leaves out. Samples from before titles were kept (title None) count only until
`deal.min_sales` others are there. The usual price stays a plain median: half of the samples
would have to be wrong to move it far, and the rules above keep the wrong ones out.

No successful poll for `no_poll_limit` (two polls plus 5 minutes; not paused, not blocked, not
just woken): one NO_POLL notice, then RECOVERED when it works again.

Photos count against the Mercari limit, one request each. Pass image bytes to Claude and Telegram,
never Mercari URLs.

## Telegram

Everything works with buttons and commands. A plain sentence is a shortcut that needs Claude.

| The owner sends | The bot does |
|---|---|
| any sentence, or `/add <words>` | shows the watch it understood; saved only after **Confirm** |
| `/list` | the watches, each a button |
| `/watch <id>` | its card, with buttons: price, max, % of usual, words, exclude, condition, junk, modded, bundles, check yourself, must-haves, models, priority, Pause, Delete |
| `/set <id> <field> <value>` | the same without buttons |
| `/pause [id]`, `/pause off`, `/resume [id]`, `/delete <id>` | without id: the whole app; `/resume` alone is `/pause off` |
| `/max <id> <yen or off> [model] [junk]` | the max total |
| `/junk`, `/modded` `on` or `off` | the global switches |
| `/settings` | quiet hours, poll pace (never faster than config) |
| `/status`, `/help` | |

- The add menu offers the packs that no watch uses. Without Claude, `/add` takes the text as search
  words, and buttons do the rest.
- Confirm is needed to add, resume, delete, or change search words, pack or priority. The message
  says what it costs: searches in use, and which watches will be polled how much slower. Other
  changes apply at once. Check with `Targets.preview` and `demands_with` before saving; on
  `StaleWatch` show the card again.
- Before Confirm nothing is stored: after a restart the buttons answer "please send it again".
- Mute under an alert mutes that model in the watch; a watch without a pack is paused.
- An alert names its watch, and says so if it may be a relist.
- Not changeable from Telegram, and the parser cannot express them: AI spend caps, the chat ID,
  the Mercari limits, and that fakes never alert.

## Fakes

```python
from fakes import make_world


async def test_something(tmp_path):
    w = make_world(tmp_path)  # clock, config, packs, source, store, pricing, judge...
    w.source.change("m90000000001", price_jpy=4000)
    w.telegram.fail_with = NotDelivered("offline")
    w.clock.jump(timedelta(hours=8))  # the Mac slept
```

The world has a watch for each group of fixtures, `w.watch_ids["lens"]` for example;
`make_world(tmp_path, watches=False)` has none. Use the fake of everything except your own package. `make_world(tmp_path, auto_clock=False)` makes
sleeps wait for `await w.clock.advance(seconds)`. `FakeStore` and `FakePricing` follow the
documented behaviour, so your tests can be run against both them and the real thing. The
packs and watches in `fakes/samples.json` are invented.

## Fixtures and labels

One JSON file per listing, `ListingFixture` in `fixtures.py`, the same format for the invented
ones (`fakes/fixtures/`) and the recorded ones (`fixtures/real/<group>/`, with photo files beside
them). Recorded search pages are `<name>.page.json`. Files recorded in format 1:
`python scripts/convert_to_v2.py fixtures/real`. A recorded listing may lack photos: `note` says how
many the page had. Tests must pass when `fixtures/real/` and
`labels/` are absent.

`labels/<group>-<a|b>.jsonl`, one `Label` per line. `bad_kind` goes with `must_not_pass`. A working
modded or altered unit is `must_not_pass` / `modded`: it may alert, but not as good.

```json
{"fixture_id": "m12345678901", "label": "must_not_pass", "bad_kind": "junk", "model_id": "wh-1000xm4"}
```

## Asking for a change

Do not edit `contracts/`, `fakes/`, `Makefile` or `pyproject.toml`. Write
`contracts/requests/<agent>.md`: what you need, why, the smallest change that would do, and what you
do meanwhile. Then carry on against the current contract.
