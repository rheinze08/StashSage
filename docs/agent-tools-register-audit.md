# Audit: Desktop App Tools Register for External Agents over Tailscale

**Audited baseline:** `origin/main` (`591df7ab`, v1.0.3)

---

## Verdict

1. **Does the StashSage desktop app expose a tools register?**
   **Yes.** `poe2trade/app/stash_watch_mcp.py` implements a Model Context Protocol (MCP) JSON-RPC 2.0 Streamable HTTP server mounted at `POST /mcp` on the desktop app's opt-in loopback listener (`poe2trade/app/stash_watch_api.py:237`). It exposes **9 canonical tools** (`MCP_TOOLS`, `stash_watch_mcp.py:37-190`) plus 11 kebab-case/short aliases (`_TOOL_ALIASES`, `stash_watch_mcp.py:23-35`), and ships in packaged Windows and Linux desktop bundles (not stripped by `tools/curate_stage.py:48-87` or `build_app.bat`).

2. **Can an external agent on another device discover and call it remotely over Tailscale?**
   **Yes.** When the desktop owner enables API access (`127.0.0.1:5006` by default, `poe2trade/app/stash_watch_runtime.py:99-119`) and runs `tailscale serve --bg --https=10000 http://127.0.0.1:5006` (`poe2trade/app/remote_access_help.py:18-19`), Tailscale terminates TLS on the tailnet interface (`https://<machine>.<tailnet>.ts.net:10000`) and reverse-proxies HTTP over local loopback to `127.0.0.1:5006`. Nothing in the Flask application blocks proxied `Host` headers, `X-Forwarded-*` headers, `Accept` headers, or JSON-RPC bodies on `/mcp`. An external agent runner on another device in the same tailnet can:
   - **Discover tools (`tools/list`)**: **Yes** with the desktop access token (`HTTP 200`, all 9 tool definitions); **refused** without it (`HTTP 401`).
   - **Call read tools (`get_status`, `get_session_sales`, `list_watches`, `get_listings`)**: **Yes** with the token and the `Sold!` door enabled (`HTTP 200`); **refused** without the token (`HTTP 401`).
   - **Call write / action tools (`arm_watch`, `disarm_watch`, `check_watch`, `start_scrape`, and `predict`)**: **Yes** with the token and the matching door enabled (`HTTP 200`); **refused** without the token (`HTTP 401`, zero commands recorded or executed).

3. **Is what is documented the same as what is implemented?**
   **No (on `origin/main`).** Before this PR updated `docs/agents.txt`, neither `docs/agents.txt` (`lines 58-94` on `origin/main`), nor the website template `index.html.j2` (`#setups`, `#setup-agent-guide`, `#desktop-api` at `lines 635-729`), nor `llms.txt.j2` (`lines 19-28`), nor `docs/LOCAL_PREDICTION.md` mentioned `/mcp` or any of the 9 MCP tools. In addition, `#desktop-api` (`index.html.j2:711-726`) omits the Stage 2 Sold! session and `/remote/*` HTTP endpoints (`POST /remote/scrape`, `GET /remote/status`, `POST /remote/watch/arm`, `POST /remote/watch/disarm`, `GET /remote/sales`, `POST /stash/watches/{id}/arm`, `/disarm`, `GET /stash/watches/{id}/sales`, `/remote/devices`), and `poe2trade/app/remote_access_ui.py:35` in desktop `Help → Setups` still states *"They do not run StashScrape remotely"*, contradicting both MCP `start_scrape` and `POST /remote/scrape`.

---

## 1. MCP Tools Register Inventory (`poe2trade/app/stash_watch_mcp.py`)

### Route & JSON-RPC 2.0 Surface

- **Route registration:** `register_mcp_routes(flask_app, config, control)` (`poe2trade/app/stash_watch_mcp.py:351-396`), wired in `create_app()` (`poe2trade/app/stash_watch_api.py:237`).
- **Path & HTTP methods:** `/mcp` with `methods=["POST", "GET", "DELETE"]` (endpoint `mcp_endpoint`, `stash_watch_mcp.py:352`):
  - `POST /mcp`: Accepts a single JSON-RPC 2.0 request/notification object or a non-empty JSON batch array (`lines 357-380`).
  - `GET /mcp` and `DELETE /mcp`: Run `@app.before_request` authentication first (`stash_watch_api.py:39`), then return `HTTP 405 Method Not Allowed` with empty body and `Allow: POST` (`stash_watch_mcp.py:354-355`), signalling per MCP Streamable HTTP that standalone server-initiated GET SSE streams and explicit session teardown are not used.
