"""Live currency exchange rates from poe2scout, for economy-aware band planning.

Each currency's price bands only add unique coverage up to the point where the
next-denomination-up takes over; above that they duplicate value already covered
by a denser currency. The crossover moves as the league economy shifts, so we
read it live instead of hardcoding ceilings.

Source: GET https://api.poe2scout.com/poe2/Leagues returns, per league:
    DivinePrice       -> 1 divine in the base currency (exalted, for poe2)
    ChaosDivinePrice  -> 1 divine in chaos
from which: 1 chaos = DivinePrice / ChaosDivinePrice exalted.

The result is cached to the output dir; if the API is unreachable the cache (then
a hardcoded fallback) is used, so a scrape never blocks on poe2scout being up.
"""

import json
import math
import os
import time

import requests

RATES_URL = os.getenv("SCRAPER_RATES_URL", "https://api.poe2scout.com/poe2/Leagues")
# Secondary source. poe2scout's Leagues endpoint went fully unreachable for
# hours during a league switch (site up, API timing out), which left get_rates
# with nothing but a stale cache and then the hardcoded FALLBACK -- 5x wrong for
# a fresh league, and those factors convert every scraped price for training.
# A second independent provider is cheaper than that failure mode.
NINJA_URL = os.getenv(
    "SCRAPER_NINJA_RATES_URL",
    "https://poe.ninja/poe2/api/economy/exchange/current/overview",
)
RATES_TTL = float(os.getenv("SCRAPER_RATES_TTL_HOURS", "6")) * 3600
# Last-resort exalted-equivalents if the API and cache both fail (Runes of Aldur
# snapshot, 2026-07-13). exalted is the base unit so it is always 1.0.
FALLBACK = {"exalted": 1.0, "chaos": 62.9, "divine": 499.55}


def _derive(league):
    """exalted-equivalent value of one unit of each currency, from a league record."""
    divine_ex = float(league["DivinePrice"])            # 1 divine in exalted
    divine_chaos = float(league["ChaosDivinePrice"])    # 1 divine in chaos
    if not all(math.isfinite(value) and value > 0 for value in (divine_ex, divine_chaos)):
        raise ValueError("poe2scout has no positive exchange rates for this league")
    chaos_ex = divine_ex / divine_chaos
    return {"exalted": 1.0, "chaos": chaos_ex, "divine": divine_ex}


def _from_ninja(league_name, timeout):
    """exalted-equivalents from poe.ninja's poe2 exchange overview.

    Its `core.rates` maps a unit to how many of it one `primary` buys, so with
    primary=divine, rates == {"exalted": <ex per divine>, "chaos": <chaos per
    divine>}. Chaos in exalted is therefore divine_ex / chaos_per_divine rather
    than a direct lookup. `primary` is asserted rather than assumed: if poe.ninja
    ever re-bases to exalted the arithmetic silently inverts.
    """
    response = requests.get(
        NINJA_URL,
        params={"league": league_name, "type": "Currency"},
        timeout=timeout,
    )
    response.raise_for_status()
    core = response.json()["core"]
    primary = core.get("primary")
    if primary != "divine":
        raise ValueError(f"poe.ninja primary is {primary!r}, expected 'divine'")
    rates = core["rates"]
    divine_ex = float(rates["exalted"])
    chaos_per_divine = float(rates["chaos"])
    if not all(math.isfinite(value) and value > 0 for value in (divine_ex, chaos_per_divine)):
        raise ValueError(f"poe.ninja returned non-positive rates: {rates}")
    return {"exalted": 1.0, "chaos": divine_ex / chaos_per_divine, "divine": divine_ex}


def get_rates(league_name, cache_path=None, timeout=10, log=print):
    """Return {'exalted','chaos','divine'} exalted-equivalents for `league_name`.

    Tries the live API, falls back to a fresh-enough cache, then to FALLBACK.
    Adds 'league' and 'source' keys for observability.
    """
    # 1) live
    try:
        resp = requests.get(RATES_URL, timeout=timeout)
        resp.raise_for_status()
        leagues = resp.json()
        match = next(
            (l for l in leagues if l.get("Value") == league_name and l.get("IsCurrent")),
            None,
        ) or next((l for l in leagues if l.get("Value") == league_name), None)
        if match is None:
            raise ValueError(f"league {league_name!r} not found in poe2scout response")
        rates = _derive(match)
        rates.update(league=league_name, source="poe2scout", fetched_at=time.time())
        if cache_path:
            _write_cache(cache_path, rates)
        return rates
    except (requests.RequestException, ValueError, KeyError, TypeError) as e:
        log(f"[Rates] live fetch failed ({e}); trying cache/fallback.")

    # 2) secondary provider. Deliberately ahead of the cache: a live reading from
    # another source beats a stale one from the preferred source.
    try:
        rates = _from_ninja(league_name, timeout)
        rates.update(league=league_name, source="poe.ninja", fetched_at=time.time())
        log(f"[Rates] using poe.ninja (1c={rates['chaos']:.2f}e 1d={rates['divine']:.2f}e).")
        if cache_path:
            _write_cache(cache_path, rates)
        return rates
    except (requests.RequestException, ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
        log(f"[Rates] poe.ninja fallback failed ({e}); trying cache/fallback.")

    # 3) cache (if fresh enough)
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if (cached.get("league") == league_name
                    and time.time() - cached.get("fetched_at", 0) < RATES_TTL
                    and all(math.isfinite(cached[cur]) and cached[cur] > 0
                            for cur in ("exalted", "chaos", "divine"))):
                cached["source"] = "cache"
                return cached
        except (OSError, ValueError, KeyError, TypeError):
            pass

    # 4) hardcoded last resort. Wrong by design once the economy moves; refresh.py
    # warns loudly rather than writing these into rates.json unnoticed.
    out = dict(FALLBACK)
    out.update(league=league_name, source="fallback")
    return out


def _write_cache(path, rates):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rates, f)
    os.replace(tmp, path)


