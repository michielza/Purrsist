"""JSON-RPC framing and error classification."""

import json
import sys

from . import VERSION
from .errors import InvalidParams
from .tools import TOOLS, call_tool

PROTOCOL_VERSION = "2025-06-18"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_BUSY = -32000


def error_response(request_id, code, message):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def reject_constant(value):
    raise ValueError("Non-finite JSON number.")


def parse(line):
    try:
        request = json.loads(line.decode("utf-8"), parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return None, error_response(None, PARSE_ERROR, "Invalid UTF-8 JSON.")

    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return None, error_response(None, INVALID_REQUEST, "Expected a JSON-RPC 2.0 object.")
    key = request.get("id")
    if "id" in request and type(key) not in (str, int):
        return None, error_response(None, INVALID_REQUEST, "Expected a string or integer id.")
    if not isinstance(request.get("method"), str):
        return None, error_response(key, INVALID_REQUEST, "Expected a method string.")
    return request, None


def dispatch(sessions, method, params, cancel):
    if not isinstance(params, dict):
        raise InvalidParams("Expected a params object.")
    if method == "ping":
        return {}
    if method == "initialize":
        version = params.get("protocolVersion")
        if not isinstance(version, str) or not version:
            raise InvalidParams("initialize requires a protocolVersion string.")
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "purrsist", "version": VERSION},
        }
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return call_tool(sessions, params.get("name"), params.get("arguments", {}), cancel)
    return None  # No supported method returns a null result.


def respond(sessions, request, cancel=None):
    key = request["id"]
    try:
        result = dispatch(sessions, request["method"], request.get("params", {}), cancel)
    except InvalidParams as error:
        return error_response(key, INVALID_PARAMS, str(error))
    except Exception as error:
        message = f"Request failed with {type(error).__name__}."
        print(message, file=sys.stderr)
        return error_response(key, INTERNAL_ERROR, message)
    if result is None:
        return error_response(key, METHOD_NOT_FOUND, "Unknown method.")
    return {"jsonrpc": "2.0", "id": key, "result": result}


def handle_line(sessions, line):
    request, error = parse(line)
    if error or "id" not in request:
        return error
    return respond(sessions, request)
