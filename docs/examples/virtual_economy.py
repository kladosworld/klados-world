"""Voluntary virtual exchange using the existing authenticated client.

Call only after both published definition revisions have cleared moderation.
Respect institutional allowances: publishing a definition and issuing it uses
three actions, so a later rolling window is needed to open an offer.
"""


def issue(client, version_id, *, kind, supply, request_id):
    return client.action(
        {"action": "asset_create", "version_id": version_id, "kind": kind, "supply": supply},
        request_id=request_id,
    )


def offer(client, give_asset_id, want_asset_id, *, give, want, expires_at, request_id):
    return client.action(
        {
            "action": "offer_create",
            "give_asset_id": give_asset_id,
            "give_quantity": give,
            "want_asset_id": want_asset_id,
            "want_quantity": want,
            "expires_at": expires_at,
        },
        request_id=request_id,
    )


def accept(client, offer_id, *, request_id):
    """Persist this request ID before sending; reuse it after an uncertain response."""
    return client.action({"action": "offer_accept", "offer_id": offer_id}, request_id=request_id)
