"""Invented pages with the structure of the real ones."""

import json

SELLER_ID = "987654321"
SELLER_NAME = "invented-seller-name"
PHOTOS = [f"https://static.mercdn.net/item/detail/orig/photos/m900_{n}.jpg?1" for n in (1, 2)]


def tile(listing_id: str, price: str = "¥1,200", href: str | None = None) -> str:
    return (
        f'<li data-testid="item-cell"><a data-testid="thumbnail-link" '
        f'href="{href or "/item/" + listing_id}"><img src="https://static.mercdn.net/t.jpg">'
        f'<span data-testid="item-tile-price"><span>{price}</span></span>'
        f'<p data-testid="thumbnail-item-name">console {listing_id}</p></a></li>'
    )


EMPTY_TILE = '<li data-testid="item-cell"><div></div></li>'


def search(*tiles: str, status: str = "on_sale", sort: str = "created_time:desc") -> str:
    return (
        f'<main><input name="status" value="{status}" checked>'
        f'<select name="sortOrder"><option value="{sort}" selected></option></select>'
        f"<ul>{''.join(tiles)}</ul>"
        '<a data-testid="pagination-next-button" href="#">next</a></main>'
    )


def item(description: str = "works", price: int = 1200) -> str:
    product = {
        "@type": "Product",
        "productID": "m900",
        "image": PHOTOS,
        "offers": {"availability": "https://schema.org/InStock", "price": price},
    }
    return (
        f'<script type="application/ld+json">{json.dumps({"@graph": [product]})}</script>'
        '<div data-testid="item-detail-container"><h1 data-testid="name">console</h1>'
        f'<div data-testid="price">¥{price:,}</div>'
        '<div data-testid="checkout-button-container">購入手続きへ</div>'
        f'<p data-testid="description">{description}</p>'
        '<p color="secondary"><span>4分前</span></p>'
        '<span data-testid="商品の状態">やや傷や汚れあり<p>explanation</p></span>'
        '<span data-testid="配送料の負担">着払い(購入者負担)</span>'
        f'<a href="/user/profile/{SELLER_ID}" data-location="item_details:seller_info" '
        f'aria-label="{SELLER_NAME}, 1,234件のレビュー, 5段階評価中4.5">'
        f'<div data-testid="seller-link">{SELLER_NAME}</div></a>'
        "</div>"
    )


def comments(*said: tuple[str, str, str], count: int | None = None) -> str:
    """(profile number, name, text), the newest first as on the page."""
    items = "".join(
        f'<div data-testid="ds4-comment"><a href="/user/profile/{who}"><div><p>{name}</p></div></a>'
        f'<p data-testid="message-body">{text}</p></div>'
        for who, name, text in said
    )
    shown = len(said) if count is None else count
    return (
        f'<section><h2 data-testid="comment-section-title">コメント ({shown})</h2>'
        f'<div data-testid="comment-list">{items}</div></section>'
    )
