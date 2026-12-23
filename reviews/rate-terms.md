# Review: access limits and terms rules

Reviewed 2026-12-23. All tests ran offline: fakes, or real Chromium with every request answered locally and DNS off. No request went to Mercari.

**Verdict: not ready for live use.** The pace and the daily cap hold. The stop after a block does not hold in three cases (1 to 3).

## Must fix before live use

### 1. Many blocks that arrive with status 200 are not seen as blocks
- **Where:** `src/dealfinder/source_mercari/browser.py:129-135` (the branch for a page without the expected layout), `:51-54` (word list), `:238` (CAPTCHA check); `source.py:152` (photos). Owner: source_mercari.
- **Scenario:** Mercari answers 200 with a challenge, a login page or a notice instead of listings. In that branch the code only searches the text for eight phrases. It does not call `_check_address` or `_refuse_captcha`; both run only when the listings did appear.
- **Evidence** (real Chromium, invented pages):

  | Page, status 200 | Result |
  |---|---|
  | visible CAPTCHA frame, no listings | SourceChanged, not stopped |
  | script redirect to `login.jp.mercari.com` | SourceChanged, not stopped |
  | "Verify you are human", "Checking your browser" | SourceChanged, not stopped |
  | 「アクセスが一時的に制限されています」, 「通常と異なるトラフィック」 | SourceChanged, not stopped |
  | photo server sends an HTML page saying "Access Denied, captcha" | SourceChanged, not stopped |
  | "Access Denied" page; CAPTCHA frame beside listings | SourceBlocked, correct |

  The block wordings are my guesses; no real Mercari block page has been seen.
- **Cost:** the app keeps sending. With every page failing this way, the pipeline on fakes made 317 requests in 6 hours. The owner is told only that pages cannot be read.
- **Smallest fix:** in the timeout branch call `_check_address` and `_refuse_captcha` before returning; treat a photo answered with `text/html` as SourceBlocked. As word lists always miss some, also stop when about 3 different pages in a row lack the known layout.

### 2. A detected block is lost if the browser tab does not close cleanly
- **Where:** `browser.py:200-204`. Owner: source_mercari.
- **Scenario:** a 403 or 429 is seen and SourceBlocked is raised, but `page.close()` in the `finally` runs first. If it fails, its error replaces SourceBlocked. If it hangs, the 120 s limit in `pipeline/traffic.py:59` ends the call as a timeout. Playwright's `Page.close` has no timeout and passes on every error except "target closed".
- **Evidence** (fake tab, HTTP 429 seen each time):
  - close works: SourceBlocked, source stopped
  - close raises: `SourceUnavailable`, source not stopped
  - close hangs: `TimeoutError`, source not stopped
- **Cost:** nothing is saved or told to the owner, and requests go on. It needs a refusal and a browser fault together, so it is rare.
- **Smallest fix:** record the block in the source inside `watch()`, the moment the response is seen, and check that record after `_run` however it ended. Put a short timeout on `page.close()` and ignore its errors. This also catches a refusal that arrives while the tab closes, which is ignored now.

