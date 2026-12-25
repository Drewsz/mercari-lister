# Running the app on a Mac

It runs only while you are logged in and the Mac is awake. After sleep it catches up.
`REPLACE_ME` stands for your own values: keep them out of tracked files.

## Set up once

1. **Make a clone to run from, outside Documents, Desktop and Downloads.** macOS does not let a
   login job read those folders.

   ```sh
   git clone <repo> ~/dealfinder && cd ~/dealfinder
   uv sync --frozen --no-dev
   .venv/bin/playwright install chromium
   ```

2. **Config.** It is gitignored. Fill in every `REPLACE_ME` and the chat ID.

   ```sh
   cp contracts/config.example.toml config.local.toml
   chmod 600 config.local.toml
   ```

3. **Telegram token.** Skip this if it is already in the Keychain. The command asks for the token,
   so it stays out of the shell history. Use the two names from `[telegram]` in the config.

   ```sh
   security add-generic-password -a REPLACE_ME -s REPLACE_ME -T /usr/bin/security -w
   ```

4. **Claude key.** It is read from AWS Secrets Manager with your default AWS profile:

   ```sh
   aws login
   aws sts get-caller-identity
   ```

5. **Try it by hand.** Stop with Ctrl-C. If macOS asks about the Keychain, choose Always Allow.

   ```sh
   scripts/start.sh
   ```

6. **Start at login, and now:**

   ```sh
   scripts/install-launchd.sh
   ```

## Managing watches from Telegram

A watch is one thing you are looking for. On the first start the app makes one watch for each file
in `packs/` and begins to look for all of them: pause or delete those you do not want. Changes
count from the next check, without a restart. With no active watch the app sends Mercari nothing.

| To | Send to the bot |
|---|---|
| add a watch | a sentence saying what you want, or `/add <words>`; then press Confirm |
| see all watches | `/list`; press one for its card |
| change one | `/watch <id>` and its buttons, or `/set <id> <field> <value>` |
| set the highest total price | `/max <id> <yen>`, or `off` instead of the yen |
| pause, resume or delete one | `/pause <id>`, `/resume <id>`, `/delete <id>` |
| pause or resume the whole app | `/pause`, `/resume` |
| set quiet hours (alerts still come, without a sound) and a slower pace | `/settings` |
| see the state | `/status`; all commands: `/help` |

- "Under 15,000" in a sentence means: ignore anything dearer, and alert on anything cheaper that
  fits, whatever its usual price is.
- Mute under an alert mutes that model in the watch. A watch without a pack is paused instead.
- Sentences need Claude. Without it `/add` takes your words as the search words.
- The more watches, the slower each is checked. The bot shows this before you confirm.
- After "Mercari blocked us" everything stops. Only `/resume` starts it again: look at Mercari
  in your browser first.
- One removed listing is no such block: the app leaves it alone, waits 15 minutes, tries one search
  and goes on. Only a second one within an hour stops everything.
- If its pages cannot be read, without any refusal, the app makes one test search every 15 minutes
  and goes on by itself when it works. After about an hour without success it stops as above.
- The AI spending caps, the Mercari limits and the chat ID can be changed only in the config,
  followed by a restart.

## Every day

