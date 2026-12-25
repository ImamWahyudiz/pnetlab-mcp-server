"""Read-only commands on several consoles at once, one session per node."""

from __future__ import annotations

import asyncio
import math
import re
import time
from contextlib import AsyncExitStack

from .client import PNetLabClientError
from .execution import ExecutionError, TextExecution, new_result, persist, record_failure
from .models import CommandResult

MAX_NODES_AT_ONCE = 10
MAX_COMMANDS = 200

# No shell or IOS metacharacters, except a pipe into a filter that cannot write a file.
_SHOW = re.compile(
    r"sh(?:ow?)?(?: +[^\s|<>;&?$`]+)+"
    r"(?: *\| *(?:i|inc|include|e|exc|exclude|b|beg|begin|s|sec|section|count) +[^|<>;&?$`]+)?",
    re.I,
)
# Some show commands save to a file they are given, and IOS accepts any abbreviation of the
# keyword, so a filesystem such as flash: is refused anywhere. IPv6 has no letter past f.
_SAVES = re.compile(r"\bto-f|[\w-]*[g-z][\w-]*:", re.I)
# Without a target IOS asks for one, and an endless ping keeps the console busy after the
# deadline, so the target is required and every repetition is bounded.
_PROBE = re.compile(
    r"(?:ping|trace(?:route)?)(?: +vrf +[\w.-]+)?(?: +ip(?:v6)?)?"
    r" +(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-f]*:[0-9a-f:]+)"
    r"(?: +(?:(?:repeat|-c|-m) +\d{1,2}|(?:probe|timeout) +\d|-w +\d{1,4}|(?:size|-s) +\d{1,5}"
    r"|ttl +\d{1,2} +\d{1,2}|source +[\w./:-]+|df-bit|numeric))*",
    re.I,
)


def is_read_only(command: str) -> bool:
    if not command.isprintable():
        return False
    if _SHOW.fullmatch(command):
        return not _SAVES.search(command.split("|")[0])
    return bool(_PROBE.fullmatch(command))


