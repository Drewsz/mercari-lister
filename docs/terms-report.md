# Gate report: do Mercari Japan's terms ban automated reading?

**NO CLEAR BAN, but there is a rule that may well cover this app, and the plan missed it. Ask the owner again before any Mercari access.**

- **What the text says:** no page read names bots, scraping, crawling or automated reading, and robots.txt does not block `/search` or `/item`. But Art. 8 of the terms makes the guide's prohibited acts binding, and that guide bans 「弊社が提供するインターフェイスとは別の手法を用いてサービスにアクセスすること」 ("accessing the service by a method other than the interface we provide").
- **My interpretation:** calling Mercari's internal API falls under that rule on its ordinary meaning. Loading the public web pages in a real browser is arguable either way, because the website is an interface Mercari provides, but a program is not using it as a visitor would. Mercari decides, on "reasonable grounds". That doubt is why this is not marked CLEAR BAN.
- **Why ask again:** the owner's yes rested on the statement that the guide "has no item on automated access". That is not a safe summary of the guide.

This is a reading of the text, not legal advice. All pages were accessed on 2026-12-23 as raw HTML or text. English translations are mine; Art. 25.6 says only the Japanese terms are binding.

## 1. The clauses that decide it

### Terms of use: https://static.jp.mercari.com/tos (last revised 2025-10-22)

**Art. 8, prohibited acts**
> 弊社は、本サービスに接したユーザー及び第三者の、ガイドの禁止されている行為に該当すると弊社が合理的な理由に基づき判断する行為（以下「禁止事項」といいます。）を禁止します。

"We prohibit acts, by users and third parties who come into contact with the Service, that we judge on reasonable grounds to fall under the prohibited acts in the Guide." It names third parties, so not logging in does not clearly avoid it.

**Art. 2.1, definition of the Guide**
> 「ガイド」とは、ガイドラインその他の本サービスに関して弊社が定めるルールをいいます。

"'Guide' means the guidelines and other rules we set for the Service." The Guide is part of the binding terms (「本規約」, same article).

### Guide, "Other acts judged inappropriate": https://help.jp.mercari.com/guide/articles/900/ (no revision date shown)

The main prohibited-conduct page links here from its last item, 「その他、不適切と判断される行為」. The page says the acts it lists 「は禁止します」 ("are prohibited"). Relevant items:

| Japanese | Translation | Bearing on this app (interpretation) |
|---|---|---|
| 弊社が提供するインターフェイスとは別の手法を用いてサービスにアクセスすること | Accessing the service by a method other than the interface we provide | The main risk; see the verdict |
| 弊社のサービス運営を妨げること | Hindering our operation of the service | Unlikely at this volume, but Mercari judges |
| 弊社が提供するサービスに繋がっているサーバーやネットワークに対して悪影響を及ぼすこと | Adversely affecting servers or networks connected to our services | Same |
| 弊社の事前の書面による許可なく、弊社のサービス外のところで、商業目的で、弊社が提供するあらゆるサービス、コンテンツ、情報…を利用すること | Using our services, content, information… outside our service for commercial purposes without prior written permission | Limited to commercial purposes; does not reach personal use as written |
| 弊社のウェブサイトに関連するシステムやソフトウェア、プロトコルなどをリバースエンジニアリング…などの手法により解読する行為 | Deciphering systems, software or protocols related to our website by reverse engineering or similar | A risk if the page's private API or request signing is worked out |

### Help page on restricted accounts: https://help.jp.mercari.com/guide/articles/1331/ (no revision date shown)

> メルカリをご利用いただく際は、外部アプリ等を経由せずにアクセスいただきますようお願いいたします。

"When using Mercari, please access it without going through external apps or the like." This is a request in a section on login and restriction warnings, not a listed prohibition. It still points the same way as the rule above.

> 外部環境を経由したアクセスや国外からのアクセスを制限しており

"We restrict access via external environments and access from outside Japan." The page names rental-server services, non-Japanese connections and VPNs as causes. Running from a cloud server or from abroad may therefore be blocked.

## 2. Checking the plan's claims

| Claim | Result |
|---|---|
| Terms revised 2025-10-22 | **Holds.** 「2025 年 10 月 22 日改定」 is the latest entry. |
| No clause in the terms names bots or scraping | **Holds.** The full text was read and searched. |
| Art. 8 bans what the guide lists | **Holds, but incomplete.** It also covers third parties, and Mercari judges on reasonable grounds. |
| The guide has no item on automated access | **Misleading.** True of the wording on the main page. Its linked sub-page (article 900) bans access other than through the provided interface. |
| Art. 4.4 lets Mercari act on anything that hinders its service, "or may" | **Partly.** Art. 4.4 is about refusing a *registration*. It reaches existing users through Art. 5.1, and needs Mercari's judgment on reasonable grounds. |
| Art. 5 lets it refuse access | **Holds.** It applies to a "user" in a listed case, including breach of the terms, without notice or explanation. |
| Art. 4.3 bars businesses, so the app must stay personal | **Holds**, except for companies Mercari has designated. |
| "Not forbidden in words, not permitted either" | **Needs correcting.** Automation is not named, but a prohibition that may cover it exists. |
| robots.txt blocks /mypage/, /purchase/, /sell/, /transaction/, /v1/, /v2/ | **Holds, but incomplete.** See section 3. |
| robots.txt does not block /search or /item | **Holds**, including with query strings. |
| Saved-search alerts: push is real time and lasts 30 days; e-mail at most twice a day | **Holds.** LINE alerts also exist (at most once a day, 30 days). Alerts cover new listings only, not price changes. |
| Mercari has an official ChatGPT app and "Mercari MCP" (2026) | **Holds.** See section 4. |

