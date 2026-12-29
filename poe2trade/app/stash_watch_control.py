"""Shared desktop control surface for the Sold! remote API and desktop MCP.

Both callers — the phone companion's fixed 2-control HTTP endpoints and the
user's own agent via MCP — invoke the same methods here so validation, locked
desktop parameters, state transitions, and command logging stay identical.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Mapping

from poe2trade.app import config_manager
from poe2trade.app.stash_watch import WatchConflict, WatchSpec
from poe2trade.app.stash_watch_push import SOLD_TITLE
from poe2trade.app.stash_watch_trade import catalog as default_catalog


log = logging.getLogger(__name__)

DEFAULT_SEARCH_WAIT_SECONDS = 120
DEFAULT_WATCH_INTERVAL_MINUTES = 30


def sold_toggle_label(armed: bool) -> str:
    return f"Turn {SOLD_TITLE} off" if armed else f"Turn {SOLD_TITLE} on"


def _default_scrape_runner(
    *,
    username: str,
    save_dir: str,
    categories: list[str],
    search_wait: int,
    listing_type: str,
    stop_event: threading.Event,
    progress_callback: Callable[[str, Mapping[str, Any]], None],
) -> dict:
    # Lazy import so public downstream exports (which strip scraping modules)
    # can still import the control surface cleanly.
    from poe2trade.utils import scrape_stash_utils

    return scrape_stash_utils.run_stash_scrape(
        username,
        save_dir,
        item_categories=categories,
        prompt_before_clear=False,
        progress_callback=progress_callback,
        search_wait=search_wait,
        listing_type=listing_type,
        stop_event=stop_event,
    )


class DesktopControlSurface:
    """Single source of truth for remote Sold! and StashScrape control."""

    def __init__(
        self,
        manager,
        config: dict,
        *,
        catalog=default_catalog,
        scrape_runner=None,
        selected_watch_getter: Callable[[], str | None] | None = None,
        clock=time.time,
    ):
        self.manager = manager
        self.config = config
        self.catalog = catalog
        self._scrape_runner = scrape_runner if scrape_runner is not None else _default_scrape_runner
        self._selected_watch_getter = selected_watch_getter
        self.clock = clock

        self._scrape_lock = threading.RLock()
        self._scrape_thread: threading.Thread | None = None
        self._scrape_stop = threading.Event()
        self._external_scrape_active = False
        self._scrape_state: dict = {
            "status": "idle",
            "running": False,
            "categories": [],
            "completed_categories": 0,
            "total_categories": 0,
            "started_at": None,
            "finished_at": None,
            "items": 0,
            "scored_items": 0,
            "error": None,
        }
        self._command_log: list[dict] = []

    def _record_command(self, command: str, *, source: str, **details) -> None:
        entry = {
            "timestamp": self.clock(),
            "command": command,
            "source": source,
            "details": details,
        }
        with self._scrape_lock:
            self._command_log.append(entry)
            if len(self._command_log) > 500:
                del self._command_log[:-500]
        log.info("StashSage command=%s source=%s details=%s", command, source, details)

    def command_history(self) -> list[dict]:
        with self._scrape_lock:
            return [dict(item, details=dict(item["details"])) for item in self._command_log]

    def available_categories(self) -> list[str]:
        return list(self.catalog().get("categories") or [])

    # ------------------------------------------------------------------
    # Desktop GUI scrape coordination
    # ------------------------------------------------------------------

    def is_scrape_running(self) -> bool:
        with self._scrape_lock:
            return bool(self._scrape_state["running"] or self._external_scrape_active)

    def set_desktop_scrape_running(self, running: bool, *, categories: list[str] | None = None) -> None:
        with self._scrape_lock:
            self._external_scrape_active = bool(running)
            if running and not self._scrape_state["running"]:
                cats = list(categories or [])
                self._scrape_state.update(
                    status="running",
                    running=True,
                    categories=cats,
                    completed_categories=0,
                    total_categories=len(cats),
                    started_at=self.clock(),
                    finished_at=None,
                    items=0,
                    scored_items=0,
                    error=None,
                )
            elif not running and self._scrape_thread is None:
                self._scrape_state.update(
                    status="done" if self._scrape_state["status"] == "running" else self._scrape_state["status"],
                    running=False,
                    finished_at=self.clock(),
                )

    # ------------------------------------------------------------------
    # Remote StashScrape (categories ONLY; all other parameters locked)
    # ------------------------------------------------------------------

    def _locked_scrape_config(self) -> tuple[str, str, int, str]:
        username = str(self.config.get("stash_scrape_username", "") or "").strip()
        if not username:
            raise ValueError("Configure Trade API Username in StashScrape on the desktop first")
        save_dir = str(
            self.config.get("stash_scrape_save_dir", "")
            or config_manager.DEFAULT_CONFIG.get("stash_scrape_save_dir", "")
            or ""
        ).strip()
        if not save_dir:
            raise ValueError("Configure Save Location in StashScrape on the desktop first")
        raw_wait = self.config.get("stash_scrape_search_wait", DEFAULT_SEARCH_WAIT_SECONDS)
        if isinstance(raw_wait, bool):
            raise ValueError("Invalid desktop search wait setting")
        try:
            search_wait = int(raw_wait)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid desktop search wait setting") from exc
        if search_wait < 0:
            search_wait = DEFAULT_SEARCH_WAIT_SECONDS
        listing_type = self._default_listing_type()
        return username, save_dir, search_wait, listing_type

    def _default_listing_type(self) -> str:
        listing_type = str(self.config.get("stash_scrape_listing_type", "merchant") or "merchant").strip().lower()
        return listing_type if listing_type in ("merchant", "all") else "merchant"

    @staticmethod
    def _validate_listing_type(value) -> str:
        if not isinstance(value, str) or value not in ("merchant", "all"):
            raise ValueError("listing_type must be merchant or all")
        return value

    def _validate_scrape_categories(self, payload) -> list[str]:
        if not isinstance(payload, Mapping):
            raise ValueError("Send a JSON object with categories")
        extra = set(payload.keys()) - {"categories"}
        if extra:
            locked = ", ".join(sorted(str(k) for k in extra))
            raise ValueError(f"Desktop scrape parameters are locked; unexpected fields: {locked}")
        if "categories" not in payload:
            raise ValueError("categories is required")
        raw_categories = payload["categories"]
        if not isinstance(raw_categories, (list, tuple)) or not raw_categories:
            raise ValueError("categories must be a non-empty list of category names")
        allowed = self.available_categories()
        allowed_set = set(allowed)
        selected: list[str] = []
        seen: set[str] = set()
        for item in raw_categories:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("categories must contain non-empty category names")
            name = item.strip()
            if name not in allowed_set:
                raise ValueError(f"Unknown category selection: {name}")
            if name not in seen:
                selected.append(name)
                seen.add(name)
        return selected

    def start_scrape(self, payload, *, source: str = "http") -> dict:
        categories = self._validate_scrape_categories(payload)
        username, save_dir, search_wait, listing_type = self._locked_scrape_config()

        with self._scrape_lock:
            if self._scrape_state["running"] or self._external_scrape_active:
                raise WatchConflict("A stash scrape is already running")
            started_at = self.clock()
            stop_event = threading.Event()
            self._scrape_stop = stop_event
            self._scrape_state = {
                "status": "running",
                "running": True,
                "categories": list(categories),
                "completed_categories": 0,
                "total_categories": len(categories),
                "started_at": started_at,
                "finished_at": None,
                "items": 0,
                "scored_items": 0,
                "error": None,
            }
            self._record_command("start_scrape", source=source, categories=list(categories))

            def on_progress(event: str, info: Mapping[str, Any]) -> None:
                with self._scrape_lock:
                    if event == "items_batch":
                        self._scrape_state["items"] += int(info.get("items", 0) or 0)
                    elif event == "selection_result":
                        self._scrape_state["completed_categories"] += 1

            def run() -> None:
                try:
                    summary = self._scrape_runner(
                        username=username,
                        save_dir=save_dir,
                        categories=list(categories),
                        search_wait=search_wait,
                        listing_type=listing_type,
                        stop_event=stop_event,
                        progress_callback=on_progress,
                    )
                    with self._scrape_lock:
                        cancelled = bool(isinstance(summary, Mapping) and summary.get("cancelled"))
                        items = (
                            int(summary.get("items", self._scrape_state["items"]) or 0)
                            if isinstance(summary, Mapping)
                            else self._scrape_state["items"]
                        )
                        scored = (
                            int(summary.get("scored_items", 0) or 0)
                            if isinstance(summary, Mapping)
                            else 0
                        )
                        processed = (
                            int(summary.get("processed_categories", self._scrape_state["completed_categories"]) or 0)
                            if isinstance(summary, Mapping)
                            else self._scrape_state["completed_categories"]
                        )
                        self._scrape_state.update(
                            status="cancelled" if cancelled else "done",
                            running=False,
                            completed_categories=processed if not cancelled else self._scrape_state["completed_categories"],
                            finished_at=self.clock(),
                            items=items,
                            scored_items=scored,
                            error=(str(summary.get("cancel_reason") or "Scrape cancelled") if cancelled else None),
                        )
                except Exception as exc:
                    with self._scrape_lock:
                        self._scrape_state.update(
                            status="failed",
                            running=False,
                            finished_at=self.clock(),
                            error=str(exc),
                        )
                finally:
                    with self._scrape_lock:
                        self._scrape_thread = None

            worker = threading.Thread(target=run, name="StashSage remote scrape", daemon=True)
            self._scrape_thread = worker
            worker.start()
            return self.scrape_status()

    def scrape_status(self) -> dict:
        with self._scrape_lock:
            return {
                "status": self._scrape_state["status"],
                "running": bool(self._scrape_state["running"]),
                "categories": list(self._scrape_state["categories"]),
                "completed_categories": int(self._scrape_state["completed_categories"]),
                "total_categories": int(self._scrape_state["total_categories"]),
                "started_at": self._scrape_state["started_at"],
                "finished_at": self._scrape_state["finished_at"],
                "items": int(self._scrape_state["items"]),
                "scored_items": int(self._scrape_state["scored_items"]),
                "error": self._scrape_state["error"],
            }

    def wait_scrape_idle(self, timeout: float = 5.0) -> bool:
        with self._scrape_lock:
            worker = self._scrape_thread
        if worker is not None:
            worker.join(timeout)
        return worker is None or not worker.is_alive()

    # ------------------------------------------------------------------
    # Sold! Watch Session Arm / Disarm & Display Status
    # ------------------------------------------------------------------

    @staticmethod
    def _reject_extra_fields(payload, allowed: set[str], message: str) -> dict:
        if payload is None:
            return {}
        if not isinstance(payload, Mapping):
            raise ValueError(message)
        extra = set(payload.keys()) - allowed
        if extra:
            names = ", ".join(sorted(str(k) for k in extra))
            raise ValueError(f"{message}; unexpected fields: {names}")
        return dict(payload)

    def _active_league(self) -> str:
        leagues = list(self.catalog().get("leagues") or [])
        if leagues:
            return str(leagues[0]).strip()
        try:
            from poe2trade.app import asset_paths

            set_id = asset_paths.active_model_set()
            if set_id and set_id != asset_paths.DEFAULT_MODEL_SET:
                meta = asset_paths.model_set_metadata(set_id)
                league = str(meta.get("league") or meta.get("label") or "").strip()
                if league:
                    return league
            bundled = asset_paths.bundled_set_league()
            if bundled:
                return str(bundled).strip()
        except Exception:
            pass
        return ""

    def _resolve_watch_id(
        self,
        watch_id: str | None = None,
        *,
        create_if_missing: bool = False,
        listing_type: str | None = None,
    ) -> str | None:
        if self.manager is None:
            return None
        if watch_id is not None:
            if not isinstance(watch_id, str) or not watch_id.strip():
                raise ValueError("watch_id must be a non-empty string")
            return self.manager.store.get(watch_id.strip())["id"]

        watches = self.manager.store.watches()
        armed = next((w for w in watches if w.get("session") is not None), None)
        if armed is not None:
            return armed["id"]

        selected = self._selected_watch_getter() if self._selected_watch_getter else None
        if selected and any(w["id"] == selected for w in watches):
            return selected

        if watches:
            return watches[0]["id"]

        if create_if_missing:
            username = str(self.config.get("stash_scrape_username", "") or "").strip()
            league = self._active_league()
            if not username or not league:
                raise ValueError("Create a watch on the desktop first")
            resolved_type = (
                listing_type if listing_type in ("merchant", "all") else self._default_listing_type()
            )
            created = self.manager.save(
                WatchSpec(
                    account=username,
                    league=league,
                    listing_type=resolved_type,
                    categories=(),
                    interval_minutes=DEFAULT_WATCH_INTERVAL_MINUTES,
                )
            )
            return created["id"]
        return None

    def _watch_display_status(self, watch_id: str | None) -> dict:
        if self.manager is None or watch_id is None:
            return {
                "watch_id": None,
                "configured": False,
                "armed": False,
                "state": "disarmed",
                "listing_type": self._default_listing_type(),
                "toggle_label": sold_toggle_label(False),
                "started_at": None,
                "armed_at": None,
                "sales_this_session": {"sold": 0, "exalted": 0.0, "unconverted": 0},
                "last_pull_at": None,
                "last_complete_at": None,
                "checking": False,
            }
        watch = self.manager.store.get(watch_id)
        report = self.manager.store.sales(watch_id)
        current = next((s for s in report["sessions"] if s["ended_at"] is None), None)
        active_run = self.manager.active_run()
        armed = current is not None
        state = "disarmed" if current is None else ("arming" if current["armed_at"] is None else "armed")
        session_totals = (
            {
                "sold": int(current["sold"]),
                "exalted": float(current["exalted"]),
                "unconverted": int(current["unconverted"]),
            }
            if current is not None
            else {"sold": 0, "exalted": 0.0, "unconverted": 0}
        )
        return {
            "watch_id": watch["id"],
            "configured": True,
            "armed": armed,
            "state": state,
            "listing_type": watch["settings"]["listing_type"],
            "toggle_label": sold_toggle_label(armed),
            "started_at": current["started_at"] if current else None,
            "armed_at": current["armed_at"] if current else None,
            "sales_this_session": session_totals,
            "last_pull_at": watch["last_check"],
            "last_complete_at": watch["last_complete_at"],
            "checking": bool(active_run and active_run["watch_id"] == watch["id"]),
        }

    def arm_watch(
        self,
        *,
        watch_id: str | None = None,
        payload=None,
        listing_type: str | None = None,
        source: str = "http",
    ) -> dict:
        data = self._reject_extra_fields(payload, {"listing_type"}, "Watch parameters are locked on the desktop")
        requested_scope = None
        if listing_type is not None:
            requested_scope = self._validate_listing_type(listing_type)
        if "listing_type" in data:
            body_scope = self._validate_listing_type(data["listing_type"])
            if requested_scope is not None and requested_scope != body_scope:
                raise ValueError("Conflicting listing_type values")
            requested_scope = body_scope

        if self.manager is None:
            raise ValueError("Create a watch on the desktop first")

        if watch_id is not None:
            target = self._resolve_watch_id(watch_id, create_if_missing=False)
            current = self.manager.store.get(target)
            was_armed = current.get("session") is not None
            effective_scope = requested_scope if requested_scope is not None else current["settings"]["listing_type"]
        else:
            watches = self.manager.store.watches()
            armed_watch = next((w for w in watches if w.get("session") is not None), None)
            was_armed = armed_watch is not None
            if armed_watch is not None:
                target = armed_watch["id"]
                effective_scope = requested_scope if requested_scope is not None else armed_watch["settings"]["listing_type"]
            elif watches:
                # Absent scope keeps the resolved watch's own scope; the
                # desktop config default only seeds a newly created watch.
                target = self._resolve_watch_id(None, create_if_missing=False)
                existing_scope = self.manager.store.get(target)["settings"]["listing_type"]
                effective_scope = requested_scope if requested_scope is not None else existing_scope
            else:
                effective_scope = requested_scope if requested_scope is not None else self._default_listing_type()
                target = self._resolve_watch_id(None, create_if_missing=True, listing_type=effective_scope)

        if target is None:
            raise ValueError("Create a watch on the desktop first")

        current = self.manager.store.get(target)
        if current["settings"]["listing_type"] != effective_scope:
            updated_spec = WatchSpec(**(current["settings"] | {"listing_type": effective_scope}))
            sibling = next(
                (
                    w
                    for w in self.manager.store.watches()
                    if w["id"] != target and WatchSpec(**w["settings"]).scope == updated_spec.scope
                ),
                None,
            )
            if sibling is not None and (watch_id is None or source == "desktop"):
                if was_armed:
                    self.manager.disarm(target)
                target = sibling["id"]
            else:
                self.manager.save(updated_spec, watch_id=target)

        self._record_command("arm_watch", source=source, watch_id=target, listing_type=effective_scope)
        self.manager.arm(target, notify=not was_armed)
        return self._watch_display_status(target)

    def disarm_watch(self, *, watch_id: str | None = None, payload=None, source: str = "http") -> dict:
        self._reject_extra_fields(payload, set(), "Watch parameters are locked on the desktop")
        target = self._resolve_watch_id(watch_id, create_if_missing=False)
        if target is None:
            if watch_id is not None:
                raise KeyError("Watch not found")
            self._record_command("disarm_watch", source=source, watch_id=None)
            return self._watch_display_status(None)
        self._record_command("disarm_watch", source=source, watch_id=target)
        self.manager.disarm(target)
        return self._watch_display_status(target)

    def status(self, *, watch_id: str | None = None) -> dict:
        target = self._resolve_watch_id(watch_id, create_if_missing=False)
        watch_status = self._watch_display_status(target)
        return {
            "feature": SOLD_TITLE,
            "listing_type": watch_status["listing_type"],
            "scrape": self.scrape_status(),
            "watch": watch_status,
            "categories": self.available_categories(),
        }

    def session_sales(self, *, watch_id: str | None = None) -> dict:
        target = self._resolve_watch_id(watch_id, create_if_missing=False)
        if self.manager is None or target is None:
            return {
                "feature": SOLD_TITLE,
                "watch_id": None,
                "armed": False,
                "toggle_label": sold_toggle_label(False),
                "sessions": [],
                "sales": [],
                "total": {"sold": 0, "exalted": 0.0, "unconverted": 0},
            }
        report = self.manager.store.sales(target)
        armed = any(s["ended_at"] is None for s in report["sessions"])
        return {
            "feature": SOLD_TITLE,
            "watch_id": target,
            "armed": armed,
            "toggle_label": sold_toggle_label(armed),
            **report,
        }

    # ------------------------------------------------------------------
    # Device Push Token Registration & Revocation
    # ------------------------------------------------------------------

    def register_device(self, payload, *, source: str = "http") -> dict:
        data = self._reject_extra_fields(
            payload,
            {"device_id", "platform", "push_token", "device_name", "sandbox"},
            "Send device_id, platform, and push_token",
        )
        if self.manager is None:
            raise ValueError("StashWatch store is unavailable")
        device = self.manager.store.register_push_device(
            data.get("device_id"),
            data.get("platform"),
            data.get("push_token"),
            device_name=data.get("device_name", ""),
            sandbox=data.get("sandbox", False),
            now=self.clock(),
        )
        # Log device registration without ever recording the push token.
        self._record_command(
            "register_device",
            source=source,
            device_id=device["device_id"],
            platform=device["platform"],
        )
        return device

    def list_devices(self) -> list[dict]:
        if self.manager is None:
            return []
        return self.manager.store.push_devices()

    def revoke_device(self, device_id: str, *, source: str = "http") -> dict:
        if self.manager is None:
            raise KeyError("Device not found")
        revoked = self.manager.store.revoke_push_device(device_id, now=self.clock())
        self._record_command(
            "revoke_device",
            source=source,
            device_id=revoked["device_id"],
            platform=revoked["platform"],
        )
        return revoked

    def close(self) -> bool:
        with self._scrape_lock:
            self._scrape_stop.set()
            worker = self._scrape_thread
        if worker is not None:
            worker.join(2)
        return worker is None or not worker.is_alive()
