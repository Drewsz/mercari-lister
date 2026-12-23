"""The only way a seller ID may leave source_mercari."""

import hashlib
import hmac


def hash_seller_id(seller_id: str, salt: bytes) -> str:
    """32 hex characters. Same seller and salt give the same hash; a new salt breaks relist
    matching, so ops makes the salt once and keeps it (see Secrets.seller_salt)."""
    if len(salt) < 16:
        raise ValueError("salt must be at least 16 bytes")
    return hmac.new(salt, seller_id.encode(), hashlib.sha256).hexdigest()[:32]
