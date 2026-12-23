# Review: injection and secrets

Read 2026-12-23 from the working tree. Everything was run offline with the fakes and invented keys. No real
key, Keychain, AWS, Telegram, Claude or Mercari was touched. How well Claude itself resists an
injected text was not measured: the findings are about what the code does with its answers.

**No must-fix finding.** Two findings can produce a false GOOD; fix these first.

## Should fix

### 1. A price drop is judged by a verdict on the old listing
`src/dealfinder/pipeline/listings.py:404` (`_read_again`), `src/dealfinder/pipeline/reading.py:88`. Owner: pipeline.

- **Scenario:** the second read is stored, but the listing was too expensive, for example because the
  second read named a cheaper model than the first. It goes on the re-read list. The seller then
  changes description and photos and lowers the price. Stored verdicts are reused whatever has
  changed, and with a second read stored nothing is read again.
- **Evidence:** run through the real pipeline and pricing. First read said xm5, second xm4, no alert.
  Then the price went to ¥9,000, the description became "no sound from the right side" and the photo
  was replaced. Judge calls after the edit: none. Alert: `GOOD`, "55% below usual", no risks.
- **Cost:** a unit whose newly admitted fault is the reason for the low price is shown to the owner as
  good. The text filter still runs, but only knows its fixed words. If only the first read was stored,
  a second read of the new page does happen; if that is over the cap, the alert says CHECK YOURSELF.
- **Smallest fix:** in `_read_again`, pass no stored results when title, description, condition or
  `photo_urls` differ from `stored.detail`.

### 2. An injection seen by the first read is forgotten if the second read misses it
`src/dealfinder/pipeline/reading.py:102` (`second or verdict`). Owner: pipeline; the contract
says the second verdict replaces the first, so the integrator must agree.

- **Scenario:** the first read returns `instructions_in_listing: true`, suspect, one fake sign. The
  second read, given the same text, is taken in and returns a clean verdict.
- **Evidence:** run through the real pipeline and pricing: the alert is `GOOD` with no risk line.
- **Cost:** the one warning that the seller tries to steer the check is lost, in just the case where
  the steering worked.
- **Smallest fix:** carry `instructions_in_listing` over from the first verdict to the second. The
  other fields may be replaced as now.

### 3. Verdicts that contradict themselves go out as GOOD
`src/dealfinder/pricing/engine.py:131` (`_classify`), `src/dealfinder/pricing/reading.py:34` (`doubts`). Owner:
pricing, with a line in `PricingEngine.classify` (integrator).

- **Scenario and evidence:** each of these classified as `GOOD`: authenticity genuine with
  `fake_signs` ("logo misspelt", "serial missing"); `missing_parts` naming the product itself;
  `damage_level` none with damage "snapped hinge". The phrases do appear under Risks.
- Also `GOOD`: the title names one model and the verdict another. The verdict's model sets the usual
  price, so a listing that passes for a dearer model shows a false "% below" with no remark.
- **Smallest fix:** `unclear` when `fake_signs` is not empty, when damage is listed under level none,
  or when both filter and verdict name a model and they differ (with a risk line saying so).

### 4. Confirm can hide what it is about to save
`src/dealfinder/telegram/cards.py:58`, `:75`, `:79`, `:100` (`facts`, `differences`). Owner: telegram.

- **Scenario:** differences are taken from the shortened display texts. Excluded words are cut at 600
  characters, models and muted models at 8 names, max prices by model at 8 without a remark.
- **Evidence:** a watch with 15 long excluded words; the proposal adds 本体. The message says
  "I understood:" followed by nothing, with a Confirm button.
- **Cost:** Confirm is the only guard between the parser and a watch. A wrong or injected exclude word
  silently removes listings. It needs a long list, so it is unlikely.
- **Smallest fix:** compare the spec's fields, and for lists show the added and removed items.

### 5. Both keys can be read with `ps` while the app runs
`scripts/start.sh:120-123`, `src/dealfinder/ops/cli.py:51-52`. Owner: ops, with
`contracts/config.py`.

- **Scenario:** removing a variable from `os.environ` does not clear the copy macOS shows. Any
  program of this user, or an administrator, can read it with `ps eww`; on a managed Mac this may
  include monitoring software (not checked).
- **Evidence:** the project's Python started with two dummy keys, both popped from `os.environ`;
  `ps eww` two seconds later still printed both.
- `docs/running.md` admits that such programs "could read them from its memory", but this is much
  easier than that sounds. The browser and other children do not inherit the keys.
