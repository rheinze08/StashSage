def build_query_payload(base_type, currency, min_price, max_price=None, rarity_option="any", identified="true"):
    price_filter = {"option": currency, "min": min_price}
    if max_price is not None:
        price_filter["max"] = max_price

    return {
        "query": {
            "status": {"option": "securable"},
            "type": base_type,
            "stats": [{"type": "and", "filters": []}],
            "filters": {
                "misc_filters": {"filters": {"identified": {"option": identified}}},
                "type_filters": {"filters": {"rarity": {"option": rarity_option}}},
                "trade_filters": {
                    "filters": {
                        "price": price_filter,
                        "indexed": {"option": "2weeks"}
                    }
                }
            }
        },
        "sort": {"price": "asc"}
    }