# Currency-neutral coverage plan, expressed in DIVINE-equivalents so it stays
# valid across economies (season start, 0.5 refresh, mid-league drift). Each
# currency "owns" a value window; the live rate renders that window into integer
# band numbers. exalt owns the dense low range, chaos supplements it as a
# second differently-grained pass, divine owns the high end. annul/mirror are
# ignored (annul minor; mirror far above any band range).
#
# The exalt ceiling is 5 divine, not 1, because handing off to divine at 1
# divine hands off at the densest point in the market. A divine-tail audit of
# Forbidden Rites (275 probes over 25 bases, 55,621 listings) found:
#
#     1 divine      42.9% of listings   median 270/base, max 6078
#     1-6 divine    83.3%
#     1-10 divine   90.3%
#     >50 divine     1.3%
#     >500 divine    0.0%  (zero across all 25 bases)
#
# At 1 divine the first divine band is [1,2] -- one bucket spanning the single
# densest region, which caps at the 100-result limit on nearly every base and
# can never resolve finer than a whole divine. Extending exalt to 5 divine puts
# fine-grained bands across ~83% of the market for 4 extra bands per base.
#
# The divine ceiling stays 500 despite the audit finding nothing above it: the
# window slides with the rate, so the headroom costs only bands that generate
# no searches once history marks them empty, and a league that inflates 6x
# (Runes of Aldur went 97 -> 597 exalted/divine) would otherwise outgrow it.
DEFAULT_PLAN = {
    "exalted": (1.0 / 500, 5.0),   # ~1 ex .. ~5 divine (the dense range)
    "chaos":   (0.7, 4.0),          # ~0.7 .. 4 divine (supplementary mid range only)
    "divine":  (1.0, 500.0),        # 1 .. 500 divine
}


# Fixed native-unit grid ceilings per currency. The grid spans 1..ceiling with
# deterministic edges; the live rate never changes these edges, it only selects
# which bands are active (see generate_bands). Ceilings are generous so the
# active window can slide upward as the economy inflates without ever needing a
# new edge (which would break history keys).
GRID_MAX = {"exalted": 3000, "chaos": 400, "divine": 500}


def _grid(max_unit):
    """The fixed, rate-independent band grid in native currency units, 1..max_unit.

    Edges are deterministic (width grows by magnitude: fine for cheap prices,
    coarse for expensive), so a band's (min,max) key is identical on every run
    regardless of exchange rates. This is what keeps .scrape_history.json valid
    when the economy moves — the rate only picks the active window over this grid.
    """
    bands = []
    p = 1
    max_unit = int(max_unit)
    while p <= max_unit:
        if p < 10:
            w = 2
        elif p < 20:
            w = 5
        elif p < 50:
            w = 10
        elif p < 100:
            w = 25
        elif p < 500:
            w = 100
        else:
            w = 250
        bands.append([p, min(max_unit, p + w - 1)])
        p += w
    return bands


def band_window(rates, currency, plan=DEFAULT_PLAN):
    """The active [min_unit, max_unit] window for a currency this run, in its own
    units, derived from the currency-neutral plan (divine-equiv) and live rates."""
    lo_div, hi_div = plan[currency]
    e_div = rates["divine"]
    unit = rates[currency]
    lo = max(1, round(lo_div * e_div / unit))
    hi = round(hi_div * e_div / unit)
    return lo, hi


def generate_bands(rates, plan=DEFAULT_PLAN):
    """Build the active per-currency band set from live rates, no history needed.

    Bands come from a FIXED grid (`_grid`); the rate only selects which of those
    fixed-edge bands fall in this run's active window (a band is active when its
    lower edge lies in the window). So band keys stay stable across economy
    shifts — the window slides, edges don't move — and the adaptive planner's
    history/merging keeps working. Returns {currency: [[min,max], ...]} ready to
    drop into a types-file price_list.
    """
    out = {}
    for currency in plan:
        lo, hi = band_window(rates, currency, plan)
        grid = _grid(GRID_MAX.get(currency, hi))
        active = [b for b in grid if lo <= b[0] <= hi]
        if active:
            out[currency] = active
    return out


def redundant_bands(bands, rate_currency, cover_ceiling_ex, margin=1.5):
    """Given `bands` (list of [min,max]) priced in `rate_currency`, return the
    indices whose entire value range sits at or below `cover_ceiling_ex` exalted
    (times `margin`), i.e. already covered by a denser lower currency and safe
    to drop. `rate_currency` is the exalted-equivalent of one unit.
    """
    limit = cover_ceiling_ex * margin
    out = []
    for i, (lo, hi) in enumerate(bands):
        top = (hi if hi is not None else lo) * rate_currency
        if top <= limit:
            out.append(i)
    return out
