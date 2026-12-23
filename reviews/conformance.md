# Review: do the real packages fit together

Reviewed 2026-12-23, on a copy of the code as it was at 20:09 JST (the pipeline was still changing; line numbers are from 20:12).
Setup: real store, filters, dedup, pricing, judge, ledger, telegram, pipeline and rate limiter, joined up. Scripted: Mercari, Claude's answers, Telegram's server. Search results carried only what the real source fills in. Listings and prices are invented.

**Verdict: not ready for live use.** Usual prices come out ¥1,000 too high (1), and the first day's old listings use up the day (2). Restarts repeat no alert.

## Must fix before live use

### 1. Every usual price is about ¥1,000 too high
- **Where:** `src/dealfinder/pipeline/prices.py:99`, with `source_mercari/source.py:94` and `contracts/rules.py` (`total_price_jpy`). Owner: pipeline; the integrator for the contract text on `SoldSample.total_jpy`.
- **Scenario:** a search page does not show who pays shipping, so the real source leaves `shipping` UNKNOWN on every sold listing. `total_price_jpy` then adds ¥1,000, which is careful for a listing on sale but wrong for a sold one. The live listing is opened, its 送料込み is read, and nothing is added.
- **Evidence:** the real source on an invented sold tile of ¥3,000 gives `shipping=unknown`, counted as ¥4,000. End to end, 12 sales at ¥3,000 gave "Usual price: ¥4,000", and a listing at ¥2,700 went out as **GOOD, 32% below usual**. It is 10% below.
- **Cost:** false deals, worst for cheap things. With postage included in both prices:

  | Really sells for | The app says | Alerts up to | That is, of the real price |
  |---|---|---|---|
  | ¥2,000 | ¥3,000 | ¥2,100 | 105% |
  | ¥5,000 | ¥6,000 | ¥4,200 | 84% |
  | ¥10,000 | ¥11,000 | ¥7,700 | 77% |

- **Why no test saw it:** `to_summary` (`contracts/fixtures.py:120`) copies shipping, condition, seller and listing time from the item page into search results, and the day simulation sets 送料込み on everything.
- **Smallest fix:** for a sold sample with UNKNOWN shipping use `listing.price_jpy`. Make `to_summary` leave out what a search page does not show. Delete sold samples and usual prices from any database already in use.

### 2. On the first day, old listings use up the openings and new deals stay closed
- **Where:** `pipeline/listings.py:111` and `:136`, `pipeline/shares.py`. Owner: pipeline.
- **Scenario:** a watch's first search queues everything on page 1 that passes the title filter, however old. These count against the 400 openings a day like new ones.
- **Evidence:** 5 watches, 100 matching old listings each, started 08:00 JST, one new deal per watch every hour from 09:07 to 22:07. All 400 openings were gone by about 10:00. Of 70 new deals **2 were alerted**. The owner got a "too broad" notice about his watches. Giving search results a listing time, as the fakes do, helps little (5 of 70).
- **Assumption:** 100 matches a page is my guess. The first start makes 9 watches from the packs, so about 45 matches each is enough to fill the day.
- **Cost:** almost no alerts on the first day. For one watch, the same can follow an edit (5). The day simulation reports only its second day, so it does not show this.
- **Smallest fix:** mark candidates from a search that has no earlier success as backlog, open them after new ones, and let them use at most part of the share (half, say).

## Should fix

### 3. One failed price page, or a restart during it, throws away the listings on sale
- **Where:** `pipeline/prices.py:51-58` and `:76`, `pipeline/pipeline.py:130`. Owner: pipeline.
- **Scenario:** listings wait for the first usual price only until the sold page has been tried once. After a timeout or a restart in that moment they are opened, read by Claude, found "not enough data", and never looked at again. The price arrives 10 minutes later or sooner.
- **Evidence:** 5 deals, no failure: 5 alerts. First sold page fails once: price known later, **0 alerts**, 5 paid reads. A kill while the page was being read lost both deals of that watch (at all 6 steps tried). Pausing the watch at that moment does the same.
- **Related:** a watch with no usual price and no max pays for reads that cannot alert: 30 listings gave 30 openings, 60 photos, 30 AI reads. When 12 sales were known the next day, none was looked at again.
- **Smallest fix:** while a model has no usual price, no max applies and tries are left today, leave its listings in the queue.

### 4. An alert that never went out blocks later alerts for the same listing
- **Where:** `store/sqlite.py:290-294` (`create_alert`), `pipeline/sending.py:103`, `pipeline/listings.py:301` and `:333`. Owner: store and pipeline; the contract of `create_alert` allows it, so the integrator too.
- **Scenario A:** watches a and b find one listing while Telegram is down. b is handed a's waiting alert and counts as done. The owner deletes or pauses a: that alert is cancelled, and b never alerts. Run: 0 messages.
- **Scenario B:** Telegram answers a's alert with one 502, so it stays SENDING for good, as intended. Later the price falls from ¥7,500 to ¥2,000 and b wants to alert. It is handed the stuck alert, and the listing leaves the re-read list. Run: 0 messages; /status shows the old alert at the old price.
- **Smallest fix:** A: when an alert is cancelled, put the listing back in the queue for other active watches that have a record of it. B: let a SENDING alert block only the same or a higher total, as a SENT one does. This also needs the `alerts_one_open` index narrowed to `pending`.