### 3. A block stops only the process that met it
- **Where:** `contracts/ratelimit.py:33` (shares pace and count, not the stop); `record.py:76-84` (`BLOCKED` in the output folder, checked only at the start of a run); `pipeline/traffic.py:80` (saved in that clone's database). Owner: contracts, then source_mercari and pipeline.
- **Scenario:** the recorder gets a 429 while the app or a second recorder runs, or the other way round. `docs/running.md` tells the owner to run the app from a second clone, with its own `data/`, so neither sees the other's stop. A new clone or a deleted database also starts unblocked.
- **Evidence:** recorder A got a 429 and wrote `BLOCKED`. Recorder B, already running in the same folder, opened 5 more pages, all it had left. An app source on the same limiter file also opened its page.
- **Cost:** traffic goes on after Mercari said no.
- **Smallest fix:** keep the stop beside the shared count in `~/.dealfinder/`; `acquire()` refuses while it is set, and `clear_block()` removes it. Until then, never run the recorder and the app at the same time.

## Should fix

### 4. The owner's own docs do not say what one "request" really is
- **Where:** `docs/running.md`; `src/dealfinder/telegram/text.py:219`; `contracts/README.md` and `contracts/config.py:43`. Owner: ops, telegram, contracts.
- **What is honest:** the contracts README, the config docstring and `browser.py` say that one page makes the browser fetch many files and that the real load is far higher.
- **What is missing:** `docs/running.md` never says it, and `/status` shows "Mercari requests: N of 7,000". Neither says that Mercari's page itself calls Mercari's internal API, which the app does not do on its own.
- **What is too low:** "about 86 with images blocked" is 204 minus 118 for a search page. `browser.py` measured 101 for an item page with images already blocked.
- **Scale:** the 12 seeded searches plan 1,056 search pages a day. At 86 files each that is roughly 90,000 answers a day with an empty cache; the browser cache lowers it by an amount I did not measure.
- **Smallest fix:** two sentences in `docs/running.md`, "Pages and photos opened" in `/status`, and "about 90 to 100" in the contracts.

## Minor

### 5. Up to a few photos are still fetched after the last watch is paused or deleted
- **Where:** `src/dealfinder/pipeline/reading.py:105-116`. Owner: pipeline.
- **Evidence:** all watches deleted at the fifth photo of a second read; 5 more photo requests followed. At most 9 are possible. The global `/pause` does stop at once.
- **Smallest fix:** check the stamp before each photo.

### 6. An unexpected error type makes searches run faster than the plan
- **Where:** `pipeline.py:73` and `:223` (attempts are not saved, only successes); `prices.py:73` (only SourceError counts as a try). Owner: pipeline.
- **Evidence:** with every page raising `ValueError` and a restart after 60 s, as launchd does, there were 1,110 requests in 6 hours; the plan was about 242. The 5 s gap and the daily cap still hold. I found no realistic page change that raises such an error from a search.
- **Smallest fix:** save the time of each attempt, and turn unexpected errors in `MercariSource` into SourceChanged.

### 7. An empty or damaged limiter file sets the day's count to zero
- **Where:** `contracts/ratelimit.py:60-63` and `:67-72`. Owner: contracts.
- **Scenario:** the file is emptied and then written, so a crash or a full disk between the two leaves it empty. **Evidence:** with the cap used up, emptying the file allowed the next request.
- **Smallest fix:** write to a second file and rename it, with the lock on a separate file; refuse when a file exists but cannot be read.

## Checked and sound

- **Pace and cap:** every page and photo passes `limiter.acquire()`. Three real processes with a cap of 5 got 5 slots, never less than 5 s apart. The cap held after the clock went back 3 hours on the same day. By reading: after sleep the monotonic wait goes on, so booked slots do not bunch up. Setting the clock to another day does reset the count.
- **Reaching Mercari:** the import guards report no violation. Telegram's transport refuses other hosts, link previews are off, and photos go to Telegram and Claude as bytes.
- **No login, disguise or own API calls:** plain Chromium, no changed user agent, proxy or cookies; only page and photo addresses are opened.
- **Refusals by status:** any 403 or 429 from a Mercari host stops, also from a frame or worker; only a 403 from the exact affiliate address is ignored. An HTTP redirect to another host or path stops, for photos too (by reading).
- **After a restart:** the app stays stopped and sends nothing. Only a `/pause off` less than 2 minutes old clears a block; the button cannot.
- **No active watch:** no request in 24 hours (existing test).
- **Telegram edits:** the poll cannot be set faster than the config, and the search limit is checked again at Confirm. All work still passes the limiter.
- **Failures:** with every page failing as SourceChanged or SourceUnavailable, 317 and 254 requests in 6 hours against a plan of about 242. No tight loop.

## Not checked

- What a real Mercari block page looks like.
- Refusals inside a service worker: my test did not show whether they are seen.
- The recorder's own measurements in `data/`, left alone as the brief asks.
- Real sleep and wake of the Mac; judged from the code only.