- **JSON-RPC 2.0 methods (`_handle_message`, `stash_watch_mcp.py:284-348`):**
  - `initialize` (`lines 312-329`): Negotiates `protocolVersion` against `SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")` (falling back to `DEFAULT_PROTOCOL_VERSION = "2025-03-26"`), returns `capabilities: {"tools": {"listChanged": False}}`, `serverInfo: {"name": "stashsage-desktop", "version": __version__}`, and `instructions`, and issues (or echoes) an `Mcp-Session-Id` header (`secrets.token_urlsafe(24)`). `Mcp-Session-Id` is statelessly echoed if supplied on later calls (`lines 382-385`) and is never required to call `tools/list` or `tools/call`.
  - `ping` (`lines 331-332`): Returns `{}`.
  - `tools/list` (`lines 334-335`): Returns `{"tools": list(MCP_TOOLS)}`.
  - `tools/call` (`lines 337-346`): Validates `params.name` (resolving `_TOOL_ALIASES` against `_KNOWN_TOOLS`) and `params.arguments` (must be a JSON object or omitted/`null`), dispatches `_call_tool()`, and wraps the outcome via `_tool_response()` (`lines 194-204`) as `{"content": [{"type": "text", "text": "<json>"}], "structuredContent": <dict>, "isError": <bool>}`.
  - Notifications (JSON-RPC objects without `"id"`, e.g. `notifications/initialized`, `lines 308-310, 372-378`): Return `HTTP 202 Accepted` with an empty body.
  - Error handling: `-32700` Parse error (`HTTP 400`), `-32600` Invalid JSON-RPC 2.0 request / Empty batch (`HTTP 400` on empty batch), `-32601` Method not found, `-32602` Invalid params (`params` not an object, missing/unknown tool name, non-object `arguments`). Tool validation, conflict, missing-watch, and disabled-door failures return a JSON-RPC `result` with `"isError": true` and `structuredContent` carrying the error payload (`lines 207-220, 244-245, 280-281`).
- **Response content negotiation (`lines 387-395`):** Defaults to `application/json` (including when `Accept: application/json, text/event-stream`); emits `text/event-stream` (`event: message\ndata: <json>\n\n`) when `Accept` includes `text/event-stream` without `application/json`.

### Exact `MCP_TOOLS` Enumeration (`poe2trade/app/stash_watch_mcp.py:37-190`)

| # | `name` | Aliases (`_TOOL_ALIASES`, `L23-35`) | Door Toggle | Backing Call | Exact `description` |
|---|---|---|---|---|---|
| 1 | `start_scrape` | `start-scrape` | Sold! (`stash_watch_api_view_enabled`) | `control.start_scrape(arguments, source="mcp")` | `"Start a StashScrape on the desktop using locked desktop settings (username, listing type, wait between searches, save folder) for the selected categories."` |
| 2 | `arm_watch` | `arm-watch` | Sold! (`stash_watch_api_view_enabled`) | `control.arm_watch(watch_id=..., payload=extra, source="mcp")` | `"Arm the Sold! watch session on the desktop and begin baseline/sale detection."` |
| 3 | `disarm_watch` | `disarm-watch` | Sold! (`stash_watch_api_view_enabled`) | `control.disarm_watch(watch_id=..., payload=extra, source="mcp")` | `"Disarm the active Sold! watch session on the desktop."` |
| 4 | `get_status` | `watch-status`, `get-status`, `status` | Sold! (`stash_watch_api_view_enabled`) | `control.status(watch_id=...)` | `"Get current Sold! watch session status, StashScrape status, sales this session, last pull time, and available categories."` |
| 5 | `get_session_sales` | `session-sales`, `get-session-sales` | Sold! (`stash_watch_api_view_enabled`) | `control.session_sales(watch_id=...)` | `"Get Sold! session totals, session history, and confirmed listing_sold events."` |
| 6 | `predict` | *(none)* | Item pricing (`stash_watch_api_pricing_enabled`) | `prediction_api.predict()` via `_invoke_local_predict` | `"Price a copied rare Path of Exile 2 item using the desktop's active model set (same surface as local POST /predict)."` |
| 7 | `list_watches` | `list-watches` | Sold! (`stash_watch_api_view_enabled`) | `control.manager.store.watches()` | `"List saved StashWatch configurations on the desktop."` |
| 8 | `check_watch` | `check-watch` | Sold! (`stash_watch_api_view_enabled`) | `control.manager.check_now(target)` | `"Trigger an immediate StashWatch poll on the desktop."` |
| 9 | `get_listings` | `get-listings` | Sold! (`stash_watch_api_view_enabled`) | `control.manager.store.listings(target)` | `"Get currently visible listings from the desktop StashWatch store."` |

#### Exact Input Schemas (`inputSchema`)

- **`start_scrape`** (`stash_watch_mcp.py:45-57`):
  ```json
  {
    "type": "object",
    "properties": {
      "categories": {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "description": "StashScrape category names to include."
      }
    },
    "required": ["categories"],
    "additionalProperties": false
  }
  ```
