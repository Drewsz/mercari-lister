# From packs to watches: what each package must change

Branch `c1-watches`, written against the packages as merged in `a38cd8a`. The design is in
`README.md` (Watches, Flow, Telegram). `contracts/`, `fakes/`, `packs/` and their tests are done; the
packages below are not touched and do not match yet. Suggested order: store, filters, dedup,
pricing, judge, source_mercari, then telegram and pipeline, then ops, then eval.

## For every package

- `packs: Packs` in a factory becomes `targets: Targets`. Look up `targets[watch_id]` on each call.
  Never copy it or build an index from it in `__init__`. KeyError = the watch was deleted meanwhile.
- `pack_id` on `FilterResult`, `JudgeResult`, `ListingRecord`, `AlertDraft` and the re-read entry is
  now `watch_id`. A pack is only a source of knowledge; `Target` has the pack's fields.
- `is_seen`, `get_record`, `get_stored` and `check` take `(listing, watch)`.
- Renamed: `WatchEntry` → `RereadEntry`; `put_watch`, `due_watches`, `remove_watch`, `watch_count` →
  `put_reread`, `due_rereads`, `remove_reread`, `reread_count`; `HealthStatus.watch_count` →
  `reread_count`; `SoldSample.sold_at` → `seen_sold_at`; `reference_result` → `filter_listing`.
- Gone: `TRACKED_MODELS`, `MAX_SEARCHES`, `ModelSettings`, `ModKind`, `Reshell`,
  `ItemKind.CONSOLE/BOX_ONLY/PARTS/SOFTWARE`, `JudgeVerdict.reshell/mods/firmware_modded`,
  `ListingSummary.sold_at`, `PaceConfig.no_poll_warning_minutes/late_after_minutes`.
- No product name or product term in code: `tests/contracts/test_product_neutral.py` lists them.
- Tests: `w.packs` → `w.targets`; `fixture.pack_id` → `w.watch_ids[fixture.group]`;
  `expect.filter_result` → `expect.filter`, which holds only what must match.

## store (`sqlite.py`, `database.py`) - large

- `schema.sql` is version 2: composite keys `(listing_id, watch_id)` in `listings`,
  `listing_content`, `judge_results`, `rereads`; `watch_id` in `alerts`; new state `cancelled`; new
  tables `watches`, `watches_revision`; `model_settings` is gone; `sold_samples.seen_sold_at`; quiet
  hours and pace in `global_settings`. No migration: there is no live data. A file of version 1 must
  be refused with a clear message, not changed.
- New: the `WatchStore` methods. Each change raises `watches_revision` in the same transaction.
  Ids are `w<n>`, never reused. `update_watch` with other phrases or pack also deletes re-read
  entries, and sold samples and usual prices whose model id is the watch id.
- New: `forget_unalerted`, `reread_entries`, `cancel_alert`.
- `put_reread` over the limit: the watch with the most entries loses its oldest.
- `create_alert` looks for an open or sent alert of the listing under any watch, ignores CANCELLED,
  and raises NotFound for an unknown (listing, watch).
- `add_feedback(MUTE)`: add the model to `spec.muted_models` (watch with a pack) or set the watch
  PAUSED (without), in the same transaction, instead of writing `model_settings`.
- Wrap `sqlite3.Error` in `StoreError`. The fake now orders results by `judged_at` and purges by
  record age, as you asked. `purge` must join on both key columns.

## filters (`listing_filter.py`) - small

- Drop `self._packs = dict(packs)`: it would hide edits.
- `check_summary` = `filter_listing(target, listing, title_only=True)`, `check_detail` =
  `filter_listing(target, listing)`, `classify_sold` = `matching.classify_sold(target, listing)`.
  They cover condition, seller stars, exclude words, sale format and price range. Nothing else is left.
- All five flaws you reported are fixed in `matching.py` and `COMMON_WORDS`.
- `test_pack_cases.py`: use `matching.plain_target(pack)`. All pack cases pass.

## dedup (`deduper.py`) - small

- `is_seen(listing_id, watch_id)`; `check(listing, watch_id, first_photo_hash, total_jpy)`.
- **Split the rule.** Same listing id (another watch alerted) or same normalised title: RELIST or
  RELIST_CHEAPER as today, against the lowest alerted total. Else a photo match alone:
  `POSSIBLE_RELIST`, with `matched_listing_id`, whatever the price. It no longer suppresses. Look at
  all title matches before any photo match.

## pricing (`engine.py`, `reading.py`) - medium

- Remove the `_models` and `_price_model` indexes; use `targets[f.watch_id].model()` and
  `.price_model()`. A verdict's model outside this target counts as None.
- `reject_reason`: `item_kind` not PRODUCT or UNCLEAR.
- `mod_kinds()` goes. `Classification.mods` = `f.mods`, then `v.alterations`, or `"altered"` when
  `altered` is YES without any. `ALTERED.SUSPECTED` is a doubt: "possibly altered". The risk line
  for a mark only the text gives: `"text mentions: <kind>"` for each kind.
