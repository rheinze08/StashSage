# POE2Scout API guide

This file captures the poe2scout endpoints the scraper/tooling uses for live
exchange rates and currency prices. Keep this small and practical: endpoint
shape, useful params, and the currency ids we actually consume.

## Base URLs

- Current public API base: `https://api.poe2scout.com`
- Legacy compatibility base: `https://poe2scout.com/api`

Prefer the current public API for new calls. The legacy `Leagues` route still
works today, but newer economy endpoints are served from `api.poe2scout.com`.

Include a useful `User-Agent` with contact info for sustained usage.

## League conversion summary

Endpoint:

```text
GET https://poe2scout.com/api/poe2/Leagues
```

Important fields:

- `Value`: league name, for example `Runes of Aldur`
- `IsCurrent`: whether the league is current
- `DivinePrice`: price of one divine in the league base currency
- `ChaosDivinePrice`: price of one divine in chaos
- `BaseCurrencyApiId`: usually `exalted` for POE2

The scraper currently derives exalted-equivalent rates in
`core/rates.py`:

```text
1 exalted = 1
1 divine  = DivinePrice
1 chaos   = DivinePrice / ChaosDivinePrice
```

This endpoint is enough for the economy-band planner when we only need
`exalted`, `chaos`, and `divine`.

## Economy categories

Endpoint:

```text
GET https://api.poe2scout.com/{realm}/Leagues/{league}/Items/Categories
```

Example:

```text
GET https://api.poe2scout.com/poe2/Leagues/Runes%20of%20Aldur/Items/Categories
```

Returns:

- `CurrencyCategories`: category list for currency tables
- `UniqueCategories`: category list for unique item tables

Known category ids used for currency lookup:

<!-- Retired currency reference: - `currency`: core currency such as exalted, chaos, divine, annul -->
- `fragments`
- `runes`
- `essences`
- `ultimatum`
- `expedition`
- `ritual`
- `vaultkeys`
- `breach`
- `abyss`
- `uncutgems`
- `lineagesupportgems`
- `delirium`
- `incursion`
- `idol`
- `verisium`
- `vaal`

## Currency prices by category

Endpoint:

```text
GET https://api.poe2scout.com/{realm}/Leagues/{league}/Currencies/ByCategory
```

Useful query params:

- `Category`: category api id, for example `currency`
- `ReferenceCurrency`: target price currency, for example `exalted`
- `Search`: optional item filter
- `Page`: page number
- `PerPage`: rows per page
- `DataPoints`: optional history points
- `FrequencyHours`: optional history interval

Example, all core currencies priced in exalted:

```text
GET https://api.poe2scout.com/poe2/Leagues/Runes%20of%20Aldur/Currencies/ByCategory?Category=currency&ReferenceCurrency=exalted&Page=1&PerPage=100
```

Response shape:

```json
{
  "currentPage": 1,
  "pages": 1,
  "total": 38,
  "items": [
    {
      "currencyItemId": 15,
      "itemId": 292,
<!-- Retired currency reference:       "apiId": "annul", -->
<!-- Retired currency reference:       "text": "Orb of Annulment", -->
      "categoryApiId": "currency",
      "currentPrice": 360.83188,
      "currentQuantity": 47199,
      "priceLogs": [
        {
          "price": 341.22678,
          "time": "2026-07-16T00:00:00.0000000Z",
          "quantity": 648129
        }
      ]
    }
  ]
}
```

Note: JSON field casing may arrive as PascalCase from raw API calls
(`CurrentPrice`) and camelCase in frontend-normalized code (`currentPrice`).
Handle both if writing a small utility.

## Currency ids we care about

Core ids:

- `exalted`: Exalted Orb
- `chaos`: Chaos Orb
- `divine`: Divine Orb
<!-- Retired currency reference: - `annul`: Orb of Annulment -->
- `mirror`: Mirror of Kalandra

Related useful ids:

- `alch`: Orb of Alchemy
- `regal`: Regal Orb
- `transmute`: Orb of Transmutation
- `aug`: Orb of Augmentation
- `chance-shard`: Chance Shard
- `artificers-orb`: Artificer's Orb
- `greater-chaos-orb`: Greater Chaos Orb
- `perfect-chaos-orb`: Perfect Chaos Orb
- `perfect-exalted-orb`: Perfect Exalted Orb

## Snapshot exchange pairs

Endpoint:

```text
GET https://api.poe2scout.com/{realm}/Leagues/{league}/SnapshotPairs
```

Example:

```text
GET https://api.poe2scout.com/poe2/Leagues/Runes%20of%20Aldur/SnapshotPairs
```

The frontend uses this for the exchange page. Each pair includes two currency
records and data blocks with relative prices, traded volume, stock, and value.
Use this when pair-level exchange data matters; use `Currencies/ByCategory`
when we only need the current price of specific currencies in a reference unit.

## Practical retrieval pattern

1. Load `Items/Categories` once per league if category ids may have changed.
2. For normal conversion factors, use `Leagues` and derive `chaos`/`divine`.
<!-- Retired currency reference: 3. For extra currencies like annul, call `Currencies/ByCategory` with -->
   `Category=currency&ReferenceCurrency=exalted&PerPage=100`.
4. Filter `items` by `apiId` and persist only the ids needed by the model or
   planner.

Minimal target map for the scraper today:

```json
{
  "exalted": "exalted",
  "chaos": "chaos",
  "divine": "divine",
<!-- Retired currency reference:   "annul": "annul" -->
}
```
