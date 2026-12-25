"""Bounded text execution. Console completion is deliberately not a PASS verdict."""

from __future__ import annotations

import asyncio
import codecs
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import asyncssh
import telnetlib3
from pydantic import BaseModel, ConfigDict, Field

from .client import PNetLabClientError, UnknownDispatchError
from .models import CommandResult
from .profiles import resolve_profile, runtime_key

MAX_OUTPUT_BYTES = 4 * 1024 * 1024
PROMPT_WINDOW = 4096
PAGER = "--More--"
ANSI = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
CISCO_TEMPLATES = {"iol", "l2_iol", "l3_iol", "i86bi_linux", "csr1000vng", "vios", "viosl2"}


class ExecutionProfile(BaseModel):
    """Operator-owned mapping, never accepts credentials from a model tool call."""

    model_config = ConfigDict(extra="forbid")
    profile: Literal["cisco", "vpcs", "linux"] | None = None
    console_host: str | None = None
    username: str | None = None
    username_env: str | None = None
    password_env: str | None = None
    enable_password_env: str | None = None
    ssh_host: str | None = None
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_key_file: str | None = None
    ssh_known_hosts: str | None = None
    expected_boot_id: str | None = None
    experiment_interface: str | None = None
    experiment_address: str | None = None
    management_interface: str | None = None
    probe_sudo: bool = False


class ExecutionError(Exception):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def clean_terminal(text: str) -> str:
    text = ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    if "\b" not in text:
        return text
    # IOS erases a pagination marker with a run of backspaces; each one takes back a
    # character of the same line, and does nothing when none is left.
    kept: list[str] = []
    for char in text:
        if char != "\b":
            kept.append(char)
        elif kept and kept[-1] != "\n":
            kept.pop()
    return "".join(kept)


def last_lines(text: str) -> str:
    """The end of ``text``, cut only at a line start so a prompt cannot match mid-line.

    Without a usable line start, or behind a long run of blanks, all of it is returned.
    """
    window = text[-PROMPT_WINDOW:]
    newline = window.find("\n")
    if newline < 0 or len(window.rstrip()) < PROMPT_WINDOW // 2:
        return text
    return window[newline:]


def device_profile(node: dict[str, Any], profile: ExecutionProfile) -> str:
    if profile.profile:
        return profile.profile
    template = str(node.get("template", ""))
    if template in CISCO_TEMPLATES or template.startswith("i86bi_linux"):
        return "cisco"
    if template == "vpcs" or node.get("type") == "vpcs":
        return "vpcs"
    if template in {"linux", "docker"}:
        return "linux"
    raise ExecutionError("unsupported", "No text-execution profile for this template")


def console_endpoint(base_url: str, node: dict, profile: ExecutionProfile) -> tuple[str, int]:
    url = urlsplit(str(node.get("url") or ""))
    console = node.get("console") or ("telnet" if node.get("type") in {"iol", "vpcs"} else "")
    if url.scheme != "telnet" and console != "telnet":
        raise ExecutionError("unsupported", "Node does not expose a Telnet console")
    host = profile.console_host or (url.hostname if url.scheme == "telnet" else None)
    host = host or urlsplit(base_url).hostname
    port = url.port if url.scheme == "telnet" else node.get("port")
    if not host or not port or not 1 <= int(port) <= 65535:
        raise ExecutionError("unsupported", "Missing valid console endpoint in node metadata")
    return host, int(port)


async def open_console(host: str, port: int) -> tuple[Any, Any]:
    """Open a Telnet console; an interrupted negotiation must not keep it occupied."""
    clients = []

    def remember(**options: Any) -> telnetlib3.TelnetClient:
        clients.append(telnetlib3.TelnetClient(**options))
        return clients[-1]

    try:
        return await telnetlib3.open_connection(
            host,
            port,
            client_factory=remember,
            encoding="utf8",
            encoding_errors="replace",
            # Decode as UTF-8 even when the console does not negotiate BINARY.
            force_binary=True,
            connect_minwait=0.05,
        )
    except BaseException:
        for client in clients:
            if client.writer is not None:
                client.writer.close()
        raise