- **`arm_watch`** (`L62-72`), **`disarm_watch`** (`L77-87`), **`get_status`** (`L96-106`), **`get_session_sales`** (`L111-121`), **`check_watch`** (`L162-172`), **`get_listings`** (`L177-187`) — all 6 share the exact same schema:
  ```json
  {
    "type": "object",
    "properties": {
      "watch_id": {
        "type": "string",
        "description": "Optional saved watch ID; defaults to the active desktop watch."
      }
    },
    "additionalProperties": false
  }
  ```
- **`predict`** (`L130-145`):
  ```json
  {
    "type": "object",
    "properties": {
      "item_text": {
        "type": "string",
        "description": "Copied Path of Exile 2 item text."
      },
      "league": {
        "type": "string",
        "description": "Optional league ID/label matching the desktop's active league."
      }
    },
    "required": ["item_text"],
    "additionalProperties": false
  }
  ```
- **`list_watches`** (`L150-155`):
  ```json
  {
    "type": "object",
    "properties": {},
    "additionalProperties": false
  }
  ```

---

## 2. Authentication and Per-Door Gating

### Opt-In Listener & Bearer / `X-API-Key` Token

- **Disabled by default:** `DEFAULT_CONFIG` (`poe2trade/app/config_manager.py:55-59`) initializes `stash_watch_api_enabled: False`, `stash_watch_api_view_enabled: True`, `stash_watch_api_pricing_enabled: True`, `stash_watch_api_port: 5006`, and `stash_watch_api_token: ""`. No socket is opened and no token is generated until the user opts in (`tests/test_stash_watch_runtime.py::test_remote_access_is_off_by_default_and_token_is_not_generated`).
- **Token creation & persistence:** `WatchRuntime.enable_api(True)` (`poe2trade/app/stash_watch_runtime.py:99-119`) mints `secrets.token_urlsafe(32)` if `stash_watch_api_token` is blank, binds `make_server("127.0.0.1", port, app, threaded=True)`, and saves `stash_watch_api_enabled=True` and `stash_watch_api_token`. Both `Home → Settings → API` (`poe2trade/app/api_settings_ui.py:35, 161-166`) and `Help → Setups` (`poe2trade/app/remote_access_ui.py:37-39, 175-178`) control this same `WatchRuntime` (`tests/test_remote_access_ui.py::test_api_settings_share_port_token_and_listener_with_setups`).
- **Identical auth enforcement on `/mcp`:** `/mcp` sits behind the app-wide `@app.before_request def authenticate()` hook (`poe2trade/app/stash_watch_api.py:39-69`):
  - Extracts `X-API-Key` or `Authorization: Bearer <token>` (case-insensitive `bearer ` prefix, `lines 40-43`).
  - Reads `config.get("stash_watch_api_token")` dynamically on each request (`line 46`) so `WatchRuntime.regenerate_api_token()` invalidates the old token immediately without restarting the server (`tests/test_stash_watch_runtime.py::test_token_rotation_and_door_changes_apply_on_the_live_listener`).
  - Verifies with `hmac.compare_digest(supplied.encode(), expected.encode())` (`line 47`), returning `HTTP 401` `{"error": "A valid Sold! API token is required"}` (`line 52`) on missing or invalid tokens across `POST /mcp`, `GET /mcp`, and `DELETE /mcp` (`tests/test_mobile_companion_stage2.py::test_remote_control_device_and_mcp_routes_reject_unauthenticated_and_cross_origin`).

### Per-Door Toggles (`Item pricing` vs `Sold!`)

The two checkboxes in `Home → Settings → API` (`api_settings_ui.py:55-58`, `WatchRuntime.set_api_doors` in `stash_watch_runtime.py:86-88`) gate MCP at two levels:

1. **Listener door check (`stash_watch_api.py:63-66`):**
   - For `request.endpoint == "mcp_endpoint"`, if **neither** `stash_watch_api_view_enabled` nor `stash_watch_api_pricing_enabled` is `True`, `authenticate()` returns `HTTP 403` `{"error": "Desktop API access is disabled in Settings → API."}` (`test_mobile_companion_stage2.py:926-927`).
   - If **either** door is `True`, `initialize`, `ping`, and `tools/list` return `HTTP 200` (`tools/list` always returns all 9 tool schemas).
2. **Per-tool door check (`stash_watch_mcp.py:211-220, 239-245`):**
   - **Pricing door (`stash_watch_api_pricing_enabled`)** gates **`predict`**: `_invoke_local_predict()` (`lines 211-220`) checks `config.get("stash_watch_api_pricing_enabled", True)` and, when `False`, returns JSON-RPC `result` with `isError: true` and `structuredContent` matching `prediction_api.error("forbidden", "Item pricing is disabled in Settings → API.", 403, include_request_id=False)` (`test_mobile_companion_stage2.py:916-924`).
   - **Sold! door (`stash_watch_api_view_enabled`)** gates **all other 8 tools** (`start_scrape`, `arm_watch`, `disarm_watch`, `get_status`, `get_session_sales`, `list_watches`, `check_watch`, `get_listings`): `_call_tool()` (`lines 244-245`) checks `config.get("stash_watch_api_view_enabled", True)` right after `if name == "predict":` and, when `False`, returns `isError: true` with `structuredContent: {"error": "StashWatch view is disabled in Settings → API."}`.

