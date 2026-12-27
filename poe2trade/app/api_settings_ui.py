"""Settings for the loopback listener shared with Help → Setups."""
from __future__ import annotations

import http.client
import json
import queue
import threading
from tkinter import messagebox

import customtkinter as ctk

from poe2trade.app.remote_access_help import _port


SAMPLE_ITEM = "Item Class: Rings\nRarity: Rare\nDoom Band\nRuby Ring\n--------\n+30 to maximum Life"


def _pricing_call(port, token):
    # Connect directly. Never forward the desktop token to a proxy or redirect.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.request("POST", "/predict", json.dumps({"item_text": SAMPLE_ITEM}),
                           {"Content-Type": "application/json", "X-API-Key": token})
        response = connection.getresponse()
        return f"HTTP {response.status}", response.read().decode("utf-8")
    finally:
        connection.close()


class ApiSettingsView(ctk.CTkFrame):
    def __init__(self, parent, runtime):
        super().__init__(parent, fg_color="transparent")
        self.runtime = runtime
        self._results = queue.SimpleQueue()
        self._after_id = None
        self.pack(fill="x", padx=10, pady=6)
        self.enabled = ctk.CTkSwitch(self, text="Enable local API", command=self._toggle_api)
        self.enabled.pack(anchor="w", pady=4)
        self.status = ctk.CTkLabel(self, text="", anchor="w", wraplength=520, justify="left")
        self.status.pack(fill="x")

        port_row = ctk.CTkFrame(self, fg_color="transparent")
        port_row.pack(fill="x", pady=6)
        ctk.CTkLabel(port_row, text="Port").pack(side="left")
        self.port = ctk.CTkEntry(port_row, width=80)
        self.port.pack(side="left", padx=10)
        self.port.bind("<Return>", self._save_port)
        self.port.bind("<FocusOut>", self._save_port)
        ctk.CTkLabel(port_row, text="Turn off the API to change the port.", text_color="#9AA7B4").pack(side="left")

        credentials = ctk.CTkFrame(self, fg_color="transparent")
        credentials.pack(fill="x", pady=6)
        self.token = ctk.CTkLabel(credentials, text="")
        self.token.pack(side="left")
        self.copy = ctk.CTkButton(credentials, text="Copy", width=75, command=self._copy_token)
        self.copy.pack(side="left", padx=10)
        self.regenerate = ctk.CTkButton(credentials, text="Regenerate", width=105, command=self._regenerate)
        self.regenerate.pack(side="left")

        self.view = ctk.CTkCheckBox(self, text="Sold!", command=self._save_doors)
        self.view.pack(anchor="w", pady=(10, 4))
        self.pricing = ctk.CTkCheckBox(self, text="Item pricing", command=self._save_doors)
        self.pricing.pack(anchor="w", pady=4)
        ctk.CTkLabel(self, text="Sold! and Item pricing use the same token. For remote access, see Help → Setups.",
                     text_color="#9AA7B4", anchor="w").pack(fill="x")
        self.message = ctk.CTkLabel(self, text="", text_color="#E9BE75", anchor="w", wraplength=520, justify="left")
        self.message.pack(fill="x")

        test_row = ctk.CTkFrame(self, fg_color="transparent")
        test_row.pack(fill="x", pady=4)
        self.test_button = ctk.CTkButton(test_row, text="Test pricing call", command=self._test_pricing)
        self.test_button.pack(side="left")
        self.result_status = ctk.CTkLabel(test_row, text="")
        self.result_status.pack(side="left", padx=10)
        self.payload = ctk.CTkTextbox(self, height=165, wrap="char", state="disabled")

        devices_header = ctk.CTkLabel(self, text="Sold! push devices", font=("Segoe UI", 13, "bold"), anchor="w")
        devices_header.pack(fill="x", pady=(10, 2))
        self.devices_empty = ctk.CTkLabel(
            self,
            text="No devices registered for Sold! notifications.",
            text_color="#9AA7B4",
            anchor="w",
        )
        self.devices_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.devices_frame.pack(fill="x")
        self.device_rows = {}
        self.refresh()
        # Home and Help are cached views. Re-read the listener when Home reappears.
        self.bind("<Map>", lambda _event: self.refresh())

    def refresh(self):
        config = self.runtime.config
        running = self.runtime.server is not None
        for control, checked in ((self.enabled, running),
                                 (self.view, config.get("stash_watch_api_view_enabled", True)),
                                 (self.pricing, config.get("stash_watch_api_pricing_enabled", True))):
            control.select() if checked else control.deselect()
        port = config.get("stash_watch_api_port", 5006)
        self.port.configure(state="normal")
        self.port.delete(0, "end")
        self.port.insert(0, str(port))
        if running:
            self.port.configure(state="disabled")
        self.status.configure(text=f"Running at http://127.0.0.1:{port}" if running else
                              self.runtime.api_error or f"Stopped · 127.0.0.1:{port}")
        has_token = bool(config.get("stash_watch_api_token"))
        self.token.configure(text="Access token   ••••••••••••" if has_token else "Access token   Enable API to create")
        for button in (self.copy, self.regenerate):
            button.configure(state="normal" if has_token else "disabled")
        self.test_button.configure(state="normal" if running and self._after_id is None else "disabled")
        self._refresh_devices()

    def _refresh_devices(self):
        devices = self.runtime.push_devices() if hasattr(self.runtime, "push_devices") else []
        for child in list(self.devices_frame.winfo_children()):
            child.destroy()
        self.device_rows = {}
        if not devices:
            self.devices_empty.pack(fill="x", before=self.devices_frame)
            return
        self.devices_empty.pack_forget()
        for dev in devices:
            device_id = dev["device_id"]
            platform = "iOS" if dev["platform"] == "ios" else "Android"
            title = f"{dev['device_name']} ({device_id})" if dev.get("device_name") else device_id
            row = ctk.CTkFrame(self.devices_frame, fg_color="transparent")
            row.pack(fill="x", pady=2)
            label = ctk.CTkLabel(row, text=f"{title} · {platform}", anchor="w")
            label.pack(side="left", fill="x", expand=True)
            revoke = ctk.CTkButton(
                row,
                text="Revoke",
                width=80,
                fg_color="#523C2F",
                hover_color="#70503A",
                command=lambda key=device_id: self._revoke_device(key),
            )
            revoke.pack(side="right")
            self.device_rows[device_id] = (label, revoke)

    def _revoke_device(self, device_id: str):
        self._apply(
            lambda: self.runtime.revoke_push_device(device_id),
            f"Revoked Sold! notifications for {device_id}.",
        )

    def _apply(self, action, success=""):
        try:
            action()
            self.message.configure(text=success)
        except (ValueError, OSError) as exc:
            self.message.configure(text=str(exc))
        self.refresh()

    def _save_port(self, _event=None):
        if self.runtime.server is None:
            self._apply(lambda: self.runtime.set_api_port(_port(self.port.get())))

    def _toggle_api(self):
        def toggle():
            if self.enabled.get():
                self.runtime.set_api_port(_port(self.port.get()))
            self.runtime.enable_api(self.enabled.get())
        self._apply(toggle)

    def _save_doors(self):
        self._apply(lambda: self.runtime.set_api_doors(view=self.view.get(), pricing=self.pricing.get()))

    def _copy_token(self):
        self.clipboard_clear()
        self.clipboard_append(self.runtime.config["stash_watch_api_token"])
        self.message.configure(text="Access token copied.")

    def _regenerate(self):
        if messagebox.askyesno("Regenerate access token?",
                               "The old token will stop working immediately for Sold! and item pricing. "
                               "You’ll need to update every connected device and app.",
                               parent=self.winfo_toplevel(), default="no"):
            self._apply(self.runtime.regenerate_api_token, "Token replaced. Copy it to your connected apps.")

    def _test_pricing(self):
        port = self.runtime.server.server_port
        token = self.runtime.config["stash_watch_api_token"]
        self.test_button.configure(state="disabled")
        self.result_status.configure(text="Pricing a sample Ruby Ring…")
        self.payload.pack_forget()

        def call():
            try:
                self._results.put(_pricing_call(port, token))
            except (OSError, http.client.HTTPException, ValueError) as exc:
                self._results.put(("Request failed", str(exc)))

        threading.Thread(target=call, name="Local API test", daemon=True).start()
        self._after_id = self.after(100, self._show_result)

    def _show_result(self):
        try:
            status, body = self._results.get_nowait()
        except queue.Empty:
            self._after_id = self.after(100, self._show_result)
            return
        self._after_id = None
        self.result_status.configure(text=status)
        self.payload.configure(state="normal")
        self.payload.delete("1.0", "end")
        self.payload.insert("1.0", body)
        self.payload.configure(state="disabled")
        self.payload.pack(fill="x", pady=6)
        self.test_button.configure(state="normal" if self.runtime.server else "disabled")

    def destroy(self):
        if self._after_id:
            self.after_cancel(self._after_id)
        super().destroy()