class TextExecution:
    def __init__(self, client: Any, result: CommandResult, probe_source: tuple | None = None,
                 whole_line_echo: bool = False):
        self.client = client
        self.result = result
        self.phase = "queue"
        self.received = 0
        self.secrets: list[str] = []
        self.profile = ExecutionProfile()
        self.prompt: re.Pattern | None = None
        self.probe_source = probe_source
        self.whole_line_echo = whole_line_echo
        self.echo_prefix = r"(?:^|\n)"

    def secret(self, name: str | None) -> str | None:
        if name is None:
            return None
        value = os.environ.get(name)
        if value is None:
            raise ExecutionError(
                "authentication_error", f"Credential environment variable missing: {name}"
            )
        if value:
            self.secrets.append(value)
        return value

    def append(self, text: str, channel: str = "raw_output") -> None:
        data = text.encode("utf-8")
        remaining = max(0, MAX_OUTPUT_BYTES - self.received)
        self.received += len(data)
        setattr(
            self.result,
            channel,
            (getattr(self.result, channel) or "") + data[:remaining].decode("utf-8", "ignore"),
        )
        if len(data) > remaining:
            self.result.truncated = True
            raise ExecutionError("output_limit", "Output exceeded 4 MiB; evidence is incomplete")

    def identify(self, node: dict, session_id: Any) -> tuple[str, tuple, dict | None]:
        """Record what the node is and choose its profile; no I/O."""
        r = self.result
        r.node_name = node.get("name")
        r.template = node.get("template")
        r.image = node.get("image") or None
        r.node_session_id = node.get("session")
        r.session_id = session_id
        self.profile = ExecutionProfile.model_validate(
            resolve_profile(self.client.execution_profiles, r.lab_path, r.node_id, node)
        )
        if self.profile.username_env:
            self.profile.username = os.environ.get(self.profile.username_env)
        key = runtime_key(self.client, r.lab_path, r.node_id, node)
        binding = self.client.runtime_bindings.get(key)
        if binding:
            self.profile = self.profile.model_copy(update=binding)
        return device_profile(node, self.profile), key, binding

    @staticmethod
    def require_running(node: dict) -> None:
        if int(node.get("status", 0)) != 2:
            raise ExecutionError("connection_error", "Node is not running")

    async def run(self, required_profile: str | None = None) -> None:
        async with self.client.operation():
            self.phase = "discovery"
            r = self.result
            node = await self.client.get_node(r.lab_path, r.node_id)
            session_id = (await self.client.get_session_info()).get("lab")
            family, key, binding = self.identify(node, session_id)
            if self.probe_source:
                interface, _address, _kind = self.probe_source
                if interface == self.profile.management_interface:
                    raise ExecutionError(
                        "invalid_request", "Management interface cannot source probes"
                    )
                if (
                    self.profile.experiment_interface
                    and interface != self.profile.experiment_interface
                ):
                    raise ExecutionError(
                        "invalid_request", "Source differs from experiment interface"
                    )
            if required_profile and family != required_profile:
                raise ExecutionError(
                    "unsupported", f"This operation requires the {required_profile} profile"
                )
            chosen = "ssh" if family == "linux" else "telnet"
            if r.transport not in {"auto", chosen}:
                raise ExecutionError("unsupported", f"The {family} profile requires {chosen}")
            r.transport = chosen
            if hasattr(self.client, "_assert_mutation_clear"):
                self.client._assert_mutation_clear()
            self.require_running(node)
            if chosen == "ssh":
                try:
                    await self.ssh()
                except BaseException:
                    if binding:
                        self.client.runtime_bindings.pop(key, None)
                    raise
            else:
                await self.telnet(node, family)

    async def telnet(self, node: dict, family: str) -> None:
        reader, writer = await self.connect(node)
        try:
            await self.prepare_console(reader, writer, family)
            is_read_only = bool(
                re.match(r"^(?:show|ping|traceroute|trace)\b", self.result.command.strip(), re.I)
                and not any(ch in self.result.command for ch in (";", "&", "|", ">", "<"))
            )
            if not is_read_only and hasattr(self.client, "_run_console_mutation"):
                await self.client._run_console_mutation(
                    self.result.node_id, [self.result.command],
                    lambda: self.send(reader, writer),
                )
            else:
                await self.send(reader, writer)
            self.complete()
        finally:
            writer.close()

    async def connect(self, node: dict) -> tuple[Any, Any]:
        host, port = console_endpoint(self.client.base_url, node, self.profile)
        self.result.endpoint = f"{host}:{port}"
        self.phase = "connect"
        return await open_console(host, port)

    async def prepare_console(self, reader: Any, writer: Any, family: str) -> None:
        """Reach a known exec prompt with pagination off."""
        self.phase = "login"
        writer.write("\r\n")
        initial = await self.read_prompt(reader, writer, login=True)
        last = clean_terminal(initial).rstrip().split("\n")[-1].strip()
        if family == "cisco" and not re.fullmatch(r"[\w.:/-]+(?:\([^\r\n]*\))?[>#]", last):
            raise ExecutionError("unsupported", "Unrecognized Cisco prompt")
        if family == "vpcs" and not re.fullmatch(r"[\w.-]+(?:\[\d+\])?>", last):
            raise ExecutionError("unsupported", "Unrecognized VPCS prompt")
        if family == "cisco" and "(" in last:
            raise ExecutionError(
                "unsupported", "Console is in configuration mode; return it to exec mode first"
            )
        stem = last[:-1]
        prompt = re.escape(stem) + "[>#]"
        self.prompt = re.compile(rf"(?:^|\n){prompt}\s*\Z")
        self.echo_prefix = rf"(?:^|\n)(?:{prompt} *)?"
        if family == "cisco" and last.endswith(">"):
            writer.write("enable\r\n")
            enabled = await self.read_prompt(reader, writer, enable=True)
            if not clean_terminal(enabled).rstrip().endswith("#"):
                raise ExecutionError(
                    "authentication_error", "Privileged exec prompt was not obtained"
                )
        if family == "cisco":
            # Disable IOS pagination before collecting evidence. A --More--
            # page is not a complete running-config or show command.
            writer.write("terminal length 0\r\n")
            await writer.drain()
            setup = await self.read_prompt(reader, writer)
            if re.search(
                r"(?m)^% (?:Invalid input|Incomplete command|Ambiguous command)",
                clean_terminal(setup),
            ):
                raise ExecutionError("unsupported", "Could not disable console pagination")

    async def send(self, reader: Any, writer: Any) -> None:
        self.phase = "command"
        # Conservative: from this point delivery is possible, even if drain fails.
        self.result.command_sent = True
        writer.write(self.result.command + "\r\n")
        await writer.drain()
        await self.read_prompt(reader, writer, capture=True)

    def complete(self) -> None:
        self.result.status = "completed"
        self.result.completion_verified = True
        self.result.completion_method = "command_echo_and_prompt"

    async def read_prompt(
        self, reader: Any, writer: Any, *, login=False, enable=False, capture=False
    ) -> str:
        buf = ""
        handled_pager = -1
        supplied_user = supplied_password = False
        pending = ""
        echoed = not capture
        # On a reused session, earlier text may mention this command; its echo is a line.
        whole_line = re.compile(self.echo_prefix + re.escape(self.result.command) + r"[ \t]*\n")
        generic = re.compile(r"(?:^|\n)[\w.:/-]+(?:\([^\r\n]*\)|\[\d+\])?[>#]\s*\Z")
        while True:
            chunk = pending or await reader.read(4096)
            pending = ""
            if not chunk:
                raise ExecutionError("connection_error", "Console disconnected before completion")
            buf += chunk
            if capture:
                self.append(chunk)
            elif len(buf.encode("utf-8")) > MAX_OUTPUT_BYTES:
                raise ExecutionError("output_limit", "Console preamble exceeded 4 MiB")
            # Once the echoed line has ended nothing can erase it, so from there on
            # only the end of the output decides completion.
            text = clean_terminal(last_lines(buf) if capture and echoed else buf)
            if echoed:
                echo = True
            elif self.whole_line_echo:
                echo = echoed = bool(whole_line.search(text))
            else:
                echo_end = text.find(self.result.command)
                echo = echo_end >= 0
                echoed = echo and "\n" in text[echo_end:]
            if login and "Would you like to enter the initial configuration dialog?" in text:
                raise ExecutionError(
                    "unsupported",
                    "Cisco initial configuration dialog is open; answer no on console",
                )
            if login and re.search(r"(?:login|username):\s*\Z", text, re.I):
                if supplied_user or not self.profile.username:
                    raise ExecutionError(
                        "authentication_error", "Console username required or rejected"
                    )
                writer.write(self.profile.username + "\r\n")
                supplied_user = True
                continue
            if re.search(r"password:\s*\Z", text, re.I):
                env = self.profile.enable_password_env if enable else self.profile.password_env
                password = self.secret(env)
                if capture or supplied_password or password is None:
                    raise ExecutionError(
                        "authentication_error", "Console credential required or rejected"
                    )
                writer.write(password + "\r\n")
                supplied_password = True
                continue
            # Inspect the raw tail: terminal backspaces may erase the pager in cleaned text.
            pager = buf.rfind(PAGER, max(0, len(buf) - PROMPT_WINDOW)) if capture else -1
            if pager > handled_pager and not clean_terminal(buf[pager + len(PAGER) :]).strip():
                writer.write(" ")
                handled_pager = pager
            match = (self.prompt or generic).search(text)
            if match and echo:
                # A candidate prompt must remain the last received text. Silence alone
                # never completes a command; both echo and the synchronized prompt do.
                try:
                    # Not wait_for: on Python 3.11 it can swallow the caller's deadline.
                    async with asyncio.timeout(0.15):
                        extra = await reader.read(4096)
                except asyncio.TimeoutError:
                    return buf
                if not extra:
                    raise ExecutionError("connection_error", "Console closed at candidate prompt")
                pending = extra

    async def ssh(self) -> None:
        p, r = self.profile, self.result
        if not p.ssh_host or not p.username:
            raise ExecutionError("unsupported", "Linux requires a configured SSH host and username")
        password = self.secret(p.password_env)
        options: dict[str, Any] = {
            "username": p.username,
            "password": password,
            "client_keys": [p.ssh_key_file] if p.ssh_key_file else [],
            "config": None,
            "gss_host": None,
            "agent_path": None,
        }
        if p.ssh_known_hosts:
            options["known_hosts"] = p.ssh_known_hosts
        r.endpoint = f"{p.ssh_host}:{p.ssh_port}"
        self.phase = "connect"
        try:
            async with asyncssh.connect(p.ssh_host, p.ssh_port, **options) as connection:
                if p.expected_boot_id:
                    self.phase = "identity"
                    identity = await connection.run(
                        "cat /proc/sys/kernel/random/boot_id", check=False
                    )
                    if identity.exit_status != 0 or identity.stdout.strip() != p.expected_boot_id:
                        raise ExecutionError(
                            "connection_error",
                            "Guest boot identity changed; run prepare_linux_node again",
                        )
                if self.probe_source:
                    interface, address, _kind = self.probe_source
                    self.phase = "source_validation"
                    family = "-6" if ":" in address else "-4"
                    addresses = await connection.run(f"ip -j {family} addr", check=False)
                    if addresses.exit_status != 0 or not any(
                        row.get("ifname") == interface
                        and any(item.get("local") == address for item in row.get("addr_info", []))
                        for row in json.loads(addresses.stdout)
                    ):
                        raise ExecutionError(
                            "invalid_request",
                            "Source address is not assigned to experiment interface",
                        )
                self.phase = "command"
                sudo_probe = (self.probe_source
                              and self.probe_source[2] in {"tcp", "traceroute"}
                              and p.probe_sudo)
                if sudo_probe:
                    r.command = "sudo -S -p '' -- " + r.command
                r.stdout = r.stderr = ""
                r.command_sent = True
                async with connection.create_process(r.command, encoding=None) as process:
                    if sudo_probe:
                        if password:
                            process.stdin.write((password + "\n").encode())
                        process.stdin.write_eof()

                    async def pump(stream: Any, channel: str) -> None:
                        decoder = codecs.getincrementaldecoder("utf-8")("replace")
                        while data := await stream.read(4096):
                            self.append(decoder.decode(data), channel)
                        self.append(decoder.decode(b"", final=True), channel)

                    tasks = [
                        asyncio.create_task(pump(process.stdout, "stdout")),
                        asyncio.create_task(pump(process.stderr, "stderr")),
                    ]
                    try:
                        await asyncio.gather(*tasks)
                        await process.wait(check=False)
                        status = process.exit_status
                        r.exit_code = status if status is not None and status >= 0 else None
                        r.exit_signal = process.exit_signal[0] if process.exit_signal else None
                        r.completion_verified = r.exit_code is not None or r.exit_signal is not None
                        if not r.completion_verified:
                            raise ExecutionError(
                                "connection_error", "SSH closed without exit status or signal"
                            )
                        r.status = "completed"
                        r.completion_method = "ssh_exit_status"
                        r.command_success = r.exit_code == 0 and r.exit_signal is None
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
        except asyncssh.PermissionDenied as exc:
            raise ExecutionError("authentication_error", "SSH authentication rejected") from exc
        except asyncssh.Error as exc:
            raise ExecutionError("connection_error", f"SSH failed: {type(exc).__name__}") from exc

    def finish(self) -> None:
        r = self.result
        if r.transport == "telnet":
            r.output = clean_terminal(r.raw_output).replace(PAGER, "")
            # A slow console may still answer earlier lines; the answer starts after the echo.
            echo = self.prompt and re.search(
                self.echo_prefix + re.escape(r.command) + r"[ \t]*\n", r.output)
            if echo:
                r.output = r.output[echo.end() :]
            lines = r.output.splitlines()
            if lines and lines[0].strip() == r.command:
                lines.pop(0)
            if self.prompt:
                output = "\n".join(lines).rstrip()
                while self.prompt.search(output):
                    output = self.prompt.sub("", output).rstrip()
                r.output = output
            else:
                r.output = "\n".join(lines)
            if re.search(
                r"(?m)^% (?:Invalid input|Incomplete command|Ambiguous command|Error)", r.output
            ):
                r.command_success = False
        elif r.transport == "ssh":
            # stdout and stderr are independent streams: do not invent interleaving.
            r.output = r.stdout or ""
            r.raw_output = r.stdout or ""
        for field in ("raw_output", "output", "stdout", "stderr", "error", "command"):
            value = getattr(r, field)
            if value:
                for secret in self.secrets:
                    value = value.replace(secret, "[REDACTED]")
                setattr(r, field, value)


