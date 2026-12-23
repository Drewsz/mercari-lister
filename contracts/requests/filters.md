# Contract requests from filters

All are in `matching.py` or `COMMON_WORDS`. Examples were run with `reference_result` on the fake
packs, price 8000, empty description. Meanwhile the filter returns what `matching.py` says.

## 1. Consoles dropped for good: 本体と箱のみ ("console and box only")

| Pack, title | Now | Should be |
|---|---|---|
| gba-sp, `GBA SP 本体と箱のみ` | `skip_word` | passes |
| gba-sp, `GBA SP 本体、ケースのみ` | `skip_word` | passes |
| gba-sp, `GBA SP 本体・説明書のみ` | `skip_word` | passes |
| gba-sp, `GBA SP 箱と説明書のみ` | `skip_word` | `skip_word` |

The listing is dropped from the title, so it is never opened. Smallest change: in `_skips_in`, also
cancel a word ending in のみ when `本体` plus one of `と 、 , ・ & + /` stands directly before it.

## 2. Model names missed: other dashes and circled numbers

| Pack, title | Now | Should be |
|---|---|---|
| psp, `PSP−3000 本体` (U+2212, a minus sign) | model null | `psp-3000` |
| psp, `PSPー3000 本体` (ー typed as a hyphen) | model null | `psp-3000` |
| psp, `PSP―3000 本体` (U+2015) | model null | `psp-3000` |
| psp, `PSP-3000① 本体` (① becomes 1, so "30001") | model null | `psp-3000` |

It can also affect prices: in a title that names both the plain unit and a variant, a missed variant
number leaves the plain unit, whose median then includes it. Smallest change: in `normalise`, turn
U+2212 and U+2015 into `-`, turn ー into `-` between a Latin letter and a digit, and put a space
before circled numbers ahead of NFKC.

## 3. Zero-width characters hide words

`GBA SP ジャン<U+200B>ク` is not marked junk. Smallest change: remove U+200B to U+200D, U+2060 and
U+FEFF in `normalise`.

## 4. Common words to consider

- Exceptions `ジャンクではございません`, `ジャンク品ではございません`, `ジャンクじゃない`: marked junk
  today, and the judge cannot clear the mark.
- Bundle `2台セット`: `GBA SP 2台セット` counts as one plain unit in the median today.
- `GBA SP 本体 互換品バッテリー付き` is dropped by the common 互換品. Exceptions such as
  `互換品バッテリー` would keep it.

## 5. Prices read as model numbers (low priority)

psp, `PSP 3000円` gives `psp-3000`. Smallest change: a name ending in a digit does not match when
円 follows directly.