| `Sold!` Door (`view_enabled`) | `Item pricing` Door (`pricing_enabled`) | `initialize` / `ping` / `tools/list` | `tools/call` `predict` | `tools/call` (other 8 tools) |
|---|---|---|---|---|
| `True` | `True` | `HTTP 200` | `HTTP 200` (`isError: false`) | `HTTP 200` (`isError: false`) |
| `True` | `False` | `HTTP 200` | `HTTP 200` (`isError: true`, `forbidden`) | `HTTP 200` (`isError: false`) |
| `False` | `True` | `HTTP 200` | `HTTP 200` (`isError: false`) | `HTTP 200` (`isError: true`, disabled error) |
| `False` | `False` | `HTTP 403` | `HTTP 403` | `HTTP 403` |

---

## 3. HTTP API Surface and Relationship to the MCP Register

All routes in `poe2trade/app/stash_watch_api.py:99-237` run on the same Flask app and share the **exact same `DesktopControlSurface` instance** (`poe2trade/app/stash_watch_control.py:55`), `WatchManager`/`WatchStore` (`poe2trade/app/stash_watch.py`), and `prediction_api.predict` function (`poe2trade/app/prediction_api.py:110`) — there is no parallel state or duplicate business logic.

| Method & Route | `stash_watch_api.py` | One-Line Summary | Relationship to MCP Register |
|---|---|---|---|
| `GET /` | `L99` | Serves the `PHONE_PAGE` web companion (or `LOGIN_PAGE` HTML 401 prompt without a token). | Browser companion UI only. |
| `POST /predict` | `L103` | Scores copied rare PoE2 item text against the desktop's active model set (`prediction_api.predict`). | **Same handler** invoked in-process by MCP `predict` (`stash_watch_mcp.py:225-226`), plus MCP records `"predict"` in `control`. |
| `POST /predict-gui` | `L104` | Alias to `prediction_api.predict` with identical request/response contract as `POST /predict`. | Covered by MCP `predict` (same handler). |
| `GET /stash/catalog` | `L106` | Lists supported trade `categories` and known trade `leagues`. | `categories` is also returned by MCP `get_status`; `leagues` is HTTP-only. |
| `GET /stash/watches` | `L110` | Lists saved watch configurations and their run/session metadata (`manager.store.watches()`). | **Same store query** as MCP `list_watches` (`stash_watch_mcp.py:265`). |
| `POST /stash/watches` | `L114` | Creates a paused watch from `{account, league, listing_type, categories, interval_minutes}` (HTTP 201). | **HTTP-only** (MCP locks watch parameters to desktop config, though `arm_watch` auto-creates a default watch when `stash_scrape_username` and an active league exist; `stash_watch_control.py:356-374`). |
| `PATCH /stash/watches/<watch_id>` | `L118` | Edits a saved watch while idle, with optional `If-Match` optimistic concurrency. | **HTTP-only** (MCP locks watch settings on the desktop). |
| `POST /stash/watches/<watch_id>/start` | `L127` | Enables recurring scheduled checks (`enabled=True`) without opening a Sold! session. | **HTTP-only** (MCP `arm_watch` opens a Sold! session, enables scheduling, and runs an immediate baseline check). |
| `POST /stash/watches/<watch_id>/pause` | `L131` | Disables recurring checks (`enabled=False`), stops active polling, and ends any open Sold! session. | **HTTP-only** (MCP `disarm_watch` ends the Sold! session without disabling scheduled checks). |
| `POST /stash/watches/<watch_id>/check` | `L135` | Triggers an immediate asynchronous watch poll (HTTP 202) with optional `X-Request-ID` idempotency. | **Same `manager.check_now` call** as MCP `check_watch` (`stash_watch_mcp.py:273`). |
| `GET /stash/runs/<run_id>` | `L139` | Reads status and timestamps of a specific check job (`manager.store.run(run_id)`). | **HTTP-only** (MCP `get_status` reports `checking`, `last_pull_at`, and `last_complete_at`). |
| `GET /stash/watches/<watch_id>/listings` | `L143` | Reads current visible listings as JSON, or UTF-8 BOM CSV when `?format=csv` is passed. | **Same `manager.store.listings` query** as MCP `get_listings` (`stash_watch_mcp.py:279`, JSON only). |
| `GET /stash/watches/<watch_id>/sales` | `L150` | Reads Sold! `sessions`, confirmed `listing_sold` `sales`, and `total` for `<watch_id>`. | Wrapped by `control.session_sales()` (`stash_watch_control.py:456-474`) for MCP `get_session_sales` and `GET /remote/sales`. |
| `GET /stash/watches/<watch_id>/events` | `L154` | Reads cursor-paginated raw listing events (`after`, `limit`, `next_cursor`, `generation`, `head_cursor`). | **HTTP-only** (MCP exposes confirmed `listing_sold` events via `get_session_sales`). |
| `POST /stash/watches/<watch_id>/arm` | `L176` | Arms a Sold! session on `<watch_id>` via `control.arm_watch(watch_id=..., source="http")`. | **Same `DesktopControlSurface.arm_watch` method** as MCP `arm_watch`. |
| `POST /stash/watches/<watch_id>/disarm` | `L182` | Disarms the Sold! session on `<watch_id>` via `control.disarm_watch(watch_id=..., source="http")`. | **Same `DesktopControlSurface.disarm_watch` method** as MCP `disarm_watch`. |
| `GET /remote/status` | `L188` | Companion status snapshot (`feature`, `scrape`, `watch`, `categories`) via `control.status()`. | **Same `DesktopControlSurface.status` method and JSON shape** as MCP `get_status` (`test_mobile_companion_stage2.py:802-805`). |
| `POST /remote/scrape` | `L194` | Starts a background StashScrape for `{categories}` using locked desktop settings (HTTP 202). | **Same `DesktopControlSurface.start_scrape` method** as MCP `start_scrape` (`test_mobile_companion_stage2.py:820-838`). |
| `POST /remote/watch/arm` | `L201` | Companion route arming the active/default watch via `control.arm_watch()`. | **Same `DesktopControlSurface.arm_watch` method** as MCP `arm_watch`. |
| `POST /remote/watch/disarm` | `L207` | Companion route disarming the active/default watch via `control.disarm_watch()`. | **Same `DesktopControlSurface.disarm_watch` method** as MCP `disarm_watch`. |
| `GET /remote/sales` | `L213` | Companion Sold! session totals, history, and `listing_sold` events via `control.session_sales()`. | **Same `DesktopControlSurface.session_sales` method and JSON shape** as MCP `get_session_sales` (`test_mobile_companion_stage2.py:814-817`). |
| `GET /remote/devices` | `L219` | Lists active registered FCM/APNs push devices (with raw `push_token` omitted). | **HTTP / desktop UI only** (`control.list_devices()`). |
| `POST /remote/devices` | `L223` | Registers or rotates an Android (FCM) or iOS (APNs) companion push token (HTTP 201). | **HTTP companion only** (`control.register_device()`). |
| `DELETE /remote/devices/<device_id>` | `L232` | Revokes Sold! push notifications for `<device_id>`. | **HTTP / desktop UI only** (`control.revoke_device()`). |
| `POST\|GET\|DELETE /mcp` | `L237` | MCP JSON-RPC 2.0 Streamable HTTP endpoint (`register_mcp_routes`). | Is the MCP register route itself. |