- **Smallest fix:** hand both over through a pipe on a file descriptor that `main` reads and closes.
  Otherwise correct the sentence in `docs/running.md` and let the owner accept it.

## Minor

### 6. Pasted listing text reaches the parser as trusted text
`src/dealfinder/judge/watch_parser.py:72`, `:97`; `src/dealfinder/judge/prompt.py:127`. Owner: judge.
"Like this one: 「...」" puts the seller's words, unmarked, under "The owner's sentence", and
`untrusted_text` is empty (seen in the captured request). A must-have made from them would then stand
in the judge's trusted notes as `- check this: ...`. Confirm shows must-haves in full, so the owner can
stop it. Fix: tell the parser that quoted or pasted listing text only describes the product, and tell
the judge that a must-have can add a check but never settle another field.

### 7. A forwarded message is obeyed as a command
`src/dealfinder/telegram/bot.py:224`. Owner: telegram.
Telegram gives the owner as sender of what he forwards. A forwarded `/max w10 9999999` was applied at
once, without Confirm. He would have to forward such a text himself. Fix: read `forward_origin` and
refuse commands and typed answers in forwarded messages.

### 8. A link from pasted text can be tapped in a card
`src/dealfinder/telegram/cards.py:21` (`own`). Owner: telegram.
Watch names and must-haves are escaped but, unlike alert text, not made unlinkable: a must-have with
`https://evil.example/login` comes out unchanged. Fix: use the same treatment as `untrusted`.

### 9. The log can hold part of a token
`src/dealfinder/ops/logs.py:51-54`. Owner: ops.
The message is cut at 1,000 characters before keys are masked. A token across the cut left its first
30 characters in the output. No current message is known to contain a token. Fix: mask, then cut.

### 10. An exported variable named `token` or `key` passes the secret to child processes
`scripts/start.sh:10`. Owner: ops.
If the caller's environment has an exported `token`, bash keeps it exported when the script assigns to
it. With stand-in tools, the `aws` child then saw the dummy token; with a clean environment it did not.
launchd starts are not affected. Fix: add `token key problem` to the first `unset`.

### 11. No safe route is described for the key in the evaluation run
`eval/__main__.py:215` reads `ANTHROPIC_API_KEY` from the shell, and `docs/running.md` does not say how to
put it there. The likely ways are pasting it (shell history) or exporting it to every child. Owner:
ops. Fix: a start script like the app's.

## Checked and found sound

- **Listing text to Claude:** title and description go as JSON inside a tag that is random for each
  call, with invisible and control characters removed; none of it is in the system prompt or the notes.
  Only enum values and ids of our own go into the notes.
- **What a verdict can do:** it cannot lift a filter mark, a drop, a watch's rules or a cap. Fake never
  alerts. An unknown model id is dropped. Phrases are cut in number and length.
- **What an alert shows:** seller text and Claude's phrases are escaped; HTML, URLs, @names, commands,
  phone numbers and direction marks came out dead in a test. The listing link is built from the checked
  id, not from page content.
- **Replying to an alert:** only the owner's own words and the watch go to the parser; neither the
  alert's text nor a Telegram quote does.
- **Who controls the bot:** messages and button presses need both sender and chat to be the owner.
  A stranger, a stranger in the owner's chat id, the owner in a group and a stranger's button press were
  all ignored without an answer.
- **Secrets:** nothing in process arguments, the launchd file, the Docker image, error texts or
  tracebacks. The token is added below httpx, so its URLs and errors lack it. A changed
  `ANTHROPIC_BASE_URL` is refused. The salt is made once with mode 0600 and is never logged. Core dumps
  are off.
- **Public repo:** no chat ID, user name, secret name, key or token in the tracked files or in any
  commit of any branch, by pattern search. `docs/plan.md` and `config.local.toml` are ignored.
- **Spending:** the only client reserves the worst case on disk before each attempt; the caps cannot be
  configured above $2 a day and $20. Timeouts, crashes and cancelled calls stay counted. Sentences sent
  to the bot use the same cap. The build cap is separate and also hard. I found no way past either
  through the app.
- The existing tests for judge, ops, telegram, pricing and contracts pass.

## Not checked

- Whether real models follow injected text, in words or in photos. Worth a few hostile listings in the
  evaluation set.
- Which odd characters Telegram's apps turn into links (`evil。example` is passed on as it is).
- The Docker image was not built, and launchd was not run.
- The caps rely on the prices in the config, on the ledger file not being deleted, and on one machine
  being used. The photo token formula was not checked against Anthropic's documents.
- The AWS command line tool can keep a history of answers if its owner turned that on (from memory).
  I did not look at this Mac's AWS settings.
