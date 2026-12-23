# Review: seller and buyer privacy

2026-12-23, working tree on top of 28b4adb. Offline, invented data for every proof. Recorded files
were only counted and pattern-matched; nothing from them is quoted here.

**Result:** nothing private was found in the public repo or its history, and the app's own database
clean-up works for descriptions, verdicts and photo links. The clean-up of *recorded* listings does
not work after a release, and nothing starts it. The first recordings turn 30 days old on 2027-01-22.

## Where personal data goes

| Data | Where | Deleted |
|---|---|---|
| Seller ID | HMAC hash only, in the database and fixtures | never |
| Seller name, avatar | not read by the parser; present in raw HTML (`data/probe`, `unreadable/`) | see 1 to 3 |
| Description, photo URLs, verdicts | `data/dealfinder.sqlite3` | about 30 days, while the app runs |
| Title, listing id and URL | database: `listings`, `alerts.draft_json` | never (4) |
| Photos in the app | memory only | at once |
| Title, description, photos | sent to Claude, unmasked | Anthropic's retention, not checked |
| Title, one photo, link, risks | sent to the owner's Telegram chat | never (5) |
| Recorded listings | `data/recording`, `data/recording-v1-json`, later `fixtures/real` | by hand only, and broken (1, 2) |
| Evaluation answers and questions | `data/eval/` | never (3) |

## Must fix before live use

### 1. `expire` crashes as soon as one listing has been released, and then deletes nothing
- **Where:** `src/dealfinder/source_mercari/review.py:121` (`load_fixture`), with `:79` and `:105`.
- **Scenario:** `release` deletes the raw photos but leaves the raw JSON, which still names them.
  `load_fixture` refuses a fixture whose photo is missing. `expire` reads `data/recording` first, so it
  stops at the first released listing and never reaches `fixtures/real`.
- **Evidence:** two listings recorded, one released, `expire([recording, real])` at day 31:
  `PackError: ... photo file m901-1.jpg is missing`. All descriptions and photos were still there, in
  both folders. The existing test passes because it expires only the output folder.
- **Cost:** the 30-day rule fails for every description and released photo.
- **Smallest fix:** in `release`, delete the raw JSON's description and photo list along with the photos
  (keep the file, it stops a second fetch). In `expire`, parse without the photo-file check, and go on
  after a bad file, reporting it at the end. Test release followed by expire over both roots.
- **Owner:** source_mercari.

### 2. Nothing runs `expire`
- **Where:** `review.py:179` is the only non-test caller. No Makefile target, launchd job, app step or
  line in `docs/running.md` mentions it.
- **Scenario:** recording ends, nobody remembers the command, and listings and photos stay for good.
- **Smallest fix:** call it from something that runs anyway: at the start of `record`, `release` and
  every `eval` command, plus a dated reminder for 2027-01-22. The live app runs from another clone
  (`~/dealfinder`), so its daily purge cannot reach these folders.
- **Owner:** source_mercari, eval; the integrator for the reminder.

## Should fix

