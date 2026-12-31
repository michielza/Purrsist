# Purrsist
Interactive, Persistent SSH MCP Server

Purrsist keeps an SSH terminal open across MCP tool calls. An agent can
follow a prompt, page through output, interrupt a command and inspect the
screen without losing its place. It works with MCP clients that support stdio.

Requires Python 3.10+ and the native OpenSSH client. No third-party Python
packages are required. Windows uses ConPTY and the system OpenSSH client.
Linux and macOS use a POSIX PTY. Windows and Linux have been tested.

## Run locally

Clone the repository and run the server from its root. Use `python3` if
that is the name of your Python executable.

```sh
git clone https://github.com/michielza/Purrsist.git
cd Purrsist
python -m purrsist
```

The server waits for MCP requests on stdin. To run the local test suite
instead, use `python -B -m unittest discover -s tests -v`. Tests use local
children and simulated terminals. They never start SSH.

Example for clients supporting a working directory in their MCP configuration.
Replace the path and use the local Python executable name.

```json
{
  "mcpServers": {
    "purrsist": {
      "command": "python",
      "args": ["-m", "purrsist"],
      "cwd": "/absolute/path/to/Purrsist"
    }
  }
}
```

Existing clients can keep using `python -m interactive_ssh_mcp`.

## Agent skill

The optional Purrsist skill lives in [`skills/purrsist/SKILL.md`](skills/purrsist/SKILL.md).
It guides agents through interactive prompts, pagers, screen inspection
and recovery when a command may have been only partially delivered.

## Before connecting

Purrsist uses the SSH configuration and permissions of the account running
the server. It can run commands that change remote systems. Use a dedicated
account with the permissions you intend to grant, verify host keys and
prefer keys or an SSH agent. Tool arguments and terminal output can appear
in client logs. Keep secrets out of prompts and tool calls.

## Protocol

The server accepts one UTF-8 JSON-RPC message per line on stdin. It writes
responses to stdout and diagnostics to stderr. Use a fresh request ID for
each call. Responses can arrive out of order.

Close stdin for normal shutdown and keep draining stdout until the process
exits. Closing only the read end of stdout leaves an idle server and its
sessions running until stdin reaches EOF or the server tries to reply.
A failed response write triggers cleanup and exit status 1. Keeping stdout
open without reading it can still block response delivery. On stdin EOF,
check stderr for cleanup timeouts even when the CLI exits with status 0.

For a quick discovery check, paste this line into the running server.

```json
{"jsonrpc":"2.0","id":1,"method":"tools/list"}
```

The supported subset includes initialize, ping, tools/list and tools/call.
The server advertises MCP protocol version `2025-06-18`. It does not enforce
the initialization sequence. Successful tool results contain JSON as text.

## Tools

| Tool | Inputs | Behavior |
| --- | --- | --- |
| ssh_list | none | Returns session IDs, hosts and states |
| ssh_open | host, optional timeout_ms | Registers a terminal after the reader starts. Verify login from output |
| ssh_write | session_id, text, optional timeout_ms | Sends exact UTF-8 once without adding a newline |
| ssh_read | session_id, optional timeout_ms and mode | Returns data, overflow, timeout or EOF |
| ssh_screen | session_id | Preview the current screen without consuming any output |
| ssh_close | session_id | Interrupts pending I/O and removes the session after cleanup |

Timeouts default to 5000 ms and accept 1 through 120000 ms. A short write
reports its byte count. A failed write can leave delivery uncertain. Inspect
output before retrying input. The server never automatically replays a write.

### Interrupting a command or clearing input

Send control characters separately, without a trailing Enter. The remote
CLI decides what each character does. Check the rendered prompt before
sending another command.

On Junos 22.2R3.15, Ctrl+C (`\u0003`) interrupted a running uptime refresh
but left a Tab-completed command on the input line. Enter would execute it.
With the cursor at the end of that line, Ctrl+U (`\u0015`) cleared it.
If the prompt or line contents are uncertain, close the session.

### Choosing a read mode

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ssh_read","arguments":{"session_id":"SESSION_ID","mode":"rendered","timeout_ms":1000}}}
```

| Mode | Meaning of a data result's `text` |
| --- | --- |
| `raw` (default) | Next decoded UTF-8 chunk with terminal control sequences preserved |
| `clean` | Next plain text chunk, keeping tabs, CR and LF. Redrawn characters can repeat |
| `rendered` | Current visible screen after processing this chunk. Replace the previous snapshot. The `cursor` object gives one-based `row` and `column` |

All three consume the same stream. Switching modes preserves the cursor,
screen and partial escape sequences. Each call waits for new data. A
control-only chunk can produce empty clean text or an unchanged snapshot.
The rendered view includes prior visible output and omits trailing spaces
and empty bottom rows. Use raw or clean to collect scrollback. An overflow
resets screen and parser state, so request a redraw if necessary.

### Inspecting a screen without reading

Use `ssh_screen` to see the latest buffered output during a pending read,
after a timeout, or after EOF until the session is closed.

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ssh_screen","arguments":{"session_id":"SESSION_ID"}}}
```

The result contains `state`, `text` and a one-based `cursor`. It includes
unread output available when the snapshot was taken. If the buffer has
overflowed, the preview starts from a blank screen and reports
`dropped_bytes`. The next read still receives the overflow notice.
An incomplete UTF-8 character stays pending until more bytes arrive or EOF.
A snapshot during a repaint can be blank or incomplete. Check the prompt
before acting on it.