- New doubts: must-haves UNCLEAR, or NONE_ASKED though the watch asks for some; NOT_APPLICABLE when
  `target.can_be_tested` is true. Add "not confirmed: ..." for `v.unmet` to the risks.
- `decide`: `rules.excluded_by(unit, verdict, target.rules, switches)` → SWITCHED_OFF with
  `excluded_by`; muted from `rules.muted_models` (model or price model); `percent_of_usual` into
  `is_below_usual`; max from `rules.owner_max_jpy`.
- `record_sold`, `refresh`: only `seen_sold_at`.

## judge - medium

- `prompt.py`: `SYSTEM` may name no product: "second-hand listings of {anything}" with "the
  product described in the notes". Fields to rewrite: `item_kind` (product, packaging, part,
  accessory, other, unclear), `works` (add not_applicable), `altered` and `alterations` (replace
  reshell, mods, firmware_modded; an import is "no"), `must_haves` and `unmet`. The damage examples
  (dead pixels, hinge, buttons) come from the notes' faults.
- `reference_notes(target, ...)`: start with `target.product`; title "Signs of alteration"; add
  `model_signs` as "How to tell the models apart (not a fault, not an alteration)"; leave out empty
  sections, as a watch without a pack has hardly any; if `complete.required` is empty, say so; if
  `can_be_tested`, say that not_applicable is no answer. Add the owner's `rules.must_have` as
  trusted text, each with "check this". The second-read line must not mention shells.
- `judge.py`: `PHRASE_FIELDS` = damage, missing_parts, fake_signs, alterations, unmet, reasons.
  Fill `watch_id`, `must_have` and `prompt_version` in `JudgeResult`. KeyError, not ValueError, for a
  missing watch. Pass `read.effort` in the request.
- `client.py`: use `request.effort` instead of `EFFORT`.
- **Two calls at once on the machine.** Choice: two lock files next to the ledger,
  `<ledger_path>.slot-0.lock` and `-1.lock`, taken with `fcntl.flock(LOCK_EX | LOCK_NB)`; if both
  are held, `clock.sleep(0.5)` and try again. Take a slot before reserving, keep it through the
  retries, release it in `finally`. The kernel frees it if the process dies, so there is nothing to
  clean up. Number of slots: `ai.max_parallel_calls`. `create_paid_ai` therefore takes `storage`
  as its second parameter. The semaphores can go.
- New `create_watch_parser(paid_ai, packs, ai)`: `WatchParser.propose`, schema `WATCH_JSON_SCHEMA`,
  purpose `watch_text`, first-read model. Give it the packs' ids, names and models, and `current`.
  Validate with `WatchSpec`, and with `watches.make_target` for unknown models.

## telegram - large

- `Bot` and `Commands` take `targets`, `watch_parser`, `pace`. No index of models at start-up.
- The flow in README, "Telegram": `/list`, `/add`, `/watch`, `/set`, `/pause [id]`, `/resume`,
  `/delete`, `/max`, `/settings`, and plain sentences; watch buttons with data `w:...`, 64 bytes at
  most; Confirm with the poll plan before and after. `/add` no longer unmutes: that is a button on the
  watch's card. HELP must not use a real model as its example.
- Refuse a change over `pace.max_active_searches` (`searches_of(targets.demands_with(...))`), and
  explain what could be paused.
- Pausing or deleting only sets the state; the pipeline cancels waiting alerts.
- The sentence goes to `watch_parser.propose`. On `AIError`, or with `None`, fall back to
  `spec_from_words` and say so. Only text from the owner's own chat may reach it.
- `text.py`: name the watch in the alert; `MODDED ({' + '.join(unit.mods)})`, through `untrusted`,
  as alterations are Claude's words; "Possible relist: same photo as an earlier alert" when
  `possible_relist`; "product only" instead of "console only"; `is_late` needs the `late_after` of
  the watch's interval, so use `alert.late` alone.
- `/status`: RunState.IDLE ("No active watch"), active watches, slowed watches, `unopened_today`,
  `reread_count`, `Targets.problems()`.
- `send_alert(..., silent=)` → `disable_notification`.

## pipeline - large

- `_searches` and `_models` from start-up go. Each step asks `targets.active()`; the key of a
  search is `watch_id:keywords`. Each watch has its own due time from `poll_plan(...).pace_of(id)`
  and `poll_interval(now, pace, watch_pace)`. No active watch: no request, `RunState.IDLE`, no
  NO_POLL warning.
- `_gap` splits: `catch_up_after(interval)` for reading on, `no_poll_limit(shortest interval)` for the
  warning and for noticing sleep. `late_after(interval, pace)` replaces `late_after_minutes`, also in
  `sending.py`. `_can_spare` uses the plan's `pages_per_day`, not a count of searches.
- `Candidate` and `Saved.queue` are keyed by (listing, watch). If two watches want one listing,
  open the page once and use it for both. `_check` no longer hands a WRONG_MODEL listing to
  another pack: the other watch finds it itself.
