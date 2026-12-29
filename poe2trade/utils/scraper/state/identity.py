import re
from urllib.parse import quote, unquote


def slug(value):
    return re.sub(r"[^a-z0-9]+", "-", str(value).strip().lower()).strip("-")


def canonical_category(value, known):
    token = str(value).strip().lower().replace(" ", "_")
    lookup = {str(item).lower().replace(" ", "_"): str(item) for item in known}
    if token not in lookup:
        raise ValueError(f"Unknown scraper category: {value!r}")
    return lookup[token]


def _escape(value):
    return quote(str(value), safe=" -._~")


def band_key(league, category, rarity, base_type, currency, min_price, max_price):
    parts = (
        "v2",
        slug(league),
        canonical_category(category, [category]),
        rarity,
        base_type,
        currency,
        min_price,
        "open" if max_price is None else max_price,
    )
    return "|".join(_escape(part) for part in parts)


def parse_band_key(key):
    parts = [unquote(part) for part in str(key).split("|")]
    if len(parts) != 8 or parts[0] != "v2":
        raise ValueError(f"Invalid v2 band key: {key!r}")
    return {
        "league_slug": parts[1],
        "category": parts[2],
        "rarity": parts[3],
        "base_type": parts[4],
        "currency": parts[5],
        "min_price": _number(parts[6]),
        "max_price": None if parts[7] == "open" else _number(parts[7]),
    }


def _number(value):
    number = float(value)
    return int(number) if number.is_integer() else number


def legacy_key(record):
    parts = [
        record["base_type"],
        record["currency"],
        str(record["min_price"]),
        "" if record.get("max_price") is None else str(record["max_price"]),
    ]
    if record.get("rarity", "rare") != "rare":
        parts.append(record["rarity"])
    return "|".join(parts)


def output_folder(category):
    token = str(category).strip().lower().replace(" ", "_")
    return {"waystones": "Waystone", "tablets": "Tablet"}.get(token, token)