**Quotes behind the table** (all from the terms)

- Art. 4.3: 「弊社が指定した法人以外の事業者はユーザー登録及び本サービスの利用はできないものとします。」 "Businesses other than corporations we designate may not register or use the Service."
- Art. 4.4, fourth item: 「弊社の運営、サービス提供若しくは他のユーザーの利用を妨害する又はそれらに支障をきたす行為を行った場合やそのおそれがあると弊社が合理的な理由に基づき判断した場合」 "Where we judge on reasonable grounds that the person has hindered or disrupted our operation, our provision of the service or other users' use, or may do so."
- Art. 5.1: 「事前の通知なしに、ユーザー登録の取消、本サービスの全部若しくは一部へのアクセスの拒否、利用停止等…の措置をとることができる」 "We may, without prior notice, cancel registration, refuse access to all or part of the Service, suspend use…" Listed cases include 「法令又は本規約に違反した場合」 (breach of law or these terms) and 「第 4 条第 4 項各号のいずれかに該当する場合」 (any case in Art. 4.4).

**Other clauses the plan does not mention**

- Art. 3.1: 「本サービスを利用することにより本規約に同意をしたものとみなされます」 "By using the Service, the user is deemed to have agreed to these terms." Whether reading public pages without an account counts as "use" is not stated.
- Art. 2.1 defines a user as 「日本国内において本サービスを利用する日本在住の個人」 (an individual living in Japan and using the Service in Japan) or a designated company.
- Art. 7.3 limits personal information obtained through the Service to use within the Service.
- Art. 21.1 forbids infringing rights in the Service's materials, which matters for stored photos and text.

## 3. robots.txt: https://jp.mercari.com/robots.txt (Last-Modified 2026-12-23)

- `User-agent: *` disallows `/mypage/`, `/point_mission/`, `/purchase/`, `/sell/`, `/transaction/`, `/language?*`, `/v1/`, `/v2/`, and the `/en/` versions of all but the last two.
- `Twitterbot`, `facebookexternalhit` and `facebookcatalog` have `Allow: /`. No other user agent has its own group.
- The only query-string rule is `/language?*`. Nothing matches `/search`, `/search?...` or `/item/...`. There is no `Crawl-delay`.
- This covers the `jp.mercari.com` host only. If the pages load their data from another host, that host's rules are unchecked.
- robots.txt is a crawler instruction. Not being blocked there does not override the terms.

## 4. Is "Mercari MCP" open to private developers?

**Not confirmed. No official sign-up, documentation, endpoint or developer terms were found.**

Confirmed by Mercari:
- It was released in January 2026 as 「AIから「メルカリ」の各種機能を呼び出すための接続基盤」 ("a connection layer for calling Mercari functions from AI"). [ChatGPT app release, 2026-06-23](https://about.mercari.com/press/news/articles/20260623chatgpt/)
- ChatGPT users can install the Mercari app and search listings through it (same release).
- Meta's Muse can search and view listings, and does so 「ログインなしでも」 ("even without logging in"). [Muse release, 2026-12-22](https://about.mercari.com/press/news/articles/20261222_muse/)
- A report on Mercari's November 2025 conference describes it as letting outside agents 「ChatGPTやClaude Codeのような」 ("such as ChatGPT or Claude Code") operate Mercari functions, and mentions a QR code to try it. [Mercan, 2025-11-28](https://careers.mercari.com/mercan/articles/56948/)

Not confirmed:
- That a private developer may connect their own program, or poll on a schedule.
- That the QR-code trial is still open, or what it led to.

Servers called "mercari-mcp" on GitHub and MCP directories are third-party projects, not this one.

## 5. What remains unverified

- **How Mercari applies the interface rule.** No official explanation or example was found. A [2017 notice](https://about.mercari.com/press/news/articles/20170616_anti-fraud/) bans automatic *listing* tools (出品ツール); it says nothing about reading.
- **The rest of the help centre.** Its sitemap lists 858 articles. Read or keyword-searched here: the main prohibited-conduct page, the sub-pages it links to, the guidelines category and a few others, under 50 in all. Another article could add a rule.
- **Other terms.** The Shops, Merpay, My Collection, Ambassador, car-trade and m department terms, the privacy policy and the external-transmission policy were keyword-searched, not read in full. No automated-access clause turned up. Mobile, credit, card, bitcoin and merchant terms were not opened.
- **How the pages deliver their data.** No search page, item page or API was requested, so whether a browser alone is enough is unknown.
- **Japanese law** was not examined.

No page in this review refused access.

## 6. Options for the owner

1. **Ask Mercari** through its contact form whether low-volume personal reading is allowed, and whether Mercari MCP is open to individuals. This is the only route that settles the question. The form needs a login, so the owner would send it.
2. **Accept the risk**, limited to public pages in a normal browser, with no internal API calls and no working out of request signing. Possible results include blocked access and, if Mercari links it to the owner, limits on their account.
3. **Use the fallback:** Mercari's own saved-search push alerts, shared to the bot by hand.