---

## 4. Remote Path Verification (Tailscale Serve)

Published setup command (`poe2trade/app/remote_access_help.py:18-19`, `docs/agents.txt:71`, `index.html.j2:648`):

```bash
tailscale serve --bg --https=10000 http://127.0.0.1:5006
```

### Proxy-Path Verification for `/mcp`

1. **Loopback bind + Tailscale Serve proxy (`stash_watch_runtime.py:107`):**
   `make_server("127.0.0.1", port, app, threaded=True)` binds `127.0.0.1:5006` (`threaded=True` prevents concurrent HTTP/MCP calls from blocking behind an active poll). On the desktop PC, `tailscaled` terminates TLS on `https://<machine>.<tailnet>.ts.net:10000` (reachable only by devices authenticated to the same tailnet) and forwards HTTP traffic over local loopback to `127.0.0.1:5006`.
2. **Host checks (`stash_watch_api.py:31`):**
   `create_app()` leaves `SERVER_NAME` and `TRUSTED_HOSTS` unset. Requests arriving from Tailscale Serve with `Host: <machine>.<tailnet>.ts.net:10000` and `X-Forwarded-*` headers route cleanly to `/mcp`.
3. **`Origin` check (`stash_watch_api.py:53-58`):**
   `authenticate()` checks `if origin and urlsplit(origin).netloc != request.host: return ..., 403`.
   - Standard MCP clients and CLI/server agent runners omit `Origin` and pass.
   - Same-origin requests (`Origin: https://<machine>.<tailnet>.ts.net:10000`) match `request.host` (`<machine>.<tailnet>.ts.net:10000`) and pass.
   - Cross-origin browser `fetch()` requests from third-party web origins (e.g. `Origin: https://untrusted.example`) are rejected with `HTTP 403` (intentional CSRF defense; `index.html.j2:702` specifies that the agent's **tool runner** runs on the tailnet).
4. **Extra auth layers / session state:**
   None. Flask performs no client-IP filtering, requires no cookies, and treats `Mcp-Session-Id` as optional (`tools/list` and `tools/call` work directly without a prior `initialize` handshake; `stash_watch_mcp.py:334-346`).
5. **`Content-Type` and `Accept` handling (`stash_watch_mcp.py:357-360, 387-395`):**
   `mcp_endpoint` reads `request.get_data(as_text=True)` and parses via `json.loads()` without enforcing a brittle `Content-Type` check, and supports `Accept: application/json`, `Accept: application/json, text/event-stream`, and `Accept: text/event-stream`.
6. **Body size limit (`stash_watch_api.py:36`):**
   `app.config["MAX_CONTENT_LENGTH"] = 16 * 1024` (16 KiB). All single-call JSON-RPC payloads — including `predict` with full copied PoE2 item text (~0.3–1.5 KiB) — fit well under 16 KiB. One minor edge case exists for >16 KiB JSON-RPC batch arrays: `mcp_endpoint` does not catch `RequestEntityTooLarge`, so Werkzeug returns an HTML `413` page rather than JSON-RPC error JSON (see Gap **G5**).

### External Tailnet Agent Capability Summary

For an external agent on another device in the same tailnet calling `POST https://<machine>.<tailnet>.ts.net:10000/mcp` (with local API switched on and doors enabled):

- **Discover tools (`tools/list`)**: **Yes** with token (`HTTP 200`, 9 tools); **refused** without token (`HTTP 401` `{"error": "A valid Sold! API token is required"}`).
- **Call read tool (`get_status`, `get_session_sales`, `list_watches`, `get_listings`)**: **Yes** with token (`HTTP 200`, `result.isError: false`); **refused** without token (`HTTP 401`).
- **Call write tool (`arm_watch`, `disarm_watch`, `check_watch`, `start_scrape`)**: **Yes** with token (`HTTP 200`, executes using locked desktop parameters and logs to `DesktopControlSurface`); **refused** without token (`HTTP 401`, zero commands executed).

---

## 5. Live-Check Evidence (Local Listener, Tailscale Unchanged)

Without touching or reconfiguring Tailscale on this machine, we started `WatchRuntime` on an ephemeral loopback port (`127.0.0.1:52612`) via `runtime.enable_api(True)` using an isolated temporary `APPDATA` and SQLite store, saved a watch (`AuditExile#1234`, `Forbidden Rites`, `watch_id=e3d5bf48d42e4a05abddbe25ae84297b`), and issued real HTTP `POST` requests with `requests.post` carrying Tailscale Serve reverse-proxy headers:

```text
Host: desktop-pc.tailnet-example.ts.net:10000
X-Forwarded-Proto: https
X-Forwarded-Host: desktop-pc.tailnet-example.ts.net:10000
X-Forwarded-For: 100.64.0.42
Accept: application/json, text/event-stream
```

### Exact Requests Run and Responses Received

1. **`tools/list` WITHOUT token** — `POST http://127.0.0.1:52612/mcp`, body `{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}`:
   - Response: `HTTP 401` (`Content-Type: application/json`)
   - Body: `{"error": "A valid Sold! API token is required"}`

2. **`initialize` WITH `Authorization: Bearer <43-char-token>`** — body `{"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "remote-audit-agent", "version": "1.0.0"}}}`:
   - Response: `HTTP 200` (`Content-Type: application/json`, `Mcp-Session-Id` header present)
   - Body:
     ```json
     {
       "id": 2,
       "jsonrpc": "2.0",
       "result": {
         "capabilities": {"tools": {"listChanged": false}},
         "instructions": "Local StashSage desktop MCP server. Controls Sold! watch sessions, StashScrape runs, and local /predict item pricing.",
         "protocolVersion": "2025-06-18",
         "serverInfo": {"name": "stashsage-desktop", "version": "1.0.3"}
       }
     }
     ```

3. **`tools/list` WITH `Authorization: Bearer <token>`** — body `{"jsonrpc": "2.0", "id": 3, "method": "tools/list"}`:
   - Response: `HTTP 200` (`Content-Type: application/json`)
   - Returned `9` tools in `result.tools`: `["start_scrape", "arm_watch", "disarm_watch", "get_status", "get_session_sales", "predict", "list_watches", "check_watch", "get_listings"]`.

4. **Read call (`tools/call` `get_status`) WITHOUT token** — body `{"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_status", "arguments": {}}}`:
   - Response: `HTTP 401` (`Content-Type: application/json`)
   - Body: `{"error": "A valid Sold! API token is required"}`

5. **Read call (`tools/call` `get_status`) WITH `Authorization: Bearer <token>`** — body `{"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_status", "arguments": {}}}`:
   - Response: `HTTP 200` (`Content-Type: application/json`, `result.isError: false`)
   - `result.structuredContent`:
     ```json
     {
       "categories": ["Boots", "Ring", "Wand"],
       "feature": "Sold!",
       "scrape": {
         "categories": [],
         "completed_categories": 0,
         "error": null,
         "finished_at": null,
         "items": 0,
         "running": false,
         "scored_items": 0,
         "started_at": null,
         "status": "idle",
         "total_categories": 0
       },
       "watch": {
         "armed": false,
         "armed_at": null,
         "checking": false,
         "configured": true,
         "last_complete_at": null,
         "last_pull_at": null,
         "sales_this_session": {"exalted": 0.0, "sold": 0, "unconverted": 0},
         "started_at": null,
         "state": "disarmed",
         "toggle_label": "Turn Sold! on",
         "watch_id": "e3d5bf48d42e4a05abddbe25ae84297b"
       }
     }
     ```

6. **Write calls (`arm_watch`, `start_scrape`) WITHOUT vs WITH token**:
   - `arm_watch` WITHOUT token (`id: 6`) -> `HTTP 401` `{"error": "A valid Sold! API token is required"}`.
   - `arm_watch` WITH token (`id: 7`) -> `HTTP 200`, `result.isError: false`, `structuredContent.watch.armed: true`, `state: "armed"`, `toggle_label: "Turn Sold! off"`.
   - `start_scrape` (`{"categories": ["Ring"]}`) WITH token (`id: 8`) -> `HTTP 200`, `result.isError: false`, `structuredContent.scrape.running: true`, `status: "running"`, `categories: ["Ring"]` (with local `save_dir` path redacted from output).

---

## 6. Documentation Parity & Gap List

### Parity Findings (`docs/agents.txt` & `index.html.j2` vs Implementation)

- **Connection, token, and Tailscale Serve steps match reality:**
  - Loopback default `http://127.0.0.1:5006` (`config_manager.py:58`), Tailscale Serve command `tailscale serve --bg --https=10000 http://127.0.0.1:5006` (`remote_access_help.py:18-19`), shutdown command `tailscale serve --https=10000 off`, and headers `Authorization: Bearer <token>` / `X-API-Key: <token>` (`stash_watch_api.py:40-43`) match `docs/agents.txt:63-80` and `index.html.j2:645-655, 712`.
- **Every documented desktop HTTP route exists:**
  - Every route listed in `index.html.j2:714-721` (`POST /predict`, `POST /predict-gui`, `GET /stash/catalog`, `GET /stash/watches`, `POST /stash/watches`, `PATCH /stash/watches/{id}`, `POST /stash/watches/{id}/start`, `/pause`, `/check`, `GET /stash/runs/{id}`, `GET /stash/watches/{id}/listings` + `?format=csv`, `GET /stash/watches/{id}/events?after=0`) exists and matches `poe2trade/app/stash_watch_api.py:103-165`.
- **Mismatches (exposed tools/endpoints missing or contradicted in docs):**
  - On `origin/main`, **0 of 9** `MCP_TOOLS` and **none** of `POST /mcp` were documented in `docs/agents.txt`, `index.html.j2`, `llms.txt.j2`, or `docs/LOCAL_PREDICTION.md`.
  - Stage 2 Sold! session routes (`/arm`, `/disarm`, `/sales`) and `/remote/*` routes (`POST /remote/scrape`, `GET /remote/status`, `POST /remote/watch/arm`, `POST /remote/watch/disarm`, `GET /remote/sales`, `/remote/devices`) are omitted from `#desktop-api` in `index.html.j2:713-725`.
  - `poe2trade/app/remote_access_ui.py:35` explicitly states *"They do not run StashScrape remotely"*, contradicting MCP `start_scrape` and `POST /remote/scrape`.

### Gap List (Severity + Smallest Fix)

| ID | Severity | Gap & Code/Doc Citation | Smallest Fix |
|---|---|---|---|
| **G1** | **High** *(Fixed in this PR)* | **`docs/agents.txt` lacked `POST /mcp` and all 9 `MCP_TOOLS`.** On `origin/main`, `docs/agents.txt:58-94` mentioned only `POST /predict`, `POST /predict-gui`, and `/stash` routes, omitting `POST /mcp` (`stash_watch_mcp.py:352`) and the 9-tool register (`stash_watch_mcp.py:37-190`). | Add a self-contained `## Desktop MCP tools register` section to `docs/agents.txt` covering `POST https://<machine>.<tailnet>.ts.net:10000/mcp` (and `http://127.0.0.1:5006/mcp`), Bearer/`X-API-Key` auth, door gating, and all 9 tools with one-line descriptions and arguments, ready to lift verbatim into `rheinze08/StashSage`'s `docs/agents.txt`. *(Done in this PR.)* |
| **G2** | **High** | **Website agent guide (`index.html.j2`) omits `POST /mcp` and the 9-tool MCP register.** `index.html.j2:653` and `#setup-agent-guide` / `#desktop-api` (`index.html.j2:700-726`) describe the desktop connection solely as *"a general HTTP connection"* and never mention `POST /mcp` or `tools/list` / `tools/call`. | Document `POST /mcp` (Streamable HTTP JSON-RPC 2.0 with Bearer / `X-API-Key`) and list the 9 MCP tools in `#setup-agent-guide` / `#desktop-api` in `index.html.j2`, then re-render `docs/index.html` via `build_index.bat` (required by `tests/test_render_index.py::test_committed_page_ships_the_current_feature_and_setup_guides`). |
| **G3** | **Medium** | **Website `#desktop-api` (`index.html.j2:713-725`) and `llms.txt.j2:23` omit Stage 2 Sold! and `/remote/*` HTTP endpoints.** Missing routes: `GET /stash/watches/{id}/sales`, `POST /stash/watches/{id}/arm`, `POST /stash/watches/{id}/disarm`, `GET /remote/status`, `POST /remote/scrape`, `POST /remote/watch/arm`, `POST /remote/watch/disarm`, `GET /remote/sales`, and `/remote/devices` (`stash_watch_api.py:150-235`). Also `index.html.j2:725` says *"Full StashScrape runs and prediction history are not exposed to agents"* without noting that scrapes **can** be triggered and polled remotely with locked desktop settings while output files stay local. | Add the Sold! session and `/remote/*` endpoints to `#desktop-api` in `index.html.j2` (and clarify remote StashScrape trigger vs local output files in `index.html.j2:725` and `llms.txt.j2:23`), then run `build_index.bat`. |
| **G4** | **Medium** | **Desktop `Help → Setups` UI copy falsely claims StashScrape cannot run remotely (`poe2trade/app/remote_access_ui.py:35`).** `RemoteAccessSetupView` renders *"They do not run StashScrape remotely"*, directly contradicting `POST /remote/scrape` (`stash_watch_api.py:194`) and MCP `start_scrape` (`stash_watch_mcp.py:39`). In addition, `index.html.j2:646` says *"Open the API section"* without naming `Home → Settings → API` (doors/switch/token) vs `Help → Setups` (Tailscale command & HTTPS link copy). | Update `poe2trade/app/remote_access_ui.py:35` to state that connected clients can start StashScrape with locked desktop settings (without exposing saved run files or overlay history), and name `Home → Settings → API` and `Help → Setups` explicitly in `index.html.j2:646`. |
| **G5** | **Low** | **`POST /mcp` returns Werkzeug HTML `413` on >16 KiB JSON-RPC batch payloads instead of JSON.** `stash_watch_api.py:36` sets `MAX_CONTENT_LENGTH = 16 * 1024`. Unlike `prediction_api.py:114-115` (which catches `RequestEntityTooLarge`), `mcp_endpoint` (`stash_watch_mcp.py:357`) calls `request.get_data(as_text=True)` uncaught. | Add `@app.errorhandler(RequestEntityTooLarge)` in `stash_watch_api.py` (or catch `RequestEntityTooLarge` in `stash_watch_mcp.py:357`) returning JSON / JSON-RPC `-32600` HTTP 413. |
| **G6** | **Low** | **Pre-rename error wording and static `tools/list` when one door is disabled (`poe2trade/app/stash_watch_mcp.py:245, 334`).** When `stash_watch_api_view_enabled` is `False`, MCP returns `"StashWatch view is disabled in Settings → API."` (`stash_watch_mcp.py:245`) rather than `"Sold! is disabled in Settings → API."` (`stash_watch_api.py:68`, `api_settings_ui.py:55`), and `tools/list` still advertises tools belonging to a disabled door (failing at `tools/call` time with `isError: true`). | Update `stash_watch_mcp.py:245` to `"Sold! is disabled in Settings → API."` (with any matching test assertion), and either filter `tools/list` by active doors or keep the documented call-time `isError: true` behavior. |
| **G7** | **Low** | **Desktop listener has no `GET /leagues` route (`poe2trade/app/stash_watch_api.py`).** Hosted `stashsage-serve.fly.dev` provides `GET /leagues` (`docs/agents.txt:41`), whereas desktop `/predict` and MCP `predict` score only against the single league active in Desktop Home (`prediction_api.py:119-135`) and expose trade leagues under `GET /stash/catalog`. | Note in `#desktop-api` (`index.html.j2`) that desktop `/predict` uses the league selected in Desktop Home (omit `league` or match the active set) and does not serve `GET /leagues`. |