- Shares: count openings and second reads per watch and JST day in `Saved`; ask `may_spend` before
  each. Over the share: leave it closed, count it in `unopened_today`, one TOO_BROAD notice per
  watch and day. No second read left: `unconfirmed=True`. `NEW_LISTING_REQUESTS_PER_DAY` becomes
  `openings_per_day * 5`.
- When `store.watches_revision()` changes: drop queued listings of watches that are not active;
  `cancel_alert` their PENDING alerts; for a watch with a new `revision`, `forget_unalerted`, and
  decide its `reread_entries` again from `get_stored`: check the stored detail, then the stored
  verdict, unless `must_have` differs. Fetch the page again before an alert. Keep the last handled
  revision of each watch in `Saved`.
- Re-reads: skip entries of paused watches.
- Prices: `targets.price_jobs()` replaces `_base_models`; the job names the watch for
  `classify_sold` and the models to refresh. A new watch has no usual price, so the existing
  `never_known` rule reads its sold page first.
- `DedupStatus.POSSIBLE_RELIST` goes on as NEW_LISTING, with `AlertDraft.possible_relist=True`; keep
  that in `Candidate`, as with `trigger`, so that it survives a crash. Fill `watch_id`, `watch_name`.
- Quiet hours: `silent=is_quiet(now, settings)`.
- After `/pause off` (`blocked_reason` back to null) call `source.clear_block()` once, never
  otherwise. Then drop "restart the app" from the BLOCKED notice.
- `tests/pipeline/simulate_day.py` uses `MAX_SEARCHES` and `USUAL`: use `fake_watches()` and
  `usual_prices()` from `fakes.data`.

## source_mercari - small

- `sale_format=SaleFormat.FIXED_PRICE` on summaries and details. If an item page turns out to be an
  auction or a shop product, say so instead.
- `seller_rating=SellerRating(stars=..., reviews=...)` from the item page.
- `clear_block()`: `self._blocked = None`.
- Your notes on times, TRADING, memory and left-out products are now in the docstrings.
- `record.py`: `ListingFixture(format=2, group=...)`, `filter_listing(plain_target(pack), detail)`;
  the examples in the docstrings name a product. Recording without a pack is possible with
  `watches.make_target`.
- **Files already recorded in format 1**: `python scripts/convert_to_v2.py <folder>`, in place and safe
  to repeat; it takes listings and search pages. Run it on `fixtures/real` and on any folder still
  waiting for review.
- Retention of recorded files: a question for the owner, see the end.

## ops (`app.py`, `packages.py`, `cli.py`) - small

- After opening the store: `seed_watches(store, packs)`, then `targets = Targets(packs, store)`, and
  pass `targets` where `packs` went. Log `targets.problems()`.
- `Factories.watch_parser`; build it from the same `paid_ai`; None without a key. `create_paid_ai`
  gets `config.storage`. Argument order of telegram: store, targets, watch_parser, pace, clock.
- `cli.py`: no packs is not an error any more.
- Local config files need the new `[pace]` keys; unknown keys are refused, so old ones must go.

## eval - medium

- Fixtures have `group`; labels are `<group>-<a|b>.jsonl`. `Truth.pack_id` → `group`.
- Evaluate with targets: `{pack.id: plain_target(pack)}` works as `Targets` for filter, judge and
  pricing in practice, but the factories ask for `Targets`: fill a `FakeStore` with
  `spec_from_pack(pack)` for each pack and map group → watch id.
- `split.py`: `_OneAlerted.get_record(listing_id, watch_id)`, `ListingRecord(watch_id=...)`,
  `check(..., watch_id, ...)`. It takes `matched_listing_id` as "same item", and POSSIBLE_RELIST sets
  that too: good here, as it keeps look-alikes on one side of the split.
- `wiring.py`: `create_paid_ai(key, config.storage, ledger, ...)`. `record.py`: old recordings do not
  match the new prompt, so the reads are paid for again.
- `_could_be_good` loops over `pack.models`: use the target's.

## Packs (done here)

Converted by `scripts/convert_to_v2.py`; no source or fault was changed. `reshell_signs` →
`alteration_signs`; `mods_hardware`, `mods_firmware` → `mods: {hardware, firmware}`; the words that were
common only because all packs were consoles moved into each pack. By hand: `model_signs` (gamecube),
`family_names` (gb-classic), `accessory` words (gba-sp), 9 exceptions in psp that are no longer needed,
and 10 new cases. The other handheld packs could use `accessory` words too.

## Requests: all answered

filters 1-5, store, judge, pipeline 1-2, source_mercari 1-5 and the three pack requests are in. One is
left out: row 3 of pack-gb-classic (カラー written apart), which an exception in the pack can now do.
source_mercari 6 is for the owner: recorded listings hold descriptions and photos and nothing
deletes them; the 30-day rule covers only the app's database.
