import json
import os
import re
from datetime import datetime, timezone

import requests

from .file_io import replace_with_retry

try:
    from ..config import BACKOFF_FACTOR, MAX_RETRIES
    from .fetcher import RequestCancelled, limited_post, record_critical_error, record_error, stop_event
    from .progress import display
    from .query_builder import build_query_payload
except ImportError:
    from config import BACKOFF_FACTOR, MAX_RETRIES
    from core.fetcher import RequestCancelled, limited_post, record_critical_error, record_error, stop_event
    from core.progress import display
    from core.query_builder import build_query_payload


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _log_api_error(stage, error, context=None, response=None, payload=None):
    details = {
        "time": _now_iso(),
        "stage": stage,
        "error": str(error),
        "context": context or {},
    }
    if response is not None:
        details["status_code"] = response.status_code
        details["url"] = response.url
        details["response_body"] = response.text[:2000]
    if payload is not None:
        details["payload"] = payload
    display.log("[API ERROR] " + json.dumps(details, ensure_ascii=False))


def _safe_path_part(value, fallback="Misc"):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value or "")
    value = value.strip(" ._")
    return value or fallback


def search_item_type(base_type, search_url, headers, currency, min_price, max_price, rarity_option="rare", detail=None):
    """POST one trade search. Returns the search result dict, or None after
    exhausting retries (429 waits are handled inside limited_post and do not
    consume retries)."""
    if detail is None:
        detail = f"{rarity_option} {currency} {min_price}-{max_price if max_price is not None else '+'}"
    display.set_current(base_type.get("slot", ""), base_type["type"], detail)
    payload = build_query_payload(
        base_type=base_type["type"],
        currency=currency,
        min_price=min_price,
        max_price=max_price,
        rarity_option=rarity_option,
        identified="true",
    )
    context = {
        "base_type": base_type["type"],
        "currency": currency,
        "min_price": min_price,
        "max_price": max_price,
    }

    wait_time = 5
    for attempt in range(MAX_RETRIES):
        try:
            return limited_post(search_url, payload, headers)
        except RequestCancelled:
            raise
        except requests.HTTPError as e:
            record_error()
            _log_api_error("search", e, context, response=e.response, payload=payload)
            status = getattr(e.response, "status_code", None)
            # A 4xx (other than 429, which the limiter absorbs) means the query
            # itself is rejected; retrying just stalls the whole pipeline.
            if status is not None and 400 <= status < 500 and status != 429:
                display.log(f"Search rejected ({status}) for {base_type['type']}; not retrying.")
                record_critical_error()
                return None
        except Exception as e:
            record_error()
            _log_api_error("search", e, context, payload=payload)
        if attempt < MAX_RETRIES - 1:
            display.log(f"Search error. Retrying in {wait_time}s...")
            if stop_event.wait(wait_time):
                raise RequestCancelled("stop requested during search retry wait")
            wait_time = min(wait_time * BACKOFF_FACTOR, 60)

    display.log("Search failed after retries.")
    record_critical_error()
    return None


def _extend_deduped(existing_items, new_items):
    """Append new items, skipping listings already present (by item id).

    Makes re-scrapes after an interrupt idempotent: a task that was saved but
    not yet recorded as completed can be scraped again without duplicating
    training data.
    """
    seen = {item["item"].get("id") for item in existing_items if isinstance(item, dict) and "item" in item}
    seen.discard(None)
    for item in new_items:
        item_id = item["item"].get("id")
        if item_id is None or item_id not in seen:
            existing_items.append(item)
            if item_id is not None:
                seen.add(item_id)


def group_fetch_results(results):
    """Group raw fetch responses by baseType, keeping listing price + item."""
    save_data = {}
    for result in results:
        for r in result.get("result", []):
            base_type = r["item"].get("baseType", "Unknown")
            save_data.setdefault(base_type, []).append(
                {"listing": {"price": r["listing"]["price"]}, "item": r["item"],
                 "collection": {"observed_at": _now_iso(), "indexed_at": r["listing"].get("indexed")}}
            )
    return save_data


class OutputSaver:
    """Persists grouped items under <output_root>/<Slot>/<BaseType>.

    "json" keeps the legacy array-per-file format (read-modify-write on each
    save). "jsonl" appends one item per line, which is O(1) per task; use
    consolidate_jsonl_outputs() to fold the .jsonl files back into .json.
    """

    def __init__(self, output_root="output", fmt="json"):
        self.output_root = output_root
        self.fmt = fmt if fmt in ("json", "jsonl") else "json"

    def save(self, save_data, slot=None):
        if not save_data:
            return

        if slot:
            # Keep the raw planner slot: db/categories.py owns the downstream
            # folder-to-model translation. Waystones and tablets predate that
            # convention and retain their established singular folder names.
            folder_names = {"waystones": "Waystone", "tablets": "Tablet"}
            raw_slot = str(slot)
            sub_dir = _safe_path_part(
                folder_names.get(raw_slot.lower(), raw_slot.replace(" ", "_"))
            )
        else:
            first_key = next(iter(save_data))
            first_item = save_data[first_key][0]
            properties = first_item["item"]["properties"]
            sub_dir = _safe_path_part(
                properties[0]["name"].replace(" ", "_").replace("[", "").replace("]", "")
                if properties else "Misc"
            )
        dir_path = os.path.join(self.output_root, sub_dir)
        os.makedirs(dir_path, exist_ok=True)

        for base_type, items in save_data.items():
            stem = _safe_path_part(base_type.replace(" ", "_"), fallback="Unknown")
            if self.fmt == "jsonl":
                with open(os.path.join(dir_path, stem + ".jsonl"), "a", encoding="utf-8") as f:
                    for item in items:
                        f.write(json.dumps(item, ensure_ascii=False) + "\n")
                continue

            file_path = os.path.join(dir_path, stem + ".json")
            existing_items = []
            if os.path.exists(file_path):
                with open(file_path, "r", encoding="utf-8") as f:
                    try:
                        existing_items = json.load(f)
                        if not isinstance(existing_items, list):
                            existing_items = []
                    except json.JSONDecodeError:
                        existing_items = []
            _extend_deduped(existing_items, items)
            # Atomic replace: an interrupt mid-write can never corrupt the file.
            tmp_path = file_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(existing_items, f, ensure_ascii=False, indent=2)
            replace_with_retry(tmp_path, file_path)


def consolidate_jsonl_outputs(output_root):
    """Fold *.jsonl files into the legacy *.json array files (merging with any
    existing arrays), then remove the .jsonl files. Returns files converted."""
    converted = 0
    for dirpath, _dirs, files in os.walk(output_root):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            jsonl_path = os.path.join(dirpath, name)
            json_path = os.path.join(dirpath, os.path.splitext(name)[0] + ".json")

            items = []
            if os.path.exists(json_path):
                with open(json_path, "r", encoding="utf-8") as f:
                    try:
                        existing = json.load(f)
                        if isinstance(existing, list):
                            items = existing
                    except json.JSONDecodeError:
                        pass
            new_items = []
            with open(jsonl_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        new_items.append(json.loads(line))
                    except json.JSONDecodeError:
                        # A partial trailing line from an interrupted append;
                        # the band is re-scraped on resume, so nothing is lost.
                        continue
            _extend_deduped(items, new_items)

            tmp_path = json_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2)
            replace_with_retry(tmp_path, json_path)
            os.remove(jsonl_path)
            converted += 1
    return converted
