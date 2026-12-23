# pack-gb-classic: a bare family name should save a listing from `wrong_model`

**Problem.** Many original Game Boys are titled just `ゲームボーイ 本体`. That word cannot be an alias:
it does not say which of our three models it is. So when another console is named beside it, the
title "names only other_names" and is dropped, although one of our consoles is in the lot.

**Cases that come out wrong today** (kept out of the cases file, since they would fail):

| Title | Now | Wanted |
|---|---|---|
| `ゲームボーイ 本体 ゲームボーイカラー 本体 2台セット` | wrong_model | pass, model null, bundle |
| `ゲームボーイ 本体 GBA SP セット` | wrong_model | pass, model null |
| `ゲームボーイ カラー：グレー 本体` (カラー = colour) | wrong_model | pass, model null |

**Smallest change.** A pack field `family_names: [ゲームボーイ]`, matched like names, longest wins.
If one is left in the title, the listing is not `wrong_model`; it never sets `model_id`.
`ゲームボーイカラー 本体` alone still drops, because the longer name wins. This settles rows 1 and 2.
Row 3 also needs names in `other_names` that must match without a space, or an exception that may
cancel an `other_names` match (`check_names` refuses one today; the matcher would honour it).

**Cost.** Color and Advance listings that add ゲームボーイ as a keyword would reach the judge.

**Meanwhile.** The pack works without it and loses these lots. No action needed to merge it.
