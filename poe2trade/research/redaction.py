"""Strip seller-identifying fields from scraped listings before anything leaves this machine.

The scraper already keeps only ``listing.price`` and the ``item`` object, but a
trade item identifier can be looked up on the trade site to find the seller,
and listing notes are free text written by the seller. Research exports keep
item attributes, modifiers and asking prices only. Raise ``POLICY_VERSION``
whenever the removed set changes so that bundle identities change with it.
"""
from __future__ import annotations

from collections import Counter

from .common import digest

POLICY_VERSION = 1

# Top-level keys a research record may carry.
RECORD_KEYS = ("item", "listing", "collection")
# Listing keys kept; account, whisper, stash and anything added later are dropped.
LISTING_KEYS = frozenset({"price"})
# Item keys removed: trade identifiers, seller-written text and stash placement.
ITEM_REMOVED = frozenset({"id", "note", "forum_note", "inventoryId", "x", "y", "lockedToCharacter",
                          "lockedToAccount", "abyssJewel", "socketedItems"})
# Fields documented on the website and the sample page.
REMOVED_FIELDS = ("seller account names and character names", "whisper text", "stash tab names and positions",
                  "trade item identifiers", "listing notes")


def pseudonymous_item_id(item_id):
    """One-way key for the same listing seen in several sweeps; not reversible to the trade identifier."""
    return digest(["research-item", str(item_id)]) if item_id not in (None, "") else None


def redact_record(record, removed=None):
    """Return a copy of one scraped listing with seller-identifying fields removed."""
    removed = removed if removed is not None else Counter()
    item = record.get("item") if isinstance(record.get("item"), dict) else {}
    listing = record.get("listing") if isinstance(record.get("listing"), dict) else {}
    clean_item = {}
    for key, value in item.items():
        if key in ITEM_REMOVED:
            removed["item." + key] += 1
        else:
            clean_item[key] = value
    clean_listing = {}
    for key, value in listing.items():
        if key in LISTING_KEYS:
            clean_listing[key] = value
        else:
            removed["listing." + key] += 1
    result = {"item": clean_item, "listing": clean_listing}
    if isinstance(record.get("collection"), dict):
        result["collection"] = record["collection"]
    for key in record:
        if key not in RECORD_KEYS:
            removed["record." + key] += 1
    return result


def redact_records(records):
    removed = Counter()
    return [redact_record(r, removed) for r in records], removed


def report(removed, records):
    return {"policy_version": POLICY_VERSION, "records": records,
            "removed_fields": list(REMOVED_FIELDS), "removed": dict(sorted(removed.items())),
            "item_id": "pseudonymous SHA-256 of the trade item identifier; the identifier itself is not stored"}