### Rendering limits

The renderer supports vertical scrolling margins, origin mode, line
insertion and deletion, cursor saves, erasure, and alternate screens.
Mode 47 retains the alternate buffer, 1047 clears it on exit and 1049
clears it on entry. A recognized escape can resume parsing after an
unterminated control string. Styling and terminal titles are ignored.

Raw mode returns decoded UTF-8, including terminal controls. Windows
ConPTY can insert startup frames and a title containing a local path.
Use clean or rendered mode when titles should be omitted. Standalone
legacy C1 bytes are invalid UTF-8 and become replacement characters.
Use ESC sequences or UTF-8 encoded controls instead. Screen size and
Unicode width tables vary by platform. Joiners and variation selectors
do not advance the cursor independently. Complex emoji clusters can
still misalign columns. Terminal query replies are unsupported.

## Resource limits

Pass positive integers after `python -m interactive_ssh_mcp`.

| Flag | Default | Effect |
| --- | ---: | --- |
| --sessions | 16 | Includes opening sessions and retained handles |
| --request-bytes | 1048576 | Oversized input is drained through the next newline and rejected once |
| --write-bytes | 262144 | Rejects oversized UTF-8 writes before terminal I/O |
| --buffer-bytes | 1048576 | Maximum queued raw bytes per session |
| --close-ms | 5000 | Caller wait budget for close and shared shutdown budget |

There is no idle expiry. Close sessions explicitly, including after EOF.
When the buffer fills, the reader discards the oldest bytes. The next read
reports `{"status":"overflow","dropped_bytes":N}` before delivering retained
output. Recheck the remote state if output was lost.

## Concurrency and recovery

- One reader drains each terminal in chunks up to 16384 bytes. Incremental
  UTF-8 decoding retains fragments across timeouts. Invalid or incomplete
  final sequences produce U+FFFD. EOF blocks new writes immediately, even
  while the final output remains available to read.
- Each session accepts one pending read and one pending write concurrently.
  Wait for each write response before sending another write. Conflicting
  operations are rejected. Close has reserved worker capacity.
- Send `notifications/cancelled` with the original `params.requestId` to
  cancel a waiting read or pending open. A successfully cancelled request
  gets no reply. Retry a read immediately with a fresh ID. Opening a terminal
  can take time to unwind. If cancellation races with completion, a result
  may still arrive. Use `ssh_list` to check for an unwanted open session.
  Writes and cleanup continue. Cancelling an MCP read does not send Ctrl+C
  to the remote program.
- `read_failed` permits draining queued data before reporting the failure.
  Close the session to release it. A failed or timed-out close leaves a
  retryable handle. Retry close to remove it even if late cleanup finished.
- Shutdown starts cleanup for all registered sessions before waiting.
  A stuck backend can outlive the caller's deadline. Python cannot force
  a blocked worker to release OS resources. The server reports shutdown
  failures on stderr.

## Windows terminal behavior

The factory passes the host as a single argument. Opening confirms the local
process started. Authentication and remote prompts appear in subsequent
reads. ConPTY output includes terminal control sequences. Use a carriage
return (`\r`) for Enter. Terminal size defaults to 120 columns by 30 rows.

The Windows adapter in `windows_terminal.py` connects the lifecycle manager
in `conpty.py` to `win32_conpty.py`. It releases console ownership when the
export is available. Otherwise a watcher initiates console close on child
exit. The reader drains remaining output before reporting EOF.

Console creation uses synchronous system calls. A timeout is checked after
creation returns and cleanup may take additional time. A timed-out write
requests cancellation. The next write is blocked until the previous worker
finishes. Close can terminate the owned child if it outlives the grace period.

Native tests run local Python and command interpreter children on Windows.
They check console input, output isolation, cancellation, EOF and handle
counts. The fallback path is simulated on newer Windows. Older Windows
builds still require separate verification.

## POSIX terminal behavior

Linux and macOS use a nonblocking PTY master. A new session starts a short
isolated Python launcher that attaches the slave as its controlling terminal,
checks the foreground process group and replaces itself with OpenSSH.
It reports setup and exec failures over a private pipe. The SSH argument
list preserves the configured BatchMode, authentication and host key policy.

The initial PTY size is 80 columns by 24 rows. Close wakes blocked I/O,
signals the owned process group and waits for the direct child. A slow
child at natural EOF is reaped separately without forcing termination.
A close timeout retains the descriptors for another cleanup attempt.

From the project root on Linux or macOS, run the local PTY checks with
`python3 -B -m unittest discover -s tests -p "test_posix*.py" -v`.
These use simulated descriptors and local Python children only.

## Verified scope

- Windows and Debian 13.8 with Python 3.13 passed their platform-specific
  suites. Debian exercised a real controlling terminal, tail output, EOF,
  failed program startup and child cleanup.
- A separate live test used the Windows MCP stdio server and native OpenSSH
  to connect to a Debian test VM. It verified shell state across tool calls,
  Ctrl+C during a foreground command, shell exit, EOF and session removal.
- Debian also ran the MCP server against an isolated loopback OpenSSH server
  with public-key authentication and a pinned host key. This verified PTY
  size, shell state, screen inspection, timeout recovery, Ctrl+C and logout.
- macOS PTY behavior remains unverified.

## License

Purrsist is source-available under the
[PolyForm Noncommercial License 1.0.0](LICENSE). Commercial use requires
separate permission.