### 5. Any edit reads the whole page again, even a new name
- **Where:** `pipeline/pipeline.py:200`. Owner: pipeline; README "Edits".
- **Scenario:** name, priority and the Mute button raise the revision like any other edit, and `forget_unalerted` makes every listing that did not alert new again.
- **Evidence:** renaming a watch with 100 known listings: 100 pages opened again and 100 AI reads paid again. Muting another model in a pack watch with 60: 60 and 60.
- **Cost:** money, requests, and that watch's share of the day.
- **Smallest fix:** remember the last spec, and forget only if something other than `name`, `priority` or `muted_models` changed. Unmuting must still count.

### 6. A watch for a box, a case or a spare part can never alert
- **Where:** `contracts/matching.py:185` with `COMMON_WORDS` in `contracts/packs.py`. Owner: integrator.
- **Scenario:** the common skip words (箱のみ, ケースのみ, 説明書のみ, 部品取り, 互換品) assume that the owner wants the complete unit. They also apply when they are his own search words.
- **Evidence:** the watches "Leica M6 箱のみ" and "iPhone 15 ケースのみ" dropped every match. No page was opened, no usual price was made, and nothing told the owner. This breaks the rule that the app is not tied to a kind of product.
- **Smallest fix:** without a pack, ignore a common word that is part of one of the watch's own phrases.

## Minor

7. **The old product can alert under the new one** (`pipeline/listings.py:399`; pipeline). If the owner changes the search words in the seconds while a listing is re-read, and that page fails, the entry is put back on the emptied list. A watch without a pack keeps its model id, so the old verdict still fits. Run: a lens at ¥9,900 went out as "camera, GOOD, 95% below usual". Fix: put it back only if the revision is unchanged.
8. **Pause loses the deal being read** (`pipeline/pipeline.py:196`, `listings.py:203`; pipeline). Paused during the AI read and resumed 20 minutes later: the listing counts as seen and never alerts. The README says "dropped", but a listing not yet opened does come back. Fix: on pause, forget saved listings whose candidate was still in the queue.
9. **"LATE, may be gone" on a page read seconds ago** (`listings.py:447`; pipeline). After `/max` made a waiting listing a deal, the alert said "Late: 3 days old, may be gone". Fix: use the re-read time, as for a price drop.
10. **"Everything up to it alerts" is not true for junk** (`telegram/dialog.py:78`; telegram). After `/set w1 price 15000`, a ジャンク unit at ¥3,000 did not alert, because junk has its own max. Fix: say so in the text.
11. **A muted base model leaves its import shown as ON** (`telegram/dialog.py:840`, `wanted` in `contracts/watches.py:193`, against `pricing/engine.py:82`). The DSi XL import shows "ON" while pricing answers MUTED. Fix: let `wanted` look at the price model too.
12. **A leftover console word in the shared prompt** (`judge/prompt.py:65`; judge): "true if games or extras". Fix: "true if extras".

## Checked and found sound

- **A watch without a pack or any console link, all the way:** sentence → real parser → Confirm → sold page → filter → both reads with a must-have → pricing → alert with "Pause watch". It works, apart from 1. Without Claude it alerts as CHECK YOURSELF, and exclude words hold.
- **Restart:** the app was killed at each of 383 steps (every request, AI call, send and database write). No alert was sent twice. A kill between `mark_sending` and the send left the alert SENDING and shown in /status, as the contract wants. The only silent loss was finding 3.
- **The owner acting mid-work:** pause (resumed 20 minutes later), edit, delete and pause-all, each at 128 steps. No repeat, no alert for a deleted watch except one already being sent, and no loss from an edit or pause-all. Pausing one watch lost something at 14 of 128 steps: 9 are finding 8, 3 are waiting alerts cancelled as the contract says, 2 are finding 3.
- **Units and time:** yen, micro-dollars, UTC storage, JST days, quiet hours over midnight, 02:00 and 06:00 pace: read through, no fault but 1.
- **Errors:** those of source, AI, ledger and Telegram are handled by their callers. A StoreError ends the step, and ten in a row restart the app.
- **Fake against real:** the fake store and the real one agree by reading. `to_summary` is the difference that matters (1).

## Not checked

- Real Mercari pages, real Claude answers, real Telegram. How many listings really match on page 1 (2) and how often sold listings include postage (1) need the recorded data.
- Two copies of the app on one database; a full or damaged disk.
- Code changed after 20:12.