def new_result(client: Any, lab_path: str, node_id: int, command: str,
               timeout_seconds: float, transport: str = "auto") -> CommandResult:
    return CommandResult(
        execution_id=str(uuid.uuid4()),
        lab_path=client._normalize_lab_path(lab_path),
        node_id=node_id,
        command=command,
        transport=transport,
        started_at=datetime.now(timezone.utc).isoformat(),
        timeout_seconds=timeout_seconds,
    )


def record_failure(runner: TextExecution, exc: BaseException) -> None:
    """Describe a failure in the evidence without leaking what an API error may contain."""
    result = runner.result
    if isinstance(exc, asyncio.TimeoutError):
        result.status = "timeout"
        result.timed_out = True
        result.timeout_phase = runner.phase
        result.error = "Deadline exceeded; command may still be running if it was sent"
    elif isinstance(exc, ExecutionError):
        result.status = exc.status
        result.error = str(exc)
    elif isinstance(exc, asyncio.CancelledError):
        result.status = "cancelled"
        result.error = "Caller cancelled; remote command termination is not guaranteed"
    elif isinstance(exc, UnknownDispatchError):
        result.status = "connection_error"
        result.error = str(exc)
    elif isinstance(exc, PNetLabClientError):
        if exc.code == 403 or "do not have permission" in exc.message.lower():
            result.status = "permission_denied"
            result.error = "PNETLab denied this account access to the requested resource"
        elif exc.code in {401, 412} or "90001" in exc.message:
            result.status = "authentication_error"
            result.error = "PNETLab authentication failed"
        else:
            result.status = "connection_error"
            result.error = f"PNETLab request failed (code {exc.code})"
    elif isinstance(exc, (OSError, ValueError)):
        result.status = "connection_error" if isinstance(exc, OSError) else "invalid_request"
        result.error = f"Execution configuration or connection failed ({type(exc).__name__})"
    else:
        # API errors can contain cookies or response bodies; never log those here.
        result.status = "internal_error"
        result.error = f"Execution failed ({type(exc).__name__})"


