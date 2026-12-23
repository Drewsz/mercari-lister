# pack-gba-sp: drop accessory titles that never mention a console

**Need.** Many accessory listings name the console and carry no word like のみ or 用:

| Title (invented) | Wanted | Today |
|---|---|---|
| `GBA SP 充電器 純正` | skip_word | passes as `ags-001` |
| `アドバンスSP ケース 任天堂` | skip_word | passes as `ags-001` |
| `GBA SP 本体 充電器` | passes | passes |
| `GBA SP シルバー 充電器付き` | passes | passes |

A plain skip word 充電器 would also drop the last two, so word lists alone cannot express this.

**Smallest change.** An optional list `skip_without_console: [充電器, ACアダプタ, ケース, ...]` in
`Words`: drop when the title has one of them, not cancelled by an exception, and has none of 本体,
動作品, 付き, 付, セット, なし, 欠品. The other handheld packs probably have the same problem.

**Why.** Each such listing costs an item page, a photo and a first AI read. It should not alert
wrongly: the judge can answer `accessory`.

**Meanwhile.** The pack skips only sure phrases (SP用, 充電器のみ, SP 充電器 AGS-002...) and leaves the
rest to the judge. The first two titles are not in the cases file, because they would fail there.
