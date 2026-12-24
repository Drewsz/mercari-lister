"""Reads Mercari's pages into plain records. Knows nothing of the contract models: source.py
translates. Raises SourceChanged whenever the page is not what we know; it never guesses and never
turns an unknown page into an empty result. Messages name fields, never page content.

The seller's ID is hashed here, while reading. Names of people on the page are never passed on.
"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from contracts.errors import SourceChanged

SITE = "https://jp.mercari.com"
ON_SALE = "on_sale"
SOLD = "sold_out|trading"  # the value of the page's own 売り切れ box; it includes trading
NEWEST = "created_time:desc"
NO_RESULTS = "出品された商品がありません"
DELETED = "該当する商品は削除されています"
GONE = (DELETED, "ページが見つかりません")

TILE = '[data-testid="item-cell"]'
TILE_LINK = '[data-testid="thumbnail-link"]'
SEARCH_READY = f'{TILE_LINK}, :text("{NO_RESULTS}")'
COMMENT_TITLE = '[data-testid="comment-section-title"]'
MORE_COMMENTS = f'section:has({COMMENT_TITLE}) button:has-text("コメントをもっと見る")'
ITEM_READY = ", ".join(('[data-testid="seller-link"]', *(f':text("{t}")' for t in GONE)))

_ITEM_PATH = re.compile(r"/item/(m\d+)/?")
_PROFILE_PATH = re.compile(r"/user/profile/(\d+)/?")
_PRICE = re.compile(r"[¥￥]\s*(\d[\d,]*)")
_AGO = re.compile(r"(\d+)\s*(秒|分|時間|日)前")
_AGO_UNITS = {"秒": "seconds", "分": "minutes", "時間": "hours", "日": "days"}
_REVIEWS = re.compile(r"(\d[\d,]*)件のレビュー")
_STARS = re.compile(r"5段階評価中(\d(?:\.\d+)?)")
_AUCTION = ("現在", "入札", "オークション")


@dataclass(frozen=True)
class Tile:
    listing_id: str
    title: str
    price_jpy: int
    thumbnail_url: str | None


@dataclass(frozen=True)
class SearchResult:
    tiles: tuple[Tile, ...]  # fixed-price items only, in page order
    last_tile_id: str | None  # last loaded tile that is a fixed-price item
    unloaded: int  # tiles still empty because the page was not scrolled that far
    has_more: bool


@dataclass(frozen=True)
class Item:
    listing_id: str
    title: str
    price_jpy: int
    sold: bool
    auction: bool  # then the price is only the current bid
    shipping: str  # Mercari's words
    condition: str
    description: str
    photo_urls: tuple[str, ...]
    seller_hash: str
    stars_and_reviews: tuple[float, int] | None
    age: timedelta | None  # "4分前"
    comments: tuple[tuple[bool, str], ...]  # (by the seller, text), the oldest first
    comments_unread: int


def search_url(
    keywords: str, *, status: str, price_min: int | None, price_max: int | None, page: int
) -> str:
    """The address the page itself shows for this search."""
    query: dict[str, str | int] = {"keyword": keywords, "status": status}
    query["sort"], query["order"] = NEWEST.split(":")
    if price_min is not None:
        query["price_min"] = price_min
    if price_max is not None:
        query["price_max"] = price_max
    if page > 1:
        query["page_token"] = f"v1:{page - 1}"
    return f"{SITE}/search?{urlencode(query)}"


def item_url(listing_id: str) -> str:
    return f"{SITE}/item/{listing_id}"


def parse_search(html: str, status: str) -> SearchResult:
    tree = LexborHTMLParser(html)
    cells = tree.css(TILE)
    if not cells:
        if NO_RESULTS in visible_text(tree):
            return SearchResult((), None, 0, False)
        raise SourceChanged("search page: no listings and no 'no results' message")
    if _values(tree.css('select[name="sortOrder"] option[selected]')) != [NEWEST]:
        raise SourceChanged("search page: not sorted by newest")
    if _values(tree.css('input[name="status"][checked]')) != [status]:
        raise SourceChanged("search page: the sale status filter is not active")
    tiles: list[Tile] = []
    unloaded = 0
    for cell in cells:
        link = cell.css_first(TILE_LINK)
        if link is None:
            unloaded += 1
        elif tile := _tile(cell, link):
            tiles.append(tile)
    if unloaded == len(cells):
        raise SourceChanged("search page: no listing was filled in")
    return SearchResult(
        tuple(tiles),
        tiles[-1].listing_id if tiles else None,
        unloaded,
        tree.css_first('[data-testid="pagination-next-button"]') is not None,
    )


def _tile(cell: LexborNode, link: LexborNode) -> Tile | None:
    """None for a Shops product or an auction."""
    path = urlsplit(link.attributes.get("href") or "").path
    if path.startswith("/shops/"):
        return None
    found = _ITEM_PATH.fullmatch(path)
    price_text = _text(cell, "item-tile-price", "search page")
    if found is None:
        raise SourceChanged("search page: unknown kind of listing link")
    if any(word in price_text for word in _AUCTION):
        return None
    image = cell.css_first("img")
    return Tile(
        listing_id=found[1],
        title=_text(cell, "thumbnail-item-name", "search page"),
        price_jpy=_yen(price_text, "search page"),
        thumbnail_url=image.attributes.get("src") if image else None,
    )


def parse_item(html: str, listing_id: str, hash_seller: Callable[[str], str]) -> Item | None:
    """None = Mercari says it is gone."""
    tree = LexborHTMLParser(html)
    info = tree.css_first('[data-testid="item-detail-container"]')
    if info is None:
        if any(text in visible_text(tree) for text in GONE):
            return None
        raise SourceChanged("item page: unknown layout")
    data = product(tree)
    if data.get("productID") != listing_id:
        raise SourceChanged("item page: shows another listing")
    price_text = _text(info, "price", "item page")
    open_auction = info.css_first('[data-testid="bid-button-container"]') is not None
    checkout = info.css_first('[data-testid="checkout-button-container"]')
    # Once it cannot be bid on any more, only the list of bids tells an auction.
    closed = not open_auction and checkout is None
    if closed and info.css_first('[data-testid="bid-history-button"]') is not None:
        button, auction = "", True
    else:
        container = "bid-button-container" if open_auction else "checkout-button-container"
        button = _text(info, container, "item page")
        auction = any(word in price_text or word in button for word in _AUCTION)
    price = _yen(price_text, "item page")
    offer = data.get("offers")
    if not isinstance(offer, dict) or (offer.get("price") != price and not auction):
        raise SourceChanged("item page: the two prices on the page differ")
    seller = info.css_first('a[data-location="item_details:seller_info"]') or tree.css_first(
        'a[data-location="item_details:seller_info"]'
    )
    path = urlsplit((seller.attributes.get("href") or "") if seller else "").path
    profile = _PROFILE_PATH.fullmatch(path)
    if seller is None or profile is None:
        raise SourceChanged("item page: no seller link")
    condition = tree.css_first('[data-testid="商品の状態"]')
    if condition is None:
        raise SourceChanged("item page: no condition")
    label = seller.attributes.get("aria-label") or ""
    comments, unread = _comments(tree, profile[1], label.partition(",")[0])
    return Item(
        listing_id=listing_id,
        title=_text(info, "name", "item page"),
        price_jpy=price,
        sold="売り切れ" in button if auction else _sold(str(offer.get("availability")), button),
        auction=auction,
        shipping=_text(tree, "配送料の負担", "item page", called="shipping"),
        condition=condition.text(deep=False).strip(),
        description=_text(info, "description", "item page", may_be_empty=True),
        photo_urls=_photos(data, listing_id),
        seller_hash=hash_seller(profile[1]),
        stars_and_reviews=_rating(label),
        age=_age(info),
        comments=comments,
        comments_unread=unread,
    )


def _comments(
    tree: LexborHTMLParser, seller_id: str, seller_name: str
) -> tuple[tuple[tuple[bool, str], ...], int]:
    """The page shows the newest first. Missing comments are no reason to give up the listing, so
    this never raises; it says how many the page counts but does not show."""
    found, names = [], {seller_name.strip()}  # the names only to take them out
    for node in tree.css('[data-testid="ds4-comment"]'):
        body, link = node.css_first('[data-testid="message-body"]'), node.css_first("a[href]")
        if body is None:
            continue
        path = _PROFILE_PATH.fullmatch(urlsplit((link and link.attributes.get("href")) or "").path)
        name = link.css_first("p") if link else None
        names.add(name.text(deep=False).strip() if name else "")
        found.append((path is not None and path[1] == seller_id, body.text().strip()))
    # People address each other by name. One letter could be part of any word.
    known = sorted((n for n in names if len(n) > 1), key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, known))) if known else None
    clean = [(by, pattern.sub("[name]", text) if pattern else text) for by, text in found]
    title = tree.css_first(COMMENT_TITLE)
    count = re.search(r"\d+", title.text()) if title else None
    return tuple(reversed(clean)), max(0, int(count[0]) - len(found)) if count else 0


def is_deleted(html: str) -> bool:
    """The page says so itself and shows no listing."""
    tree = LexborHTMLParser(html)
    layout = tree.css_first('[data-testid="item-detail-container"]')
    return layout is None and DELETED in visible_text(tree)


def product(tree: LexborHTMLParser) -> dict[str, object]:
    for script in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.text())
        except json.JSONDecodeError:
            continue
        graph = data.get("@graph", [data]) if isinstance(data, dict) else []
        for entry in graph:
            if isinstance(entry, dict) and entry.get("@type") == "Product":
                return entry
    raise SourceChanged("item page: no product data")


def _photos(product: dict[str, object], listing_id: str) -> tuple[str, ...]:
    images = product.get("image")
    urls = [images] if isinstance(images, str) else images
    if not isinstance(urls, list) or not urls:
        raise SourceChanged("item page: no photos")
    for url in urls:
        if not isinstance(url, str) or f"/{listing_id}_" not in urlsplit(url).path:
            raise SourceChanged("item page: a photo belongs to something else")
    return tuple(dict.fromkeys(urls))


def _sold(availability: str, button: str) -> bool:
    """Both signs must agree. Only the on-sale pair has been seen on a real page."""
    in_stock = availability.endswith("/InStock")
    if in_stock and "購入手続き" in button:
        return False
    if not in_stock and "売り切れ" in button:
        return True
    raise SourceChanged("item page: cannot tell whether it is sold")


def _rating(label: str) -> tuple[float, int] | None:
    """The label is "NAME, 12件のレビュー, 5段階評価中5, ...". Only the numbers are taken. The
    last match counts, because the name could hold anything."""
    stars, reviews = _STARS.findall(label), _REVIEWS.findall(label)
    if not stars or not reviews or float(stars[-1]) > 5:
        return None
    return float(stars[-1]), int(reviews[-1].replace(",", ""))


def _age(info: LexborNode) -> timedelta | None:
    for span in info.css('p[color="secondary"] > span'):
        if found := _AGO.fullmatch(span.text().strip()):
            return timedelta(**{_AGO_UNITS[found[2]]: int(found[1])})
    return None  # months ago: too coarse to use


def _text(
    node: LexborNode | LexborHTMLParser,
    testid: str,
    page: str,
    *,
    may_be_empty: bool = False,
    called: str = "",  # in the error, when the test id is Japanese: the log masks that
) -> str:
    found = node.css_first(f'[data-testid="{testid}"]')
    text = found.text().strip() if found else ""
    if found is None or not (text or may_be_empty):
        raise SourceChanged(f"{page}: no {called or testid}")
    return text


def _yen(text: str, page: str) -> int:
    found = _PRICE.search(text)
    if found is None:
        raise SourceChanged(f"{page}: price not readable")
    return int(found[1].replace(",", ""))


def _values(nodes: Iterable[LexborNode]) -> list[str | None]:
    return [node.attributes.get("value") for node in nodes]


def visible_text(tree: LexborHTMLParser) -> str:
    """The page's scripts hold every message it could show, so leave them out."""
    tree.strip_tags(["script", "style", "noscript", "template"])
    return tree.body.text() if tree.body else ""