| To | Run |
|---|---|
| see the log | `tail -f ~/dealfinder/logs/dealfinder.log` |
| see start-up errors | `cat ~/.dealfinder/launchd.log` |
| see why a listing did not alert | `.venv/bin/python -m dealfinder.ops.why <listing id>` (the `m...` at the end of its link) |
| see what a watch left unopened, the cheapest first | `.venv/bin/python -m dealfinder.ops.why w2`; add a reason (`filter`, `too_dear`, `queue_full`, `gave_up`, `refused`, `no_page`, `gone`) or a number of lines |
| see the job's state | `launchctl print gui/$(id -u)/local.dealfinder` |
| restart | `launchctl kickstart -k gui/$(id -u)/local.dealfinder` |
| stop until the next login | `launchctl bootout gui/$(id -u)/local.dealfinder` |
| start again after that | `scripts/install-launchd.sh` |
| remove for good | see [Remove for good](#remove-for-good) |
| update | `git pull && uv sync --frozen --no-dev && .venv/bin/playwright install chromium`, check the config (see below), then restart |
| see what a usual price is made of | `.venv/bin/python -m dealfinder.pricing.audit data/dealfinder.sqlite3 [model]` |

The last one only reads. For each model it prints the usual price and every sold listing behind it,
with its price and title, so that a wrong one (an accessory, a lot) can be seen. `x` marks samples
that do not count. Titles are seller text: do not paste the output anywhere public.

How alerts are priced, in short:

- The usual price is the middle one (median) of the sold listings of a model whose title offers
  the unit itself. A title that names a cable, a game or a spare part without 本体, and any lot,
  is left out.
- A lot ("3台") is compared per unit, and as junk unless every unit is said to work. The alert
  says "lot of 3" and the price of one.
- An add-on that a pack lists as worth money, and that is included and complete, adds half of its
  own usual price. Sold alone it never alerts.
- "ジャンク", "現状品" or "現状渡し" in a description often only mean "no returns". If the title
  does not say junk, nothing else in the text names a fault, and the second, careful read finds a working unit without major damage or a
  missing part, it is priced as working and the alert says "seller sells it as junk". This costs
  one of the 40 second reads of a day, and is tried only when the price would make it a deal.

## What the app does with spare requests

Searches and new listings come first, as before. What they leave is used for a more thorough
look, by day only and with a quarter of the day's requests at most:

- Pages 2 to 5 of each search, every 3 hours. They show listings that left the first page days
  ago. If one has become cheap enough to alert, it is opened.
- Near misses within 15% of their line are read again every 2 hours instead of every 6.

When a usual price rises, everything stored from the last two weeks that did not alert is decided
again at once, and what would alert now is opened and sent. `why` reads the database only; it
works while the app runs and prints sellers' titles, so keep its output out of shared files.

Each search of a pack is polled every 15 minutes, so every added search costs about 90 requests
a day, plus what it finds. If the day's requests run short, searches still come first: remove a
search from the pack that brings nothing (see what it left unopened with `why`).

## What "requests" means

The app counts one request for each page or photo it opens: at most one per 5 seconds and 7,000 a
day. The real load on Mercari is much higher. Behind each page the browser also fetches scripts,
styles and data, and Mercari's page itself calls Mercari's internal API; the app makes no such calls
of its own. With images blocked that is about 100 files for a fresh page, and 30 to 40 when the
scripts are already cached. So 1,000 pages a day are 30,000 to 100,000 files. Fewer watches and a
slower pace (`/settings`) lower it.

## Run the evaluation

Use `scripts/eval.sh` wherever the help says `python -m eval`:

```sh
scripts/eval.sh judge                     # what it would cost; loads no key
scripts/eval.sh judge --spend-up-to 3     # buys
```

It loads the Claude key as the start script does. Never paste the key into a shell. The caps and the
limit of two Claude calls at once are shared through `ledger_path`, so it must be the same in this
clone's config and the app's. The script refuses if it differs from the installed app's.

## When something is wrong

| What you see | What happens | What to do |
|---|---|---|
| Telegram: "Claude is off: the AWS login has expired" | Text filters only, until a restart | `aws login`, then restart |
| Mac notification: "Deal finder did not start" | It stays stopped, no retries | Fix what it names (token, config, Python environment), then restart |
| Telegram: "The app crashed" | It starts again after about a minute. You are told once an hour at most | Look at the log |
| "another copy of the app is already running" | It tries again every minute | Stop the copy you started by hand |
| "The Keychain cannot be read" | It tries again every minute | Unlock the login Keychain |

An update may convert the database at the first start (version 2 to 3 added the titles of sold
listings); nothing is lost, and an older copy of the app can then no longer open the file. Sold
listings stored before that have no title and cannot be checked: they are dropped when the daily
sold page shows them again and the rules of today leave them out, and stop counting once 8 that
can be checked are there.

After an update the config may need new or fewer keys: unknown ones are refused, and the error
names them. If you made your config before watches existed, delete `late_after_minutes` and
`no_poll_warning_minutes` from `[pace]`, and copy that section's values from the example: polls are
now every 15 minutes by day and 30 at night.

An AWS login does not last, so expect the first message after some restarts. A running app keeps
the key it has. If AWS cannot be reached at start, the script retries for 5 to 10 minutes first.

## Where things are

- `~/.dealfinder/` (only you can open it): AI spending, the Mercari request count, the seller salt,
  the lock and `launchd.log`. All clones share it. Do not delete the salt: relisted items would no
  longer be recognised, and would alert again.
- `data/` and `logs/` in the clone: the database and the logs (6 files of 5 MB at most).
- Keys are in no file, log, command line or environment: the start script hands them over through a
  pipe. An administrator, or a debugger running as you, could still read the app's memory.
- `~/.dealfinder/mercari-rate.json.blocked` exists while a Mercari block stands. It stops every
  program here that opens Mercari, whichever met the block. Clear it with `/resume` in Telegram.
- The titles of sold listings are in the database for 30 days, like other seller text.
- Logs hold no listing text: Japanese text and the messages of most errors are masked.

## Your data

- **Telegram** keeps every alert's title, photo and link until you delete them. Set the chat's
  auto-delete timer to one month: open the chat with the bot, then its menu, Auto-Delete.
- **Recordings for the evaluation** hold listing texts and photos (`data/`, `fixtures/real/` and
  `labels/` in the clone used for recording). If that clone is in a synced folder, such as Documents
  with iCloud Drive on, they are copied to the cloud and to your other devices. Keep it elsewhere.
- The 30-day clean-up of the database runs only while the app runs. For recordings, run
  `.venv/bin/python -m dealfinder.source_mercari.review expire` in the recording clone.

## Remove for good

```sh
launchctl bootout gui/$(id -u)/local.dealfinder
rm ~/Library/LaunchAgents/local.dealfinder.plist
rm -rf ~/dealfinder/data ~/dealfinder/logs     # database and logs; the paths in your config
rm -rf ~/.dealfinder                           # salt, limiter and block files, AI spending
security delete-generic-password -a REPLACE_ME -s REPLACE_ME
```

- `~/.dealfinder` is shared. Deleting it also resets the AI spending count, today's Mercari count and
  a standing block, so do it only when no clone is used any more.
- In a clone used for recording, first run
  `.venv/bin/python -m dealfinder.source_mercari.review delete-all --yes`.
- Then delete the clones and the Telegram chat, and remove the bot with BotFather.

## Later: a server

The Dockerfile has not been built or tried. There is no Keychain or start script there: put both
keys in the shell's environment by a safe route and pass them by name only. Whoever controls Docker
on that machine can read them with `docker inspect`.

```sh
docker build -t dealfinder .
docker run -d --init --restart on-failure:5 -v dealfinder-state:/state \
  -e TELEGRAM_BOT_TOKEN -e ANTHROPIC_API_KEY dealfinder
```

Put `config.local.toml` in that volume, readable by the user `app`, with `packs_dir = "/app/packs"`.
Never run the server and the Mac at the same time: they share one bot, and would not share the
Mercari limit.
