"""Desktop MCP facade over StashSage's shared local control surface.

Served directly alongside the HTTP routes on the same opt-in loopback listener,
under the same access token and Tailscale Serve reach. Distinct from the hosted
StashSage_Serve pricing MCP: this server runs inside the user's desktop app and
drives Sold! watch sessions, StashScrape runs, and local /predict scoring.
"""
from __future__ import annotations

import json
import secrets
from typing import Mapping

from flask import Response, jsonify, request

from poe2trade import __version__
from poe2trade.app import prediction_api
from poe2trade.app.stash_watch import WatchConflict


SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

_TOOL_ALIASES = {
    "start-scrape": "start_scrape",
    "arm-watch": "arm_watch",
    "disarm-watch": "disarm_watch",
    "watch-status": "get_status",
    "get-status": "get_status",
    "status": "get_status",
    "session-sales": "get_session_sales",
    "get-session-sales": "get_session_sales",
    "list-watches": "list_watches",
    "check-watch": "check_watch",
    "get-listings": "get_listings",
}

MCP_TOOLS = (
    {
        "name": "start_scrape",
        "description": (
            "Start a StashScrape on the desktop using locked desktop settings "
            "(username, listing type, wait between searches, save folder) for "
            "the selected categories."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "categories": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "StashScrape category names to include.",
                }
            },
            "required": ["categories"],
            "additionalProperties": False,
        },
    },
    {
        "name": "arm_watch",
        "description": "Arm the Sold! watch session on the desktop and begin baseline/sale detection.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {
                    "type": "string",
                    "description": "Optional saved watch ID; defaults to the active desktop watch.",
                },
                "listing_type": {
                    "type": "string",
                    "enum": ["merchant", "all"],
                    "description": "Optional listing scope for the session: merchant or all (public).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "disarm_watch",
        "description": "Disarm the active Sold! watch session on the desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {
                    "type": "string",
                    "description": "Optional saved watch ID; defaults to the active desktop watch.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_status",
        "description": (
            "Get current Sold! watch session status, StashScrape status, sales "
            "this session, last pull time, and available categories."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {
                    "type": "string",
                    "description": "Optional saved watch ID; defaults to the active desktop watch.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_session_sales",
        "description": "Get Sold! session totals, session history, and confirmed listing_sold events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {
                    "type": "string",
                    "description": "Optional saved watch ID; defaults to the active desktop watch.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "predict",
        "description": (
            "Price a copied rare Path of Exile 2 item using the desktop's "
            "active model set (same surface as local POST /predict)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_text": {
                    "type": "string",
                    "description": "Copied Path of Exile 2 item text.",
                },
                "league": {
                    "type": "string",
                    "description": "Optional league ID/label matching the desktop's active league.",
                },
            },
            "required": ["item_text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_watches",
        "description": "List saved StashWatch configurations on the desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "check_watch",
        "description": "Trigger an immediate StashWatch poll on the desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {
                    "type": "string",
                    "description": "Optional saved watch ID; defaults to the active desktop watch.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_listings",
        "description": "Get currently visible listings from the desktop StashWatch store.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {
                    "type": "string",
                    "description": "Optional saved watch ID; defaults to the active desktop watch.",
                }
            },
            "additionalProperties": False,
        },
    },
)

_KNOWN_TOOLS = {tool["name"] for tool in MCP_TOOLS}


def _jsonrpc_result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id, code: int, message: str, data=None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _tool_response(payload: dict, *, is_error: bool = False) -> dict:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "structuredContent": payload,
        "isError": is_error,
    }


def _invoke_local_predict(flask_app, config: dict, control, arguments: Mapping[str, object]) -> tuple[dict, bool]:
    extra = set(arguments.keys()) - {"item_text", "league"}
    if extra:
        names = ", ".join(sorted(str(k) for k in extra))
        return {"error": f"Unexpected predict fields: {names}"}, True
    if not config.get("stash_watch_api_pricing_enabled", True):
        with flask_app.test_request_context("/predict", method="POST", json={}):
            resp, status = prediction_api.error(
                "forbidden",
                "Item pricing is disabled in Settings → API.",
                403,
                include_request_id=False,
            )
            return resp.get_json(), status >= 400
    body = {"item_text": arguments.get("item_text")}
    if "league" in arguments and arguments["league"] is not None:
        body["league"] = arguments["league"]
    control._record_command("predict", source="mcp", has_league="league" in body)
    req_id = request.headers.get("X-Request-Id")
    headers = {"X-Request-Id": req_id} if req_id else {}
    with flask_app.test_request_context("/predict", method="POST", json=body, headers=headers):
        outcome = prediction_api.predict()
        if isinstance(outcome, tuple):
            resp, status = outcome
        else:
            resp, status = outcome, outcome.status_code
        return resp.get_json(), status >= 400


