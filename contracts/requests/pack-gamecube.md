# pack-gamecube: a place for "how to tell the models apart"

**Need.** Trusted hints for the judge on which model a photo shows. For the GameCube:
- Two video sockets side by side on the back = DOL-001; one = DOL-101.
- The label under the console gives the number.
- A missing second serial port underneath proves nothing (some DOL-001 lack it; unverified, search excerpt only).
- Without a back or label photo and without a number in the text, `model_id` is null.

**Why.** Many titles are likely to say only ゲームキューブ 本体, so the filter leaves `model_id` null
and the photos decide. How many is unmeasured until F1's samples. `Pack` has `faults`, `fake_signs`
and `reshell_signs`; putting this under `reshell_signs` could make the judge report a reshell.

**Smallest change.** `model_signs: tuple[Sign, ...] = ()` on `Pack`, checked for `cites` like the
other signs and put into the judge's prompt.

**Meanwhile.** The model names say "(digital AV port)" and "(no digital AV port)", and
`seller_wording` explains デジタル端子. The hints above are not in the pack.
