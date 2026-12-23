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

## Every day

| To | Run |
|---|---|
| see the log | `tail -f ~/dealfinder/logs/dealfinder.log` |
| see start-up errors | `cat ~/.dealfinder/launchd.log` |
| see the job's state | `launchctl print gui/$(id -u)/local.dealfinder` |
| restart | `launchctl kickstart -k gui/$(id -u)/local.dealfinder` |
| stop until the next login | `launchctl bootout gui/$(id -u)/local.dealfinder` |
| start again after that | `scripts/install-launchd.sh` |
| remove for good | stop it, then `rm ~/Library/LaunchAgents/local.dealfinder.plist` |
| update | `git pull && uv sync --frozen --no-dev && .venv/bin/playwright install chromium`, then restart |

## When something is wrong

| What you see | What happens | What to do |
|---|---|---|
| Telegram: "Claude is off: the AWS login has expired" | Text filters only, until a restart | `aws login`, then restart |
| Mac notification: "Deal finder did not start" | It stays stopped, no retries | Fix what it names (token, config, Python environment), then restart |
| Telegram: "The app crashed" | It starts again after about a minute. You are told once an hour at most | Look at the log |
| "another copy of the app is already running" | It tries again every minute | Stop the copy you started by hand |
| "The Keychain cannot be read" | It tries again every minute | Unlock the login Keychain |

An AWS login does not last, so expect the first message after some restarts. A running app keeps
the key it has. If AWS cannot be reached at start, the script retries for 5 to 10 minutes first.

## Where things are

- `~/.dealfinder/` (only you can open it): AI spending, the Mercari request count, the seller salt,
  the lock and `launchd.log`. All clones share it. Do not delete the salt: relisted items would no
  longer be recognised, and would alert again.
- `data/` and `logs/` in the clone: the database and the logs (6 files of 5 MB at most).
- Keys are in no file, log or command line. They are in the environment of the running app, so
  programs running as you, or as an administrator, could read them from its memory.
- Logs hold no listing text: Japanese text and the messages of most errors are masked.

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
