"""Tool definitions and argument checks shared by all platforms."""

import json

from .config import DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS
from .errors import InvalidParams, SessionError
from .render import OUTPUT_MODES
from .sessions import SessionManager


HOST = {"type": "string", "minLength": 1, "description": "OpenSSH host or alias."}
SESSION = {"type": "string", "minLength": 1, "description": "ID returned by ssh_open."}
TEXT = {"type": "string", "minLength": 1, "description": "Exact input including any newline."}
MODE = {
    "type": "string",
    "enum": list(OUTPUT_MODES),
    "default": "raw",
    "description": "Raw stream, clean text chunk, or rendered visible screen snapshot.",
}
TIMEOUT = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_TIMEOUT_MS,
    "default": DEFAULT_TIMEOUT_MS,
}


def define_tool(name, description, fields, required):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": fields,
            "required": required,
            "additionalProperties": False,
        },
    }


TOOLS = [
    define_tool("ssh_open", "Start a terminal. Verify login by reading output.",
                {"host": HOST, "timeout_ms": TIMEOUT}, ["host"]),
    define_tool("ssh_list", "List this server's sessions.", {}, []),
    define_tool("ssh_write", "Send exact input without adding a newline.",
                {"session_id": SESSION, "text": TEXT, "timeout_ms": TIMEOUT}, ["session_id", "text"]),
    define_tool("ssh_read", "Read data, overflow count, timeout or EOF.",
                {"session_id": SESSION, "timeout_ms": TIMEOUT, "mode": MODE}, ["session_id"]),
    define_tool("ssh_screen", "Preview the current screen without consuming output.",
                {"session_id": SESSION}, ["session_id"]),
    define_tool("ssh_close", "Release a terminal.", {"session_id": SESSION}, ["session_id"]),
]
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


def validate_field(name, value, schema):
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidParams(f"{name} must be one of {schema['enum']}.")
    if schema["type"] == "integer":
        minimum = schema["minimum"]
        maximum = schema["maximum"]
        if type(value) is not int or not minimum <= value <= maximum:
            raise InvalidParams(f"{name} must be an integer from {minimum} to {maximum}.")
        return

    if not isinstance(value, str) or not value:
        raise InvalidParams(f"{name} must be a non-empty string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidParams(f"{name} must be valid UTF-8 text.") from error
    if name not in ("host", "session_id"):
        return
    if not value.isprintable() or any(char.isspace() for char in value):
        raise InvalidParams(f"{name} cannot contain whitespace or control characters.")
    if name == "host" and value.startswith("-"):
        raise InvalidParams("host cannot be an SSH option.")


def validate_arguments(name, arguments):
    if not isinstance(name, str) or name not in SCHEMAS:
        raise InvalidParams("Unknown or missing SSH tool name.")
    if not isinstance(arguments, dict):
        raise InvalidParams(f"{name} expects an arguments object.")

    fields = SCHEMAS[name]["properties"]
    for field in SCHEMAS[name]["required"]:
        if field not in arguments:
            raise InvalidParams(f"{name} requires {field}.")
    if arguments.keys() - fields.keys():
        raise InvalidParams(f"{name} accepts only these fields: {list(fields)}")

    for field, schema in fields.items():
        value = arguments.get(field, schema.get("default"))
        validate_field(field, value, schema)


def tool_result(message, failed=False):
    return {"content": [{"type": "text", "text": message}], "isError": failed}


def run_tool(sessions: SessionManager, name, arguments, cancel):
    timeout_ms = arguments.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if name == "ssh_list":
        return sessions.list_sessions()
    if name == "ssh_open":
        return sessions.open(arguments["host"], timeout_ms, cancel)

    session_id = arguments["session_id"]
    if name == "ssh_read":
        return sessions.read(session_id, timeout_ms, cancel, mode=arguments.get("mode", "raw"))
    if name == "ssh_screen":
        return sessions.screen(session_id)
    if name == "ssh_write":
        return sessions.write(session_id, arguments["text"], timeout_ms)
    if name == "ssh_close":
        return sessions.close(session_id)
    raise InvalidParams(f"Unhandled tool {name}.")


def call_tool(sessions: SessionManager, name, arguments, cancel=None):
    validate_arguments(name, arguments)
    try:
        result = run_tool(sessions, name, arguments, cancel)
    except SessionError as error:
        return tool_result(f"{name}: {error}", failed=True)
    return tool_result(json.dumps(result))