def _call_tool(flask_app, config: dict, control, raw_name: str, arguments: Mapping[str, object]) -> dict:
    name = _TOOL_ALIASES.get(raw_name, raw_name)
    if name == "predict":
        payload, is_error = _invoke_local_predict(flask_app, config, control, arguments)
        return _tool_response(payload, is_error=is_error)

    if not config.get("stash_watch_api_view_enabled", True):
        return _tool_response({"error": "StashWatch view is disabled in Settings → API."}, is_error=True)

    try:
        if name == "start_scrape":
            return _tool_response({"scrape": control.start_scrape(arguments, source="mcp")})
        if name == "arm_watch":
            watch_id = arguments.get("watch_id")
            extra = {k: v for k, v in arguments.items() if k != "watch_id"}
            return _tool_response({"watch": control.arm_watch(watch_id=watch_id, payload=extra, source="mcp")})
        if name == "disarm_watch":
            watch_id = arguments.get("watch_id")
            extra = {k: v for k, v in arguments.items() if k != "watch_id"}
            return _tool_response({"watch": control.disarm_watch(watch_id=watch_id, payload=extra, source="mcp")})
        if name == "get_status":
            control._reject_extra_fields(arguments, {"watch_id"}, "Unexpected status arguments")
            return _tool_response(control.status(watch_id=arguments.get("watch_id")))
        if name == "get_session_sales":
            control._reject_extra_fields(arguments, {"watch_id"}, "Unexpected session sales arguments")
            return _tool_response(control.session_sales(watch_id=arguments.get("watch_id")))
        if name == "list_watches":
            control._reject_extra_fields(arguments, set(), "list_watches takes no arguments")
            watches = control.manager.store.watches() if control.manager is not None else []
            return _tool_response({"watches": watches})
        if name == "check_watch":
            control._reject_extra_fields(arguments, {"watch_id"}, "Unexpected check_watch arguments")
            target = control._resolve_watch_id(arguments.get("watch_id"), create_if_missing=False)
            if target is None:
                raise ValueError("Create a watch on the desktop first")
            control._record_command("check_watch", source="mcp", watch_id=target)
            return _tool_response({"run": control.manager.check_now(target)})
        if name == "get_listings":
            control._reject_extra_fields(arguments, {"watch_id"}, "Unexpected get_listings arguments")
            target = control._resolve_watch_id(arguments.get("watch_id"), create_if_missing=False)
            if target is None:
                raise ValueError("Create a watch on the desktop first")
            return _tool_response({"listings": control.manager.store.listings(target)})
    except (ValueError, KeyError, WatchConflict) as exc:
        return _tool_response({"error": str(exc)}, is_error=True)

    raise KeyError(raw_name)


def _handle_message(flask_app, config: dict, control, msg) -> tuple[dict | None, str | None]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        return _jsonrpc_error(msg_id, -32600, "Invalid JSON-RPC 2.0 request"), None

    method = msg.get("method")
    has_id = "id" in msg
    msg_id = msg.get("id")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(msg_id, -32600, "Missing JSON-RPC method"), None

    params = msg.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        if not has_id:
            return None, None
        return _jsonrpc_error(msg_id, -32602, "params must be an object"), None

    # JSON-RPC notifications carry no id and produce no response object.
    if not has_id:
        return None, None

    if method == "initialize":
        requested = str(params.get("protocolVersion") or "").strip()
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        session_id = request.headers.get("Mcp-Session-Id") or secrets.token_urlsafe(24)
        return (
            _jsonrpc_result(
                msg_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "stashsage-desktop", "version": __version__},
                    "instructions": (
                        "Local StashSage desktop MCP server. Controls Sold! watch "
                        "sessions, StashScrape runs, and local /predict item pricing."
                    ),
                },
            ),
            session_id,
        )

    if method == "ping":
        return _jsonrpc_result(msg_id, {}), None

    if method == "tools/list":
        return _jsonrpc_result(msg_id, {"tools": list(MCP_TOOLS)}), None

    if method == "tools/call":
        raw_name = params.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return _jsonrpc_error(msg_id, -32602, "Tool name is required"), None
        canonical = _TOOL_ALIASES.get(raw_name.strip(), raw_name.strip())
        if canonical not in _KNOWN_TOOLS:
            return _jsonrpc_error(msg_id, -32602, f"Unknown tool: {raw_name}"), None
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(msg_id, -32602, "Tool arguments must be an object"), None
        return _jsonrpc_result(msg_id, _call_tool(flask_app, config, control, canonical, arguments)), None

    return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}"), None


def register_mcp_routes(flask_app, config: dict, control) -> None:
    @flask_app.route("/mcp", methods=["POST", "GET", "DELETE"])
    def mcp_endpoint():
        if request.method in ("GET", "DELETE"):
            return Response("", status=405, headers={"Allow": "POST"})

        raw = request.get_data(as_text=True)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            return jsonify(_jsonrpc_error(None, -32700, "Parse error")), 400

        if isinstance(body, list):
            if not body:
                return jsonify(_jsonrpc_error(None, -32600, "Empty batch")), 400
            responses = []
            session_id = None
            for entry in body:
                resp_obj, new_sid = _handle_message(flask_app, config, control, entry)
                if new_sid:
                    session_id = new_sid
                if resp_obj is not None:
                    responses.append(resp_obj)
            if not responses:
                return Response("", status=202)
            payload_out = responses
        else:
            resp_obj, session_id = _handle_message(flask_app, config, control, body)
            if resp_obj is None:
                return Response("", status=202)
            payload_out = resp_obj

        headers = {}
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        elif request.headers.get("Mcp-Session-Id"):
            headers["Mcp-Session-Id"] = request.headers["Mcp-Session-Id"]

        accept = (request.headers.get("Accept") or "").lower()
        if "text/event-stream" in accept and "application/json" not in accept:
            sse = f"event: message\ndata: {json.dumps(payload_out, ensure_ascii=False)}\n\n"
            return Response(sse, status=200, mimetype="text/event-stream", headers=headers)

        response = jsonify(payload_out)
        for key, val in headers.items():
            response.headers[key] = val
        return response