### 3. Copies that `expire` does not know
- **Where:** `review.py:120` and `:133`; `eval/__main__.py:68`, `:104`; `eval/record.py:141`.
- **Not covered:**
  - `data/probe/`: raw pages. The two item pages hold the seller's profile link, the label that starts
    with the seller's name, and comment-section markup.
  - `data/recording-v1-json/`: 29 JSON files with descriptions, a copy from the format change.
  - `*.page.json`: titles and thumbnail links, in the raw folder and in `fixtures/real`.
  - `data/eval/answers-*.jsonl` (Claude's reasons and damage notes can repeat the description),
    `data/eval/to-settle.md` (titles and links), and `labels/` notes.
  - Agents' scratch copies, such as a list of 324 real ids and titles, outside the repo.
- **Evidence:** with file dates of 1970, `expire` left the page file, the salt and a `.json.tmp`.
- **Smallest fix:** delete `data/probe` and `data/recording-v1-json` once the recording is done. Add
  page files, `*.tmp` and `data/eval` to `expire`.
- **Side effect to plan for (read, not run):** emptied fixtures no longer match recorded Claude answers,
  so finish labelling, tuning and the held-out run within 30 days of recording.
- **Owner:** source_mercari, eval, integrator.

### 4. Titles stay in the database for good
- **Where:** `src/dealfinder/store/sqlite.py:490`, `contracts/schema.sql` (`listings`, `alerts`).
- **Scenario:** a title like "NAME様専用" names a buyer. `purge` keeps `listings.title` and the title in
  `alerts.draft_json`. The app itself never masks titles; only the recorder does.
- **Evidence:** after a purge at day 400, both titles were still stored.
- **Note:** the contract does this on purpose, for relist matching, and the plan names only descriptions
  and photos. So this is a decision for the owner, not a broken promise.
- **Smallest fix:** relist matching needs only equality, so at purge replace the title with a keyed hash
  of its normalised form, and blank it in the alert.
- **Owner:** contracts (integrator), then store and dedup.

### 5. Telegram and a stopped app keep data without limit
- **Telegram:** each alert's title, photo and link stay in the chat. The app has no deletion, and the Bot
  API lets a bot delete only messages under 48 hours old. Fix: tell the owner in `docs/running.md` to
  set the chat's auto-delete timer to one month.
- **Stopped app:** `purge` runs only inside the running app (`pipeline/pipeline.py:274`). "Remove for good"
  in `docs/running.md` removes the launchd file and leaves the database. Fix: add "delete `data/`,
  `logs/` and `~/.dealfinder`" to that row, with the warning that this also resets the spend count.
- **Owner:** ops.

### 6. The name mask damages product words
- **Where:** `src/dealfinder/source_mercari/record.py:56`.
- **Scenario:** 仕様 ("version") ends in 様, so "ファミコン仕様 本体" becomes "[hidden]様 本体".
- **Evidence:** the packs' own cases `mother3-console` (gb-micro) and `mario-25` (dsi-ll) change model
  after masking, from the special edition to the plain one. In the recordings so far, 1 of 16 hits is
  this word.
- **Cost:** recorded special editions are judged and priced as plain ones, so evaluation is wrong.
- **Smallest fix:** exclude 仕 before 様, as is already done for お客.
- **Owner:** source_mercari.

## Minor

7. **The mask misses common forms** (`record.py:52`). Tested and left visible: "NAMEさん専用",
   "NAMEちゃん専用", numbers with the "−" sign (U+2212), "03(1234)5678", "+81 90 ...", street addresses,
   LINE ids. A full-width phone number is hidden only in part. It also hides JAN codes and 10-digit
   serial numbers. The docstring admits names are missed, so the reviewers must read text as well as
   photos; today `review` asks them only about photos. Owner: source_mercari.
8. **The recorder's salt lies beside its hashes** (`record.py:270`, `data/recording/salt`). Whoever has the
   folder can try all IDs: one Python core did 1.1 million a second, so a billion IDs take 15 minutes.
   Delete the salt when recording is finished; nothing needs it afterwards. Owner: source_mercari.
9. **The hash is a pseudonym, not anonymity.** The app's salt is 32 random bytes, mode 0600, in
   `~/.dealfinder`, away from the database. Without it the IDs cannot be tried. But the listing id is
   stored in the same row, and the public listing page leads to the seller while it exists. The comment
   "nothing here identifies a seller" in `schema.sql` says too much. Owner: contracts.
10. **Titles recorded before the mask was added are unmasked on disk:** 16 hits in the current
    recording. `release` masks its output, but the raw files keep them. Fix 1 can cover this.
11. **`reviews/` and `contracts/requests/` are public,** and `tests/contracts/test_public_repo.py` looks for
    keys and the owner's values, not for listing data. A check for listing ids outside the invented ones
    (`m9000000...`, `m12345678901`) would catch a pasted listing. Owner: integrator.
12. **One local commit holds the private plan.** 6fb3220 was amended before the first push; GitHub answers
    "no commit found" for it. A normal push does not send it, but a copy of `.git` would. To remove:
    `git reflog expire --expire=now --all && git gc --prune=now`, which also drops all undo history.

## Checked and sound

- **Public repo:** every commit and file reachable from any branch, and all unignored working files, were
  searched for the owner's private values from the plan, 34 recorded listing ids and 319 real titles.
  No hits. Fixtures use invented ids and an `.invalid` host. `data/`, `labels/`, `fixtures/real/`, the plan
  and the local config are ignored. The commit e-mail is GitHub's no-reply address.
- **Database purge:** descriptions, verdicts, photo links and risks go. `secure_delete`, VACUUM and a
  truncated WAL clear the files too; the store's test greps the raw bytes, and its code matches. It runs
  daily, also when paused or blocked.
- **Logs:** Japanese text and most exception messages are masked, six files of 5 MB at most. Recorder
  messages go to the terminal and hold ids and errors, no listing text.
- **Photo metadata:** 196 recorded photos, none with EXIF, GPS or XMP. `release` and the Claude path redraw
  photos anyway. The Telegram path sends the original bytes, so it relies on Mercari stripping them.
- **Browser:** a fresh, non-persistent context without login. The temporary profile of the running recorder
  held 27 files and none mentioned Mercari; 21 older profile folders, from any program, were empty.
- **Backups:** the app makes none. Time Machine has no destination, but neither the project's `data/` nor
  `~/.dealfinder` is excluded, so a later backup would keep purged data.

## Not checked

- Google Drive is running on this Mac. I did not open its settings, so I do not know whether it copies
  `Documents`, where the recordings are. The owner should look. Company backup or monitoring tools are
  likewise unknown.
- How long Anthropic and Telegram keep what they receive.
- What the photos show. No photo was opened to look at; hiding names in them depends on the reviewers.
- `fixtures/real/`, `labels/` and `data/eval/` do not hold anything yet, so those findings come from code.