def persist(client: Any, result: CommandResult, started: float) -> None:
    result.finished_at = datetime.now(timezone.utc).isoformat()
    result.duration_ms = round((time.monotonic() - started) * 1000, 3)
    if client.execution_log_dir:
        try:
            directory = Path(client.execution_log_dir)
            directory.mkdir(parents=True, exist_ok=True)
            result.log_path = str((directory / f"{result.execution_id}.json").resolve())
            with open(result.log_path, "x", encoding="utf-8") as handle:
                handle.write(result.model_dump_json(indent=2))
        except OSError as exc:
            result.log_path = None
            result.log_error = f"Evidence could not be persisted ({type(exc).__name__})"


async def execute(
    client: Any,
    lab_path: str,
    node_id: int,
    command: str,
    timeout_seconds: float = 30,
    transport: str = "auto",
    required_profile: str | None = None,
    probe_source: tuple | None = None,
) -> CommandResult:
    start = time.monotonic()
    result = new_result(client, lab_path, node_id, command, timeout_seconds, transport)
    runner = TextExecution(client, result, probe_source)
    try:
        if (
            not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 600
            or node_id < 1
            or not command.strip()
            or len(command) > 8192
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in command)
            or transport not in {"auto", "telnet", "ssh"}
        ):
            raise ExecutionError(
                "invalid_request", "Use one nonempty command, node_id > 0, and timeout in (0, 600]"
            )
        await asyncio.wait_for(runner.run(required_profile), timeout_seconds)
    except asyncio.TimeoutError as exc:
        if hasattr(client, "_assert_mutation_clear"):
            client._assert_mutation_clear()
        record_failure(runner, exc)
    except UnknownDispatchError:
        raise
    except asyncio.CancelledError as exc:
        record_failure(runner, exc)
        raise
    except Exception as exc:
        record_failure(runner, exc)
    finally:
        runner.finish()
        persist(client, result, start)
    return result
