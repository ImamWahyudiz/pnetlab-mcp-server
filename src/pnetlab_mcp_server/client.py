"""Async HTTP client for PNETLab (a fork of EVE-NG).

PNETLab does **not** expose EVE-NG's path-addressed REST API.  Instead it is
**session-bound**: you log in, "open" exactly one lab (which binds it to the
server-side session), and then every operation targets that open lab through
``/api/labs/session/*`` endpoints.  Lab/folder management lives in the separate
Laravel admin API under ``/store/public/admin/*``.

This client hides that model behind an EVE-NG-shaped interface so the MCP tools
can keep taking a ``lab_path`` argument: every call runs :meth:`_ensure_lab`,
which opens the requested lab (via ``factory/create``) only if it isn't already
the bound session lab.

Hard-won PNETLab gotchas encoded here (all discovered against a live 5.3.x box):

* **Login** first establishes the session and CSRF cookie with ``GET /``, then
  posts to ``/store/public/auth/login/login``. Empty ``captcha`` works only
  when CAPTCHA is disabled for local login on the PNETLab server.
* **Opening a lab** is ``POST /api/labs/session/factory/create {"path": ...}``.
* **IOL interface indices are 0, 16, 32, 48** (portgroup*16), *not* 0/1/2/3.
  ``e0/0``->0, ``e0/1``->16, ``e0/2``->32, ``e0/3``->48.  See
  :func:`iol_interface_index`.
* **Never call ``nodes/edit`` after wiring links** — a partial edit silently
  drops the node's interface bindings.  We therefore create nodes with
  ``config=1`` up front so startup-configs load without a later edit.
* **VPCS ignores injected startup-config** — its IP must be set on the live
  console; pushing a VPCS "config" stores it but the node won't apply it at boot.
* **IOL L2 defaults to VTP server mode**, so VLANs live in ``vlan.dat`` and an
  injected ``vlan N`` line is ignored.  Add ``vtp mode transparent`` to switch
  configs so VLANs persist in the running/startup config.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
import logging
import ssl
import urllib.parse
from contextlib import asynccontextmanager
from functools import wraps
from typing import Any

import httpx

from .guac_screen import GuacScreen, parse_instructions
from .models import CommandResult

logger = logging.getLogger(__name__)

_ENTER_KEYSYM = 65293  # X11 keysym for Return


def _guac_instr(*elements: Any) -> str:
    """Build a Guacamole protocol instruction: ``LEN.VALUE,LEN.VALUE,...;``."""
    return ",".join(f"{len(str(e))}.{e}" for e in elements) + ";"


class PNetLabClientError(Exception):
    """Raised when a PNETLab API call fails."""

    def __init__(self, message: str, code: int = 0, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail


class UnknownDispatchError(PNetLabClientError):
    """A mutation may have reached PNetLab; do not retry without reconciliation."""


# --- IOL interface helpers -------------------------------------------------

def iol_interface_index(port: str | int) -> int:
    """Return the PNETLab interface index for an IOL port.

    IOL groups interfaces in fours and indexes them ``portgroup * 16 + port``,
    so ``Ethernet0/0`` is 0, ``0/1`` is 16, ``0/2`` is 32, ``0/3`` is 48,
    ``1/0`` is 1, ``1/1`` is 17, and so on.

    Accepts an int (returned unchanged), a ``"g/p"`` string like ``"0/1"``, or a
    bare port number string.
    """
    if isinstance(port, int):
        return port
    port = str(port).strip().lower().lstrip("e").lstrip("thernet").strip()
    if "/" in port:
        group, num = port.split("/", 1)
        return int(num) * 16 + int(group)
    return int(port)


def _serialize_operations(cls):
    """Protect whole public operations, including legacy tools and nested calls."""
    def wrap(method):
        @wraps(method)
        async def locked(self, *args, **kwargs):
            async with self.operation():
                return await method(self, *args, **kwargs)
        return locked

    for name, method in list(vars(cls).items()):
        # These own a deadline which must include waiting for the session lock.
        if (not name.startswith("_") and asyncio.iscoroutinefunction(method)
                and name not in {"execute_command", "get_running_config", "probe_host",
                                 "prepare_linux_node", "ensure_linux_ready", "reset_push_boot_node",
                                 "environment_snapshot", "collect_router_evidence",
                                 "reset_trial", "probe_path"}):
            setattr(cls, name, wrap(method))
    return cls


@_serialize_operations
class PNetLabClient:
    """Session-cookie based async client for a PNETLab server.

    Call :meth:`login` before anything else.  The client keeps the httpx
    session (and its cookies) open across calls, and tracks which lab is
    currently bound to the session so it only re-opens when the target changes.
    """

    def __init__(
        self,
        base_url: str = "https://pnetlab.example",
        username: str = "admin",
        password: str = "pnet",
        html_console: int = 1,
        verify_ssl: bool = True,
        timeout: float = 60.0,
        execution_profiles: dict | None = None,
        execution_log_dir: str | None = None,
        management_config: dict | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.html_console = html_console
        self._verify_ssl = verify_ssl
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            verify=verify_ssl,
            timeout=timeout,
            follow_redirects=True,
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self._authenticated = False
        self._current_lab: str | None = None
        self.execution_profiles = execution_profiles or {}
        self.execution_log_dir = execution_log_dir or "artifacts/executions"
        self.management_config = management_config or {}
        self.runtime_bindings: dict = {}
        self.bootstrap_attempts: dict = {}
        self._runtime_session: str | None = None
        # ponytail: one lock per API session; separate accounts/clients if throughput matters.
        self._operation_lock = asyncio.Lock()
        self._operation_owner: asyncio.Task | None = None

    @asynccontextmanager
    async def operation(self):
        task = asyncio.current_task()
        if self._operation_owner is task:
            yield
            return
        async with self._operation_lock:
            self._operation_owner = task
            try:
                yield
            finally:
                self._operation_owner = None

    # --- lifecycle ---------------------------------------------------------

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "PNetLabClient":
        await self.login()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # --- low-level helpers -------------------------------------------------

    @staticmethod
    def _parse(resp: httpx.Response) -> Any:
        """Validate a PNETLab JSON response and return its useful payload.

        PNETLab wraps most responses as ``{"code", "status", "message", ...}``.
        Success codes are 2xx; anything else (including a JSON ``code`` >= 400)
        raises :class:`PNetLabClientError`.
        """
        try:
            body = resp.json()
        except Exception:
            if resp.status_code >= 400:
                raise PNetLabClientError(
                    f"HTTP {resp.status_code}", code=resp.status_code, detail=resp.text[:500]
                )
            return resp.text

        code = body.get("code", resp.status_code) if isinstance(body, dict) else resp.status_code
        status = body.get("status") if isinstance(body, dict) else None
        if int(code) >= 400 or status in {"fail", "unauthorized", "error"}:
            msg = body.get("message", "request failed") if isinstance(body, dict) else "request failed"
            raise PNetLabClientError(str(msg), code=int(code), detail=str(body)[:500])
        # Prefer the data/update payload when present, else the whole body.
        if isinstance(body, dict):
            for key in ("data", "update"):
                if key in body and body[key] not in (None, ""):
                    return body[key]
        return body

    def _assert_mutation_clear(self) -> None:
        """A prior uncertain dispatch quarantines further mutations across restart."""
        folder = Path(self.execution_log_dir) / "dispatch"
        if not folder.exists():
            return
        for intent in folder.glob("*.intent.json"):
            operation_id = intent.name.split(".", 1)[0]
            completed = folder / f"{operation_id}.completed.json"
            unknown = folder / f"{operation_id}.unknown.json"
            try:
                valid_completion = (
                    not unknown.exists() and completed.exists()
                    and (record := json.loads(completed.read_text(encoding="utf-8")))
                    and record.get("operation_id") == operation_id
                    and record.get("state") == "completed"
                )
            except (OSError, ValueError):
                valid_completion = False
            if not valid_completion:
                raise UnknownDispatchError(
                    f"Unresolved mutation {operation_id}; reconcile before any new mutation"
                )

    def _dispatch_event(self, operation_id: str, state: str, details: dict) -> None:
        """Durable metadata only; never persist request bodies or credentials."""
        folder = Path(self.execution_log_dir) / "dispatch"
        folder.mkdir(parents=True, exist_ok=True)
        event = {"operation_id": operation_id, "state": state,
                 "at_utc": datetime.now(timezone.utc).isoformat(), **details}
        path = folder / f"{operation_id}.{state}.json"
        with path.open("xb") as stream:
            stream.write((json.dumps(event, sort_keys=True) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())

    async def _request(self, method: str, path: str, *, retry: bool = True, **kw: Any) -> Any:
        """Read requests may re-authenticate; mutations are single-dispatch only."""
        await self._ensure_auth()
        if method.upper() != "GET":
            self._assert_mutation_clear()
            operation_id = uuid.uuid4().hex
            body_bytes = json.dumps(kw, sort_keys=True, default=str).encode()
            body_hash = hashlib.sha256(body_bytes).hexdigest()
            # A failed intent write is proven pre-dispatch. Any later failure is
            # unknown remote state and must not trigger an automatic replay.
            self._dispatch_event(operation_id, "intent", {
                "method": method.upper(), "path": path, "lab_path": self._current_lab,
                "request_sha256": body_hash})
            try:
                result = self._parse(await self._client.request(method, path, **kw))
                self._dispatch_event(operation_id, "completed", {"response_status": "accepted"})
                return result
            except asyncio.CancelledError:
                self._dispatch_event(operation_id, "unknown", {"reason": "client_cancelled"})
                raise
            except Exception as exc:
                self._dispatch_event(operation_id, "unknown", {"reason": type(exc).__name__})
                raise UnknownDispatchError(
                    f"Mutation outcome unknown; reconcile operation {operation_id} before retry"
                ) from exc
        resp = await self._client.request(method, path, **kw)
        try:
            return self._parse(resp)
        except PNetLabClientError as exc:
            expired = exc.code in (401, 412) or "90001" in f"{exc.message}{exc.detail}"
            if not (expired and retry):
                raise
            logger.info("Session expired; re-authenticating and retrying %s %s", method, path)
            lab = self._current_lab
            self._authenticated = False
            await self.login()
            if lab:
                self._assert_mutation_clear()
                rebound = await self._client.post(
                    "/api/labs/session/factory/create", json={"path": lab}
                )
                self._parse(rebound)
                self._current_lab = lab
            resp = await self._client.request(method, path, **kw)
            return self._parse(resp)

    async def _api_post(self, path: str, json: dict | None = None) -> Any:
        return await self._request("POST", path, json=json or {})

    async def _api_get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    # --- authentication ----------------------------------------------------

    async def login(self) -> None:
        """Authenticate via PNETLab's offline (local) login.

        Initial GET establishes Laravel's session and CSRF cookie before POST.
        On success the session cookie is stored on the httpx client.
        """
        # Always logout first to prevent "user already logged in" session locks
        try:
            await self._client.get("/store/public/auth/login/logout")
        except Exception:
            pass
        await self._client.get("/")
        xsrf = self._client.cookies.get("XSRF-TOKEN")
        if xsrf:
            self._client.headers["X-XSRF-TOKEN"] = urllib.parse.unquote(xsrf)
        resp = await self._client.post(
            "/store/public/auth/login/login",
            json={
                "username": self.username,
                "password": self.password,
                "html": "1" if self.html_console else "0",
                "captcha": "",
            },
        )
        ok = False
        try:
            body = resp.json()
            ok = bool(body.get("result", False)) or body.get("status") == "success"
            msg = body.get("message") or body.get("data") if isinstance(body, dict) else ""
            if not ok:
                logger.warning("Login response not ok: %r (status %r)", body, resp.status_code)
                print(f"DEBUG LOGIN BODY: {body}")
        except Exception:
            # Some builds 302-redirect on success instead of returning JSON.
            ok = resp.status_code in (200, 302)
            msg = f"HTTP {resp.status_code}"
        if not ok:
            raise PNetLabClientError(f"Login failed: {msg}")
        self._authenticated = True
        self._current_lab = None
        logger.info("Authenticated with PNETLab as %s", self.username)

    async def _ensure_auth(self) -> None:
        if not self._authenticated:
            await self.login()

    # --- lab session binding ----------------------------------------------

    @staticmethod
    def _normalize_lab_path(lab_path: str) -> str:
        """Normalise a lab path: leading slash, ``.unl`` suffix."""
        p = lab_path.strip()
        if not p.startswith("/"):
            p = "/" + p
        if not p.lower().endswith(".unl"):
            p += ".unl"
        return p

    async def open_lab(self, lab_path: str) -> Any:
        """Bind a lab to the server-side session so ``/api/labs/session/*`` targets it."""
        path = self._normalize_lab_path(lab_path)
        result = await self._api_post("/api/labs/session/factory/create", {"path": path})
        self._current_lab = path
        logger.info("Opened lab %s", path)
        return result

    async def _ensure_lab(self, lab_path: str) -> None:
        """Open ``lab_path`` only if it isn't already the bound session lab."""
        path = self._normalize_lab_path(lab_path)
        if self._current_lab != path:
            await self.open_lab(path)

    # --- templates / images ------------------------------------------------

    async def list_node_templates(self) -> dict[str, Any]:
        """Return installed node templates (``{key: display_name}``, .missing filtered out)."""
        data = await self._api_get("/api/list/templates/")
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not str(v).endswith(".missing")}
        return data

    async def get_template(self, template: str) -> dict[str, Any]:
        """Return the add-node option schema for a template (defaults for each field)."""
        data = await self._api_get(f"/api/list/templates/{template}")
        opts = data.get("options", {}) if isinstance(data, dict) else {}
        shape: dict[str, Any] = {}
        for key, val in opts.items():
            shape[key] = val.get("value") if isinstance(val, dict) and "value" in val else val
        return shape

    async def list_image_details(self, template: str = "") -> list[dict[str, Any]]:
        """Preserve the API's image choices; filenames are not measured OS versions."""
        templates = {template: template} if template else await self.list_node_templates()
        result = []
        for key in templates:
            allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
            if not key or any(ch not in allowed for ch in key):
                raise ValueError("Invalid template key")
            data = await self._api_get(f"/api/list/templates/{key}")
            options = data.get("options", {})
            image = options.get("image", {})
            result.append({
                "template": key,
                "default_image": image.get("value") if isinstance(image, dict) else image,
                "image_options": image.get("options") if isinstance(image, dict) else None,
                "image_schema": image,
                "runtime_version": None,
                "checksum": None,
            })
        return result

    # --- topology reads ----------------------------------------------------

    async def _topology(self, lab_path: str) -> dict[str, Any]:
        await self._ensure_lab(lab_path)
        data = await self._api_get("/api/labs/session/topology")
        if isinstance(data, dict):
            for collection in ("nodes", "networks"):
                if data.get(collection) == []:
                    data[collection] = {}
        return data if isinstance(data, dict) else {}

    async def get_lab(self, lab_path: str) -> dict[str, Any]:
        topo = await self._topology(lab_path)
        return topo.get("labinfo", {"path": self._normalize_lab_path(lab_path)})

    async def get_topology(self, lab_path: str) -> dict[str, Any]:
        """One atomic snapshot so metadata, nodes, and networks cannot cross labs."""
        topo = await self._topology(lab_path)
        nodes = topo.get("nodes", {})
        for node in nodes.values() if isinstance(nodes, dict) else []:
            node["interfaces"] = {
                idx: eth.get("name", f"if{idx}")
                for idx, eth in node.get("ethernets", {}).items()
            }
        return {"lab": topo.get("labinfo", {}), "nodes": nodes,
                "networks": topo.get("networks", {})}

    async def execute_command(
        self, lab_path: str, node_id: int, command: str,
        timeout_seconds: float = 30, transport: str = "auto",
    ) -> CommandResult:
        from .execution import execute
        return await execute(self, lab_path, node_id, command, timeout_seconds, transport)

    async def get_running_config(self, lab_path: str, node_id: int,
                                 timeout_seconds: float = 60) -> CommandResult:
        from .execution import execute
        return await execute(self, lab_path, node_id, "show running-config", timeout_seconds,
                             required_profile="cisco")

    async def environment_snapshot(self, lab_path: str, version_timeout: float = 30) -> dict:
        from .research import environment_snapshot
        return await environment_snapshot(self, lab_path, version_timeout)

    async def collect_router_evidence(self, lab_path: str, node_id: int,
                                      timeout_seconds: float = 45) -> dict:
        from .research import collect_router_evidence
        return await collect_router_evidence(self, lab_path, node_id, timeout_seconds)

    async def reset_trial(self, lab_path: str, artifacts: list[dict],
                          timeout_seconds: float = 300) -> dict:
        from .research import reset_trial
        return await reset_trial(self, lab_path, artifacts, timeout_seconds)

    async def probe_path(self, lab_path: str, node_id: int, target: str,
                         timeout_seconds: float = 30, max_hops: int = 30,
                         source_interface: str | None = None,
                         source_address: str | None = None) -> dict:
        from .probes import probe_path
        return await probe_path(self, lab_path, node_id, target, timeout_seconds, max_hops,
                                source_interface, source_address)

    async def probe_host(self, lab_path: str, node_id: int, target: str,
                         kind: str = "ping", port: int = 22, count: int = 3,
                         timeout_seconds: float = 15, source_interface: str | None = None,
                         source_address: str | None = None):
        from .probes import probe
        return await probe(self, lab_path, node_id, target, kind, port, count, timeout_seconds,
                           source_interface, source_address)

    async def list_nodes(self, lab_path: str) -> dict[str, Any]:
        topo = await self._topology(lab_path)
        return topo.get("nodes", {})

    async def list_networks(self, lab_path: str) -> dict[str, Any]:
        topo = await self._topology(lab_path)
        return topo.get("networks", {})

    async def get_node(self, lab_path: str, node_id: int) -> dict[str, Any]:
        nodes = await self.list_nodes(lab_path)
        node = nodes.get(str(node_id)) or nodes.get(int(node_id)) if isinstance(nodes, dict) else None
        if not node:
            raise PNetLabClientError(f"Node {node_id} not found in lab", code=404)
        # Surface the interface index->name map (critical for IOL wiring).
        eths = node.get("ethernets", {}) if isinstance(node, dict) else {}
        node["interfaces"] = {idx: e.get("name", f"if{idx}") for idx, e in eths.items()}
        return node

    async def get_node_status(self, lab_path: str, node_id: int) -> dict[str, Any]:
        return await self.get_node(lab_path, node_id)

    # --- node lifecycle ----------------------------------------------------

    async def add_node(self, lab_path: str, node: "Any") -> Any:
        """Add a node.  ``node`` is an AddNodeInput; we build the PNETLab body from it.

        Nodes are created with ``config=1`` (startup-config enabled) so configs
        can be pushed later without a link-destroying ``nodes/edit``.
        """
        await self._ensure_lab(lab_path)
        # PNETLab's add endpoint does not apply template defaults server-side.
        # Start from its template payload, otherwise QEMU/Docker nodes lose
        # mandatory options such as `console`, `qemu_options`, and
        # `docker_options` and may immediately stop after the start request.
        template = await self.get_template(node.template)
        allowed_template_fields = {
            "type", "template", "image", "name", "icon", "ram", "cpu", "cpulimit",
            "ethernet", "serial", "nvram", "keepalive", "size", "left", "top", "config",
            "config_script", "iol_options", "console", "console_2nd", "map_port",
            "map_port_2nd", "username", "password", "uuid", "firstmac", "first_nic",
            "qemu_arch", "qemu_nic", "qemu_version", "qemu_options", "script_timeout",
            "eth_name", "eth_format", "shutdown", "docker_options", "eth1_dhcp", "eth1_ip",
            "eth2_dhcp", "eth2_ip", "eth3_dhcp", "eth3_ip", "default_route", "DNS", "delay",
        }
        body: dict[str, Any] = {
            key: value for key, value in template.items() if key in allowed_template_fields
        }
        body.update({
            "type": node.node_type,
            "template": node.template,
            "name": node.name or body.get("name") or node.template.upper(),
            "config": str(getattr(node, "config", "1") or "1"),
            "left": str(node.left),
            "top": str(node.top),
        })
        override_fields = (
            "image", "icon", "ram", "cpu", "ethernet", "serial", "nvram", "console",
            "delay", "qemu_options"
        )
        for field in override_fields:
            value = getattr(node, field, None)
            if value not in (None, ""):
                body[field] = value
        # Only IOL and Dynamips configs are injected directly; Docker retains
        # its template's config_docker.py script.
        if node.node_type in {"iol", "dynamips"}:
            body["config_script"] = "embedded"
        result = await self._api_post("/api/labs/session/nodes/add", body)
        # PNETLab echoes the whole topology on add; return only the new node
        # (highest id) as a compact summary instead of the full dump.
        nodes = result.get("nodes", {}) if isinstance(result, dict) else {}
        if nodes:
            new = max(nodes.values(), key=lambda n: int(n.get("id", 0)))
            return {
                "id": int(new.get("id", 0)),
                "name": new.get("name"),
                "template": new.get("template"),
                "type": new.get("type"),
                "console_port": new.get("port"),
                "interfaces": {
                    idx: e.get("name", f"if{idx}")
                    for idx, e in (new.get("ethernets") or {}).items()
                },
            }
        return result

    async def start_node(self, lab_path: str, node_id: int) -> Any:
        await self._ensure_lab(lab_path)
        self.invalidate_runtime(lab_path, node_id)
        return await self._api_post("/api/labs/session/nodes/start", {"id": node_id})

    async def stop_node(self, lab_path: str, node_id: int) -> Any:
        await self._ensure_lab(lab_path)
        self.invalidate_runtime(lab_path, node_id)
        return await self._api_post("/api/labs/session/nodes/stop", {"id": node_id})

    async def start_all_nodes(self, lab_path: str) -> Any:
        nodes = await self.list_nodes(lab_path)
        ids = [int(n["id"]) for n in nodes.values()] if isinstance(nodes, dict) else []
        for nid in ids:
            self.invalidate_runtime(lab_path, nid)
            await self._api_post("/api/labs/session/nodes/start", {"id": nid})
        return {"started": ids}

    async def stop_all_nodes(self, lab_path: str) -> Any:
        nodes = await self.list_nodes(lab_path)
        ids = [int(n["id"]) for n in nodes.values()] if isinstance(nodes, dict) else []
        for nid in ids:
            self.invalidate_runtime(lab_path, nid)
            await self._api_post("/api/labs/session/nodes/stop", {"id": nid})
        return {"stopped": ids}

    async def delete_node(self, lab_path: str, node_id: int) -> Any:
        await self._ensure_lab(lab_path)
        self.invalidate_runtime(lab_path, node_id)
        return await self._api_post("/api/labs/session/nodes/delete", {"id": node_id})

    async def wipe_node(self, lab_path: str, node_id: int) -> Any:
        """Wipe a node — clear its NVRAM/runtime so it reboots from the stored
        startup-config (PNETLab 'Wipe'). Returns 'Node cleared (80053)'."""
        await self._ensure_lab(lab_path)
        self.invalidate_runtime(lab_path, node_id)
        return await self._api_post("/api/labs/session/nodes/wipe", {"id": node_id})

    def invalidate_runtime(self, lab_path: str, node_id: int) -> None:
        path = self._normalize_lab_path(lab_path)
        for key in list(self.runtime_bindings):
            if key[2:4] == (path, node_id):
                self.runtime_bindings.pop(key, None)
        self.bootstrap_attempts.pop((path, node_id), None)

    async def discover_linux_nodes(self, lab_path: str = "", folder: str = "") -> dict:
        """Discover permitted labs first; never choose arbitrarily among guests."""
        if not lab_path:
            return {"status": "select_lab", **await self.list_labs(folder)}
        nodes = await self.list_nodes(lab_path)
        candidates = [{"node_id": int(nid), "name": node.get("name"),
                       "image": node.get("image"), "status": node.get("status"),
                       "console": node.get("console"), "session": node.get("session")}
                      for nid, node in nodes.items() if node.get("image") == "linux-debian-10"]
        return {"lab_path": self._normalize_lab_path(lab_path), "candidates": candidates,
                "status": "select_node" if len(candidates) > 1 else
                          "found" if candidates else "not_found"}

    async def prepare_linux_node(self, lab_path: str, node_id: int, action: str = "inspect",
                                 console_report: dict | None = None, timeout_seconds: float = 180):
        from .bootstrap import prepare
        return await prepare(self, lab_path, node_id, action, console_report, timeout_seconds)

    async def ensure_linux_ready(self, lab_path: str, node_id: int, cidr: str,
                                 gateway: str | None = None, start_if_stopped: bool = False,
                                 require_tcp22: bool = False, timeout_seconds: float = 600):
        from .readiness import ensure_linux_ready
        return await ensure_linux_ready(self, lab_path, node_id, cidr, gateway,
                                        start_if_stopped, require_tcp22, timeout_seconds)

    async def set_linux_experiment_address(self, lab_path: str, node_id: int, cidr: str,
                                           timeout_seconds: float = 45,
                                           gateway: str | None = None) -> dict:
        from .bootstrap import set_experiment_address
        return await set_experiment_address(self, lab_path, node_id, cidr, timeout_seconds,
                                            gateway)

    async def ensure_tcp22_service(self, lab_path: str, node_id: int,
                                   activate: bool = False,
                                   timeout_seconds: float = 45) -> dict:
        from .bootstrap import ensure_tcp22_service
        return await ensure_tcp22_service(self, lab_path, node_id, activate, timeout_seconds)

    async def persist_linux_management(self, lab_path: str, node_id: int,
                                       timeout_seconds: float = 180) -> dict:
        from .bootstrap import persist_management_network
        return await persist_management_network(self, lab_path, node_id, timeout_seconds)

    async def reset_push_boot_node(self, lab_path: str, node_id: int, config: str,
                                   readiness_command: str, expected_text: str,
                                   timeout_seconds: float = 300) -> dict:
        from .orchestration import reset_push_boot
        return await reset_push_boot(self, lab_path, node_id, config,
                                     readiness_command, expected_text, timeout_seconds)

    async def create_linux_node(self, lab_path: str, name: str = "Debian-Probe",
                                ram: int = 1024, acceleration: str = "tcg") -> dict:
        """Create a stopped two-NIC guest; never edit an existing node's options."""
        from .models import AddNodeInput
        if acceleration not in {"tcg", "kvm"} or not 512 <= ram <= 16384:
            raise ValueError("Use acceleration tcg/kvm and RAM 512..16384 MB")
        kind = self.management_config.get("network_type")
        if not kind:
            return {"status": "requires_action", "action_required":
                    "Configure PNETLAB_MANAGEMENT_NETWORK_TYPE with a reachable DHCP cloud first."}
        await self._ensure_lab(lab_path)
        available = await self._api_get("/api/list/networks")
        if not isinstance(available, dict) or kind not in available:
            return {"status": "requires_action", "action_required":
                    "Configured management network type is not available to this account."}
        network_name = self.management_config.get("network_name", "MCP-MANAGEMENT")
        networks = await self.list_networks(lab_path)
        matches = [nid for nid, n in networks.items() if n.get("name") == network_name]
        if len(matches) > 1 or (matches and networks[matches[0]].get("type") != kind):
            return {"status": "requires_action", "action_required":
                    "Management network name is ambiguous or has a different type."}
        if not matches:
            await self._api_post("/api/labs/session/networks/add",
                                 {"name": network_name, "type": kind})
            networks = await self.list_networks(lab_path)
            matches = [nid for nid, n in networks.items()
                       if n.get("name") == network_name and n.get("type") == kind]
        if len(matches) != 1:
            return {"status": "requires_action", "action_required":
                    "Management network creation could not be verified; inspect topology."}
        before = set(await self.list_nodes(lab_path))
        await self.add_node(lab_path, AddNodeInput(
            lab_path=lab_path, template="linux", node_type="qemu", name=name,
            image="linux-debian-10", ethernet=2, console="vnc", config="0",
            ram=ram, qemu_options=(f"-machine type=pc,accel={acceleration} -vga virtio "
                                   "-usbdevice tablet -boot order=cd")))
        nodes = await self.list_nodes(lab_path)
        added = set(nodes) - before
        if len(added) != 1:
            return {"status": "requires_action", "action_required":
                    "Cannot uniquely identify the created node; inspect inventory before retrying."}
        node_id = int(added.pop())
        try:
            await self._api_post("/api/labs/session/interfaces/edit",
                                 {"node_id": node_id, "data": {"1": int(matches[0])}})
            node = await self.get_node(lab_path, node_id)
            from .bootstrap import management_problem
            problem = management_problem(self, node, await self.list_networks(lab_path))
            return {"status": "requires_action" if problem else "created", "node_id": node_id,
                    "lab_path": self._normalize_lab_path(lab_path),
                    "action_required": problem or
                    "Wire experiment NIC 0, start the node, then call prepare_linux_node. SSH is not yet verified."}
        except PNetLabClientError as exc:
            return {"status": "permission_denied" if exc.code == 403 else "api_error",
                    "node_id": node_id, "action_required":
                    "Node exists but management wiring failed; inspect topology before retrying."}

    # --- connectivity ------------------------------------------------------

    async def create_bridge_network(self, lab_path: str, name: str) -> dict:
        """Create one named LAN bridge, or return its existing unique identity."""
        if not name or not name.strip():
            raise ValueError("Bridge name is required")
        await self._ensure_lab(lab_path)
        networks = await self.list_networks(lab_path)
        matches = [(int(nid), net) for nid, net in networks.items()
                   if net.get("name") == name]
        if len(matches) > 1 or (matches and matches[0][1].get("type") != "bridge"):
            raise PNetLabClientError("Bridge name is ambiguous or has a different type", code=409)
        if not matches:
            await self._api_post("/api/labs/session/networks/add",
                                 {"name": name, "type": "bridge"})
            networks = await self.list_networks(lab_path)
            matches = [(int(nid), net) for nid, net in networks.items()
                       if net.get("name") == name and net.get("type") == "bridge"]
        if len(matches) != 1:
            raise PNetLabClientError("Bridge creation could not be verified", code=500)
        return {"lab_path": self._normalize_lab_path(lab_path), "network_id": matches[0][0],
                "name": name, "type": "bridge"}

    async def attach_interface_to_network(self, lab_path: str, node_id: int,
                                          interface: int, network_id: int) -> dict:
        """Attach one free interface on a stopped node and verify the binding."""
        await self._ensure_lab(lab_path)
        networks = await self.list_networks(lab_path)
        network = networks.get(str(network_id)) or networks.get(network_id)
        if not network or network.get("type") != "bridge":
            raise PNetLabClientError("Selected network is not a bridge in this lab", code=404)
        node = await self.get_node(lab_path, node_id)
        if int(node.get("status") or 0) != 0:
            raise PNetLabClientError("Stop the node before wiring its interface", code=409)
        eth = (node.get("ethernets") or {}).get(str(interface))
        if eth is None:
            raise PNetLabClientError("Interface does not exist on node", code=404)
        old_id = int(eth.get("network_id") or 0)
        if old_id and old_id != network_id:
            raise PNetLabClientError("Interface already belongs to another network", code=409)
        if old_id != network_id:
            await self._api_post("/api/labs/session/interfaces/edit",
                                 {"node_id": node_id, "data": {str(interface): network_id}})
        verified = await self.get_node(lab_path, node_id)
        attached = (verified.get("ethernets") or {}).get(str(interface)) or {}
        if int(attached.get("network_id") or 0) != network_id:
            raise PNetLabClientError("Interface attachment could not be verified", code=500)
        return {"lab_path": self._normalize_lab_path(lab_path), "node_id": node_id,
                "interface": interface, "network_id": network_id, "verified": True}

    async def connect_p2p(
        self,
        lab_path: str,
        node1_id: int,
        node1_interface: int,
        node2_id: int,
        node2_interface: int,
    ) -> Any:
        """Create a point-to-point link between two node interfaces.

        Uses PNETLab's ``networks/p2p`` endpoint, which auto-creates the bridge
        network.  For IOL nodes remember interface indices are 0/16/32/48 — pass
        them through :func:`iol_interface_index` if you have ``e0/x`` names.
        """
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/networks/p2p",
            {
                "name": "",
                "src_id": node1_id,
                "src_if": node1_interface,
                "dest_id": node2_id,
                "dest_if": node2_interface,
            },
        )

    async def delete_network(self, lab_path: str, network_id: int) -> Any:
        """Delete a network (bridge). For a point-to-point link this removes the
        auto-created bridge and disconnects both attached interfaces."""
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/networks/delete", {"id": network_id}
        )

    async def disconnect(self, lab_path: str, node_id: int, interface: int) -> Any:
        """Disconnect a node interface by deleting the network attached to it.

        Looks up the ``network_id`` bound to ``node_id``'s ``interface`` (IOL
        indices 0/16/32/48) and deletes that network; for a p2p link this frees
        both ends. Raises if the interface isn't currently connected.
        """
        await self._ensure_lab(lab_path)
        node = await self.get_node(lab_path, node_id)
        eth = (node.get("ethernets") or {}).get(str(interface)) or {}
        net_id = int(eth.get("network_id") or 0)
        if not net_id:
            raise PNetLabClientError(
                f"Node {node_id} interface {interface} is not connected", code=400
            )
        return await self.delete_network(lab_path, net_id)

    # --- configuration -----------------------------------------------------

    async def push_node_config(self, lab_path: str, node_id: int, config: str) -> Any:
        """Store a startup-config for a node (``configs/edit``).

        The config *loads at boot* only if the node was created with ``config=1``
        (which :meth:`add_node` does by default).  This does **not** call
        ``nodes/edit`` — that would drop the node's links.
        """
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/configs/edit", {"id": node_id, "data": config}
        )

    async def get_node_config(self, lab_path: str, node_id: int) -> str:
        await self._ensure_lab(lab_path)
        data = await self._api_get("/api/labs/session/configs", params={"id": node_id})
        if isinstance(data, dict):
            return str(data.get("data", ""))
        return str(data or "")

    async def export_node_config(self, lab_path: str, node_id: int) -> Any:
        """Scrape a running node's live running-config into its stored startup-config.

        The programmatic equivalent of the UI's "Export CFG" — makes runtime
        changes (``write mem``) permanent so they survive a wipe/reopen. The node
        must be **running** (PNETLab reads it via the console server-side).
        """
        await self._ensure_lab(lab_path)
        return await self._api_post("/api/labs/session/nodes/export", {"id": node_id})

    async def export_all_configs(self, lab_path: str) -> Any:
        """Export every *running* node's config to startup-config (per-node loop)."""
        nodes = await self.list_nodes(lab_path)
        ids = (
            [int(n["id"]) for n in nodes.values() if int(n.get("status", 0)) == 2]
            if isinstance(nodes, dict)
            else []
        )
        done, failed = [], []
        for nid in ids:
            try:
                await self._api_post("/api/labs/session/nodes/export", {"id": nid})
                done.append(nid)
            except PNetLabClientError:
                failed.append(nid)
        return {"exported": done, "failed": failed}

    # --- live console (Guacamole WebSocket tunnel) -------------------------

    async def _open_console_ws(self, node_id: int):
        """Open a Guacamole WebSocket tunnel to a node's live console.

        The node's telnet console allows only ONE connection at a time — close
        any open browser console tab for the node first, or this will be refused.
        """
        try:
            import websockets  # optional dependency, only needed for console
        except ImportError as exc:  # pragma: no cover
            raise PNetLabClientError(
                "The 'websockets' package is required for send_console. Install with "
                "'pip install websockets'."
            ) from exc

        link = await self._api_get(
            "/api/labs/session/console_guac_link", params={"node_id": node_id}
        )
        link = link if isinstance(link, str) else str(link)
        try:
            b64 = link.split("/client/")[1].split("?")[0]
            token = link.split("token=")[1]
            guac_id, gtype, ds = base64.b64decode(b64).decode().split("\x00")
        except (IndexError, ValueError) as exc:
            raise PNetLabClientError(f"Unexpected console link format: {link!r}") from exc

        cookies = "; ".join(f"{k}={v}" for k, v in self._client.cookies.items())
        host = self.base_url.split("://", 1)[1]
        scheme = "wss" if self.base_url.startswith("https") else "ws"
        qs = urllib.parse.urlencode({
            "token": token, "GUAC_DATA_SOURCE": ds, "GUAC_ID": guac_id, "GUAC_TYPE": gtype,
            "GUAC_WIDTH": 1024, "GUAC_HEIGHT": 768, "GUAC_DPI": 96, "GUAC_TIMEZONE": "UTC",
            "GUAC_AUDIO": "audio/L16", "GUAC_IMAGE": "image/png",
        })
        ctx = None
        if scheme == "wss":
            ctx = ssl.create_default_context()
            if not self._verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
        return await websockets.connect(
            f"{scheme}://{host}/html5/websocket-tunnel?{qs}",
            subprotocols=["guacamole"],
            additional_headers={"Cookie": cookies},
            ssl=ctx,
            max_size=None,
        )

    async def _send_console_once(
        self, node_id: int, commands: list[str], settle: float, per_line: float
    ) -> None:
        """Single console attempt: open the tunnel, echo sync, type the lines.

        A connection loss may follow partial keystroke delivery; never replay.
        """
        ws = await self._open_console_ws(node_id)

        async def _pump_sync() -> None:
            # guacd disconnects (~15s) unless every 'sync' is echoed back.
            try:
                async for msg in ws:
                    m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                    for part in m.split(";"):
                        if part.startswith("4.sync,"):
                            await ws.send(part + ";")
            except Exception:
                pass

        reader = asyncio.create_task(_pump_sync())
        try:
            await asyncio.sleep(settle)  # let the console settle / draw its prompt
            for line in commands:
                for ch in line:
                    await ws.send(_guac_instr("key", ord(ch), 1))
                    await ws.send(_guac_instr("key", ord(ch), 0))
                    await asyncio.sleep(0.02)
                await ws.send(_guac_instr("key", _ENTER_KEYSYM, 1))
                await ws.send(_guac_instr("key", _ENTER_KEYSYM, 0))
                await asyncio.sleep(per_line)
            await asyncio.sleep(1.5)
        finally:
            reader.cancel()
            try:
                await ws.close()
            except Exception:
                pass

    async def _run_console_mutation(self, node_id: int, commands: list[str], action):
        """Journal one console write attempt; never replay uncertain keystrokes."""
        self._assert_mutation_clear()
        operation_id = uuid.uuid4().hex
        # Console input may include passwords; even an unsalted digest of a
        # low-entropy secret would invite offline guessing. Journal metadata only.
        self._dispatch_event(operation_id, "intent", {
            "method": "CONSOLE", "path": f"node/{node_id}",
            "lab_path": self._current_lab, "input_count": len(commands),
        })
        try:
            result = await action()
            self._dispatch_event(operation_id, "completed", {
                "response_status": "locally_sent_unverified",
            })
            return result
        except asyncio.CancelledError:
            self._dispatch_event(operation_id, "unknown", {"reason": "client_cancelled"})
            raise
        except Exception as exc:
            self._dispatch_event(operation_id, "unknown", {"reason": type(exc).__name__})
            raise UnknownDispatchError(
                f"Console outcome unknown; reconcile operation {operation_id} before retry"
            ) from exc

    async def _run_ssh_mutation(self, node_id: int, operation: str, action):
        """Journal one guest SSH write attempt; never replay uncertain remote commands."""
        self._assert_mutation_clear()
        operation_id = uuid.uuid4().hex
        self._dispatch_event(operation_id, "intent", {
            "method": "SSH_MUTATION", "path": f"node/{node_id}/{operation}",
            "lab_path": self._current_lab,
        })
        try:
            result = await action()
            self._dispatch_event(operation_id, "completed", {
                "response_status": "locally_sent_unverified",
            })
            return result
        except asyncio.CancelledError:
            self._dispatch_event(operation_id, "unknown", {"reason": "client_cancelled"})
            raise
        except Exception as exc:
            self._dispatch_event(operation_id, "unknown", {"reason": type(exc).__name__})
            raise UnknownDispatchError(
                f"SSH mutation outcome unknown; reconcile operation {operation_id} before retry"
            ) from exc

    async def send_console(
        self,
        lab_path: str,
        node_id: int,
        commands: list[str],
        *,
        settle: float = 2.5,
        per_line: float = 0.7,
        retries: int = 1,
        retry_wait: float = 8.0,
    ) -> dict[str, Any]:
        """Type command lines once; local send completion needs remote verification."""
        if retries != 1:
            raise ValueError("Console replay is unsafe; retries must equal 1")
        await self._ensure_lab(lab_path)
        await self._run_console_mutation(
            node_id, commands,
            lambda: self._send_console_once(node_id, commands, settle, per_line),
        )
        return {"node_id": node_id, "lines_sent": len(commands), "attempts": 1}

    async def read_console(
        self,
        lab_path: str,
        node_id: int,
        commands: list[str] | None = None,
        *,
        settle: float = 2.5,
        per_line: float = 0.7,
        capture: float = 3.0,
    ) -> bytes:
        """Capture the console; typing commands uses the same one-shot journal."""
        await self._ensure_lab(lab_path)
        action = lambda: self._read_console_once(
            node_id, commands or [], settle, per_line, capture
        )
        if commands:
            return await self._run_console_mutation(node_id, commands, action)
        return await action()

    async def _read_console_once(
        self, node_id: int, commands: list[str], settle: float,
        per_line: float, capture: float,
    ) -> bytes:
        ws = await self._open_console_ws(node_id)
        screen = GuacScreen(1024, 768)
        leftover = ""

        async def _pump() -> None:
            nonlocal leftover
            try:
                async for msg in ws:
                    m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                    instrs, leftover = parse_instructions(leftover + m)
                    for instr in instrs:
                        if instr and instr[0] == "sync":
                            await ws.send(_guac_instr(*instr))
                        screen.handle(instr)
            except Exception:
                pass

        async def _type(line: str) -> None:
            for ch in line:
                await ws.send(_guac_instr("key", ord(ch), 1))
                await ws.send(_guac_instr("key", ord(ch), 0))
                await asyncio.sleep(0.02)
            await ws.send(_guac_instr("key", _ENTER_KEYSYM, 1))
            await ws.send(_guac_instr("key", _ENTER_KEYSYM, 0))

        reader = asyncio.create_task(_pump())
        try:
            await asyncio.sleep(settle)
            for line in commands:
                await _type(line)
                await asyncio.sleep(per_line)
            await asyncio.sleep(capture)
        finally:
            reader.cancel()
            try:
                await ws.close()
            except Exception:
                pass
        return screen.png()

    # --- lab management (Laravel /store admin API) -------------------------

    async def create_lab(
        self,
        name: str,
        path: str = "/",
        description: str = "",
        version: str = "1",
        author: str = "",
        body: str = "",
    ) -> Any:
        """Create a new lab and bind it to the session.

        ``factory/create`` instantiates a session from the given lab path; on
        PNETLab this doubles as lab creation when the path does not yet exist.
        """
        folder = path if path.endswith("/") else path + "/"
        lab_path = self._normalize_lab_path(f"{folder}{name}")
        result = await self._api_post(
            "/api/labs/session/factory/create",
            {
                "path": lab_path,
                "name": name,
                "version": version,
                "author": author,
                "description": description,
                "body": body,
            },
        )
        self._current_lab = lab_path
        return result

    async def list_running_labs(self) -> list[dict[str, Any]]:
        """List currently-running lab sessions across the box (store-admin).

        Uses ``POST /store/public/admin/lab_sessions/filter`` — a paginated
        endpoint that (confirmed) requires a nested ``data`` object with
        ``page_number``/``page_quantity``/``page_total``/``flag_filter_change``.
        Returns one entry per running pod: lab path, session id, pod, and the
        count of running nodes. A lab appears here (blocking file-delete with
        ``error_lab_running``) whenever it has an open pod, even with 0 running nodes.
        """
        data = await self._api_post(
            "/store/public/admin/lab_sessions/filter",
            {"data": {"page_number": 1, "page_quantity": 500,
                      "page_total": 0, "flag_filter_change": 1}},
        )
        rows = (data or {}).get("data_table", []) if isinstance(data, dict) else []
        return [
            {
                "session_id": r.get("lab_session_id"),
                "lab_path": r.get("lab_session_path"),
                "lab_id": r.get("lab_session_lid"),
                "pod": r.get("lab_session_pod"),
                "running_nodes": r.get("lab_session_running"),
            }
            for r in rows
        ]

    async def get_session_info(self) -> dict[str, Any]:
        """Return the authenticated session context (``/api/auth`` data).

        Includes ``lab`` (the running lab-session/pod id used by factory ops),
        ``folder`` (current workspace folder), ``username``, ``role``, etc.
        """
        data = await self._api_get("/api/auth")
        self._runtime_session = str(data.get("lab")) if isinstance(data, dict) else None
        return data if isinstance(data, dict) else {}

    async def list_labs(self, folder: str = "") -> Any:
        """List labs and subfolders in a workspace folder.

        Uses ``/api/folders?path=...`` with an explicit root or subfolder path.
        Returns each lab's name, full path (for open_lab/get_lab), and mtime.
        """
        path = folder.strip()
        if not path:
            path = (await self.get_session_info()).get("folder") or "/"
        if not path.startswith("/"):
            path = "/" + path
        data = await self._api_get("/api/folders", params={"path": path})
        labs = data.get("labs", []) if isinstance(data, dict) else []
        folders = data.get("folders", []) if isinstance(data, dict) else []
        return {
            "folder": path,
            "labs": [
                {"name": lab.get("file"), "path": lab.get("path"), "modified": lab.get("mtime")}
                for lab in labs
            ],
            "subfolders": [
                f.get("path") for f in folders if f.get("name") not in ("", "..")
            ],
        }

    async def delete_lab(self, lab_path: str, remove_file: bool = False) -> Any:
        """Tear down a lab's running session (stop + wipe its nodes, unbind).

        On this PNETLab build the confirmed call is ``factory/destroy`` keyed by
        the running lab-session id (from ``/api/auth`` ``data.lab``), which clears
        the running instance.

        When ``remove_file`` is True, the ``.unl`` file is then also deleted from
        disk via :meth:`delete_lab_file` (``DELETE /api/labs {path}``). That works
        for labs at the workspace root or in a subfolder and is not blocked by
        other running labs.
        """
        await self._ensure_lab(lab_path)
        info = await self.get_session_info()
        lab_session = info.get("lab")
        if not lab_session:
            raise PNetLabClientError("No active lab session to destroy", code=400)
        result = await self._api_post(
            "/api/labs/session/factory/destroy", {"lab_session": lab_session}
        )
        self._current_lab = None
        if remove_file:
            file_result = await self.delete_lab_file(lab_path)
            return {"destroyed": result, "file_deleted": file_result}
        return result

    async def delete_lab_file(self, lab_path: str) -> Any:
        """Delete a lab's ``.unl`` file from disk.

        Uses ``DELETE /api/labs`` with a **JSON** body of ``{"path": <lab path>}``
        (path including the ``.unl`` suffix) — the call PNETLab's own file
        manager makes. Confirmed against a live 5.3.x box:

        * The path goes in the JSON **body**, not the URL. The legacy EVE-NG
          ``DELETE /api/labs/<path>`` (path-in-URL) form was removed (60038).
        * The ``.unl`` suffix is required — without it PNETLab returns
          "Lab File is not founded".
        * This is a per-lab delete: it works for labs at the workspace root **or**
          in a subfolder, and — unlike the file-manager's folder delete — it is
          **not** blocked by other running labs (no ``error_folder_running``).

        Works whether or not the lab is currently the bound session; callers that
        also want the running instance torn down should :meth:`delete_lab` (which
        runs ``factory/destroy`` first).
        """
        path = self._normalize_lab_path(lab_path)
        if self._current_lab == path:
            self._current_lab = None
        return await self._request("DELETE", "/api/labs", json={"path": path})

    async def download_lab(self, lab_path: str) -> tuple[str, bytes]:
        """Export a lab to a ``.zip`` and download it. Returns ``(filename, bytes)``.

        Two steps: ``POST /api/export {"0": <lab path>, "path": <parent folder>}``
        returns ``{"data": "/Exports/pnetlab_export-….zip"}``; then GET that path
        for the zip bytes.
        """
        path = self._normalize_lab_path(lab_path)
        idx = path.rfind("/")
        folder = path[:idx] or "/"
        data = await self._api_post("/api/export", {"0": path, "path": folder})
        zip_path = data if isinstance(data, str) else (
            data.get("data", "") if isinstance(data, dict) else ""
        )
        if not zip_path:
            raise PNetLabClientError("Export returned no zip path", detail=str(data)[:200])
        if not zip_path.startswith("/"):
            zip_path = "/" + zip_path
        resp = await self._client.get(zip_path)
        if resp.status_code >= 400:
            raise PNetLabClientError(
                f"Zip download failed (HTTP {resp.status_code})", code=resp.status_code
            )
        return zip_path.rsplit("/", 1)[-1], resp.content

    async def upload_lab(
        self, zip_bytes: bytes, folder: str = "/", filename: str = "import.zip"
    ) -> Any:
        """Import a lab from an exported ``.zip`` into ``folder``.

        ``POST /api/import`` multipart: the file part (any field name — PHP reads
        the first ``$_FILES`` entry) plus a form field ``path`` = destination
        folder (required, else "Import path is not set"). Returns "UNetLab file
        imported (80080)".
        """
        fld = folder.strip() or "/"
        if not fld.startswith("/"):
            fld = "/" + fld
        fld = fld.rstrip("/") or "/"
        return await self._request(
            "POST",
            "/api/import",
            files={"file": (filename, zip_bytes, "application/zip")},
            data={"path": fld},
        )

    async def create_folder(self, path: str, name: str) -> Any:
        """Create a workspace subfolder (``folders/add {path, name}``)."""
        return await self._api_post(
            "/api/folders/add", {"path": path or "/", "name": name}
        )

    async def delete_folder(self, folder_path: str) -> Any:
        """Delete a workspace folder and everything under it (``folders/delete {path}``).

        ``path`` must be the folder itself (not a lab file). Blocked with
        ``error_folder_running`` if any lab under it is running.
        """
        p = folder_path.strip()
        if not p.startswith("/"):
            p = "/" + p
        p = p.rstrip("/") or "/"
        return await self._api_post("/api/folders/delete", {"path": p})

    async def clone_lab(self, source_path: str, name: str) -> Any:
        """Clone a lab into the same folder under a new name.

        ``POST /api/labs {"source": <lab path>, "name": <new name>}`` — the call
        PNETLab's file manager makes (returns "Lab cloned (60036)"). ``name`` is
        required and is the clone's new (extension-less) name.
        """
        src = self._normalize_lab_path(source_path)
        return await self._request("POST", "/api/labs", json={"source": src, "name": name})

    async def move_lab(self, lab_path: str, folder: str) -> Any:
        """Move a lab into another workspace folder.

        ``POST /api/labs/move {"path": <lab path>, "new_path": <dest folder>}`` —
        ``new_path`` is the destination *folder* (not a full file path). The
        folder must already exist (see :meth:`create_folder`).
        """
        src = self._normalize_lab_path(lab_path)
        dst = folder.strip()
        if not dst.startswith("/"):
            dst = "/" + dst
        dst = dst.rstrip("/") or "/"
        if self._current_lab == src:
            self._current_lab = None
        return await self._request(
            "POST", "/api/labs/move", json={"path": src, "new_path": dst}
        )

    async def rename_lab(self, lab_path: str, new_name: str) -> Any:
        """Rename a lab (changes its ``.unl`` filename).

        ``POST /api/labs/edit {"path": <lab path>, "data": {"name": <new name>}}``
        — the new name is nested under ``data``. PNETLab sanitizes it into the new
        filename (special characters are stripped).
        """
        src = self._normalize_lab_path(lab_path)
        if self._current_lab == src:
            self._current_lab = None
        return await self._request(
            "POST", "/api/labs/edit", json={"path": src, "data": {"name": new_name}}
        )

    async def stop_lab(self, lab_path: str) -> Any:
        """Fully stop a running lab so it can be deleted.

        A lab blocks deletion (``error_lab_running``) while it has any open pod,
        even with 0 running nodes. This finds every running session for the lab
        (via :meth:`list_running_labs`), stops its nodes
        (``factory/stopNodes``), and destroys the pod (``factory/destroy``) —
        clearing the running flag across all sessions/users. No-op if not running.
        """
        path = self._normalize_lab_path(lab_path)
        running = await self.list_running_labs()
        sessions = [r for r in running if r.get("lab_path") == path]
        stopped: list[Any] = []
        for s in sessions:
            sid = s.get("session_id")
            try:
                await self._api_post(
                    "/api/labs/session/factory/stopNodes", {"lab_session": sid}
                )
            except PNetLabClientError:
                pass
            try:
                await self._api_post(
                    "/api/labs/session/factory/destroy", {"lab_session": sid}
                )
            except PNetLabClientError:
                pass
            stopped.append(sid)
        self._current_lab = None
        return {"lab_path": path, "stopped_sessions": stopped}
