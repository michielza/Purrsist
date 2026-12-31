"""Only deliberately constructed public messages may reach the client."""


class InvalidParams(ValueError):
    """Invalid client input."""


class SessionError(Exception):
    """An operation failed without invalidating the MCP stream."""


class BackendUnavailable(Exception):
    """A platform backend has no implementation yet."""