async def execute_batch(
    client, lab_path: str, node_ids: list[int], commands: list[str],
    timeout_seconds: float, command_timeout: float | None = None, resume: bool = False,
) -> dict[int, list[CommandResult]]:
    """Run ``commands`` in order on every node; the deadline covers the whole batch.

    A node's session closes after the first command that does not complete: its late
    output could otherwise be taken for the answer to the next one. With ``resume`` the
    remaining commands continue on a new session, which finds the prompt again first.
    """
    path = client._normalize_lab_path(lab_path)
    commands = [command.strip() for command in commands]
    if not node_ids or len(set(node_ids)) != len(node_ids) or min(node_ids) < 1:
        raise ValueError("Provide unique node IDs greater than 0")
    if not commands or len(node_ids) * len(commands) > MAX_COMMANDS:
        raise ValueError(f"Provide 1 to {MAX_COMMANDS} commands counted over all nodes")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    for command in commands:
        if len(command) > 8192 or not is_read_only(command):
            raise ValueError(
                f"Not a read-only show, ping or traceroute: {command[:80]!r}. "
                "Use execute_command or send_console for anything else"
            )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    per_command = command_timeout or timeout_seconds
    checked = -math.inf

    def assert_clear() -> None:
        # Another process may leave an uncertain mutation while this batch runs.
        nonlocal checked
        if time.monotonic() - checked > 1:
            client._assert_mutation_clear()
            checked = time.monotonic()

    async def open_session(runner, results, node, session_id):
        if node is None:
            raise ExecutionError("invalid_request", "Node not found in lab")
        for result in results:
            runner.result = result
            family, _key, _binding = runner.identify(node, session_id)
            result.transport = "ssh" if family == "linux" else "telnet"
        runner.result = results[0]
        if family == "linux":
            raise ExecutionError(
                "unsupported", "run_commands covers Cisco and VPCS; use execute_command for Linux")
        runner.require_running(node)
        assert_clear()
        reader, writer = await runner.connect(node)
        try:
            await runner.prepare_console(reader, writer, family)
        except BaseException:
            writer.close()
            raise
        for result in results:
            result.endpoint = results[0].endpoint
        return reader, writer

    limit = asyncio.Semaphore(MAX_NODES_AT_ONCE)

    async def run_node(node_id: int, node: dict | None, session_id) -> list[CommandResult]:
        results = [new_result(client, path, node_id, command, per_command)
                   for command in commands]
        runner = TextExecution(client, results[0], whole_line_echo=True)
        writer = None
        current = 0
        started = time.monotonic()
        try:
            async with limit:
                for current, result in enumerate(results):
                    started = time.monotonic()
                    try:
                        async with asyncio.timeout_at(min(deadline, loop.time() + per_command)):
                            if writer is None:
                                runner = TextExecution(client, result, whole_line_echo=True)
                                reader, writer = await open_session(
                                    runner, results[current:], node, session_id)
                            else:
                                assert_clear()
                            runner.result = result
                            runner.received = 0
                            await runner.send(reader, writer)
                        runner.complete()
                    except (ExecutionError, OSError) as exc:  # OSError includes TimeoutError
                        if not resume or loop.time() >= deadline:
                            raise
                        runner.result = result
                        record_failure(runner, exc)
                        if writer is not None:
                            writer.close()
                            writer = None
                    runner.finish()
                    persist(client, result, started)
            return results
        except BaseException as exc:
            runner.result = results[current]
            record_failure(runner, exc)
            for skipped in results[current + 1:]:
                skipped.status = "cancelled"
                skipped.error = "Not sent: an earlier step on this node did not complete"
            for result in results[current:]:
                runner.result = result
                runner.finish()
                persist(client, result, started)
                started = time.monotonic()
            if not isinstance(exc, Exception):
                raise
            return results
        finally:
            if writer is not None:
                writer.close()

    # Node tasks must not call PNETLab: this task holds the session until all are done.
    async with AsyncExitStack() as held:
        try:
            async with asyncio.timeout_at(deadline):
                await held.enter_async_context(client.operation())
                assert_clear()
                nodes = (await client.get_topology(path))["nodes"]
                session_id = (await client.get_session_info()).get("lab")
        except TimeoutError:
            raise PNetLabClientError("Deadline exceeded before any command was sent") from None
        # return_exceptions: the session is released only after every node has stopped.
        gathered = await asyncio.gather(
            *(run_node(node_id, nodes.get(str(node_id)), session_id) for node_id in node_ids),
            return_exceptions=True)
    for outcome in gathered:
        if isinstance(outcome, BaseException):
            raise outcome
    return dict(zip(node_ids, gathered, strict=True))


def answered(result: CommandResult) -> bool:
    return (result.status == "completed" and result.completion_verified
            and not result.truncated and result.command_success is not False)


async def run_commands(client, lab_path: str, node_ids: list[int], commands: list[str],
                       timeout_seconds: float = 60) -> dict:
    """The batch as a caller reads it: cleaned text here, raw evidence at ``log_path``."""
    if not 0 < timeout_seconds <= 600:
        raise ValueError("timeout_seconds must be in (0, 600]")
    started = time.monotonic()
    batch = await execute_batch(client, lab_path, node_ids, commands, timeout_seconds)

    def brief(result: CommandResult) -> dict:
        row = result.model_dump(include={
            "command", "status", "command_sent", "completion_verified", "output", "log_path"})
        if result.log_path is None:
            row.update(raw_output=result.raw_output, log_error=result.log_error)
        if result.error:
            row["error"] = result.error
        if result.truncated:
            row["truncated"] = True
        if result.command_success is not None:
            row["command_success"] = result.command_success
        return row

    return {
        "lab_path": client._normalize_lab_path(lab_path),
        "status": "completed" if all(answered(r) for rows in batch.values() for r in rows)
        else "partial",
        "duration_ms": round((time.monotonic() - started) * 1000, 3),
        "nodes": {str(node_id): {"name": rows[0].node_name, "results": [brief(r) for r in rows]}
                  for node_id, rows in batch.items()},
    }
