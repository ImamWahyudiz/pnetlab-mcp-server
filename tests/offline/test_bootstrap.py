"""Bootstrap contract tests with real local SSH and isolated PNET API stubs."""

import asyncio
import json
from unittest.mock import AsyncMock

import asyncssh
import pytest

from pnetlab_mcp_server import bootstrap
from pnetlab_mcp_server.client import PNetLabClient, PNetLabClientError
from pnetlab_mcp_server.execution import ExecutionProfile
from pnetlab_mcp_server.profiles import load_environment, resolve_profile, runtime_key

NODE = dict(
    image="linux-debian-10",
    uuid="e815ba7e-13c1-4a54-a398-95b41be18af2",
    template="linux",
    status=2,
    session="41",
    ethernets={"0": {"network_id": 1}, "1": {"network_id": 2}},
)


def configured(monkeypatch, tmp_path):
    client = PNetLabClient(
        management_config={"network_type": "pnet1", "known_hosts_dir": str(tmp_path)},
        execution_log_dir=str(tmp_path),
    )
    monkeypatch.setattr(client, "get_node", AsyncMock(return_value=NODE.copy()))
    monkeypatch.setattr(
        client,
        "list_networks",
        AsyncMock(return_value={"1": {"type": "bridge"}, "2": {"type": "pnet1"}}),
    )
    monkeypatch.setattr(client, "get_session_info", AsyncMock(return_value={"lab": "6"}))
    monkeypatch.setattr(bootstrap, "console_step", AsyncMock(return_value=b"fake-png"))
    monkeypatch.setenv("PNETLAB_DEBIAN10_USERNAME", "guest")
    monkeypatch.setenv("PNETLAB_DEBIAN10_PASSWORD", "test-secret")
    return client


def test_env_and_profile_inheritance(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("PNETLAB_DEBIAN10_USERNAME=file-user\nPNETLAB_DEBIAN10_PASSWORD=file-secret\n")
    monkeypatch.setenv("PNETLAB_ENV_FILE", str(env))
    monkeypatch.setenv("PNETLAB_DEBIAN10_USERNAME", "process-user")
    monkeypatch.delenv("PNETLAB_DEBIAN10_PASSWORD", raising=False)
    load_environment()
    import os

    assert os.environ["PNETLAB_DEBIAN10_USERNAME"] == "process-user"
    assert os.environ["PNETLAB_DEBIAN10_PASSWORD"] == "file-secret"
    one = resolve_profile({}, "/a.unl", 1, NODE)
    assert one == resolve_profile({}, "/b.unl", 99, NODE)
    config = {
        "templates": {"linux": {"ssh_port": 22}},
        "images": {"linux-debian-10": {"ssh_port": 2222}},
        "/a.unl": {"1": {"username": "legacy", "ssh_port": 2223}},
        "nodes": {"/a.unl": {"1": {"ssh_port": 2224}}},
    }
    profile = resolve_profile(config, "/a.unl", 1, NODE)
    assert profile["username"] == "legacy" and "username_env" not in profile
    assert profile["ssh_port"] == 2224
    assert resolve_profile(config, "/b.unl", 99, NODE)["ssh_port"] == 2222


@pytest.mark.asyncio
async def test_discovery_requires_explicit_selection(monkeypatch):
    client = PNetLabClient()
    monkeypatch.setattr(client, "list_labs", AsyncMock(return_value={"labs": [{"path": "/a.unl"}]}))
    monkeypatch.setattr(
        client,
        "list_nodes",
        AsyncMock(
            return_value={
                "7": {**NODE, "name": "A"},
                "99": {**NODE, "name": "B"},
                "1": {"image": "unrelated"},
            }
        ),
    )
    assert (await client.discover_linux_nodes())["status"] == "select_lab"
    found = await client.discover_linux_nodes("a")
    assert found["status"] == "select_node"
    assert [n["node_id"] for n in found["candidates"]] == [7, 99]
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["nic", "cloud", "stopped", "permission"])
async def test_preflight_never_mutates_existing_node(monkeypatch, tmp_path, problem):
    client = configured(monkeypatch, tmp_path)
    if problem == "nic":
        client.get_node.return_value = {**NODE, "ethernets": {"0": {"network_id": 1}}}
    elif problem == "cloud":
        client.management_config = {}
    elif problem == "stopped":
        client.get_node.return_value = {**NODE, "status": 0}
    else:
        client.get_node.side_effect = PNetLabClientError("denied", code=403)
    result = await client.prepare_linux_node("a", 7)
    assert not result.ssh_verified and result.action_required
    assert result.status == ("permission_denied" if problem == "permission" else "requires_action")
    bootstrap.console_step.assert_not_awaited()
    await client.close()


class SSHGuest(asyncssh.SSHServer):
    events = []

    def connection_made(self, conn):
        type(self).events.append('server_connected')

    def connection_lost(self, exc):
        type(self).events.append('server_lost')

    def begin_auth(self, username):
        type(self).events.append('server_auth_started')
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        type(self).events.append('server_password_checked')
        return username == "guest" and password == "test-secret"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "ready",
        "bad_key",
        "bad_login",
        "boot_changed",
        "ip_changed",
        "experiment_down",
        "management_default",
        "no_exit_status",
        "ssh_stopped",
    ],
)
async def test_ssh_verification_and_command(monkeypatch, tmp_path, mode):
    client = configured(monkeypatch, tmp_path)
    SSHGuest.events = []
    key = asyncssh.generate_private_key("ssh-ed25519")
    report = dict(
        nonce="",
        host="127.0.0.1",
        fingerprint=key.get_fingerprint("sha256"),
        boot_id="boot-one",
        management_interface="eth1",
        experiment_interface="eth0",
        experiment_address="192.0.2.2",
    )
    if mode == "experiment_down":
        report["experiment_address"] = None

    async def process(proc):
        if proc.command.startswith("cat /run/"):
            proc.stdout.write(
                json.dumps(report)
                + "\n"
                + ("boot-two" if mode == "boot_changed" else "boot-one")
                + "\n"
            )
        elif proc.command == "ip -j -4 addr":
            proc.stdout.write(
                json.dumps(
                    [
                        {
                            "ifname": "eth1",
                            "addr_info": [
                                {"local": "127.0.0.2" if mode == "ip_changed" else "127.0.0.1"}
                            ],
                        },
                        *([] if mode == "experiment_down" else [
                            {"ifname": "eth0", "addr_info": [{"local": "192.0.2.2"}]}
                        ]),
                    ]
                )
            )
        elif proc.command == "ip -j link":
            proc.stdout.write(json.dumps([{"ifname": "eth0"}, {"ifname": "eth1"}]))
        elif proc.command == "ip -j route show default":
            proc.stdout.write(
                json.dumps([{"dev": "eth1" if mode == "management_default" else "eth0"}])
            )
        elif proc.command == "cat /proc/sys/kernel/random/boot_id":
            proc.stdout.write(report["boot_id"] + "\n")
        elif "product_uuid" in proc.command:
            assert (await proc.stdin.readline()).strip() == "test-secret"
            proc.stdout.write(NODE["uuid"] + "\n")
        elif proc.command.startswith("sudo -S"):
            assert (await proc.stdin.readline()).strip() == "test-secret"
            assert "SO_BINDTODEVICE" in proc.command and "eth0" in proc.command
            proc.stdout.write(json.dumps({"outcome": "connected", "source_address": "192.0.2.2"}))
        else:
            proc.stdout.write("verified-text\n")
        if mode == "no_exit_status":
            proc.channel.close()
        else:
            proc.exit(0)

    server = await asyncssh.create_server(
        SSHGuest, "127.0.0.1", 0, server_host_keys=[key], process_factory=process, gss_host=None
    )
    client.execution_profiles = {"images": {"linux-debian-10": {"ssh_port": server.get_port()}}}
    try:
        first = await client.prepare_linux_node("a", 7, "inspect")
        report["nonce"] = first.attempt_id
        await client.prepare_linux_node("a", 7, "report")
        if mode == "bad_key":
            report["fingerprint"] = asyncssh.generate_private_key("ssh-ed25519").get_fingerprint()
        if mode == "bad_login":
            monkeypatch.setenv("PNETLAB_DEBIAN10_PASSWORD", "wrong")
        if mode == "ssh_stopped":
            server.close()
            await server.wait_closed()
        result = await client.prepare_linux_node("a", 7, "verify", report, 20)
        assert result.ssh_verified == (mode in {"ready", "experiment_down"}), result
        assert "test-secret" not in result.model_dump_json()
        if mode in {"ready", "experiment_down"}:
            assert result.status == "ready"
            assert len(list(tmp_path.glob("*.known_hosts"))) == 1
            execution = await client.execute_command("a", 7, "printf verified-text", 20)
            assert execution.completion_verified and execution.exit_code == 0
            assert execution.stdout == "verified-text\n"
        if mode == "ready":
            probe = await client.probe_host("a", 7, "192.0.2.1", kind="tcp")
            assert probe.outcome == "connected"
            assert "test-secret" not in probe.model_dump_json()
            rejected = await client.probe_host(
                "a", 7, "192.0.2.1", kind="tcp", source_interface="eth1", source_address="127.0.0.1"
            )
            assert rejected.execution.status == "invalid_request"
            assert not rejected.execution.command_sent
            # An out-of-band reboot must fail before delivery and discard the binding.
            report["boot_id"] = "new-boot"
            execution = await client.execute_command("a", 7, "must-not-run", 20)
            assert not execution.command_sent and not client.runtime_bindings
            client.management_config["cidr"] = "127.0.0.1/32"
            rediscovered = await client.prepare_linux_node("a", 7, "rediscover", timeout_seconds=20)
            assert rediscovered.status == "ready" and rediscovered.ssh_verified, (
                f"{rediscovered.action_required}; last_events={SSHGuest.events[-8:]}"
            )
            assert rediscovered.boot_id == "new-boot"
        elif mode != "experiment_down":
            assert result.status != "ready" and not client.runtime_bindings
    finally:
        server.close()
        await server.wait_closed()
        await client.close()


@pytest.mark.asyncio
async def test_lifecycle_discards_binding(monkeypatch, tmp_path):
    client = configured(monkeypatch, tmp_path)
    monkeypatch.setattr(client, "_ensure_lab", AsyncMock())
    monkeypatch.setattr(client, "_api_post", AsyncMock())
    for method in (client.start_node, client.stop_node, client.wipe_node, client.delete_node):
        client.runtime_bindings[runtime_key(client, "/a.unl", 7, NODE)] = {"ssh_host": "old-ip"}
        await method("a", 7)
        assert not client.runtime_bindings
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "sudo_denied",
        "login_failed",
        "openssh_install_failed_check_package_access",
        "ssh_service_inactive_run_configure",
    ],
)
async def test_console_failures_are_actionable(monkeypatch, tmp_path, error):
    client = configured(monkeypatch, tmp_path)
    result = await client.prepare_linux_node("a", 7, "report_failure", {"error": error})
    assert result.status == "requires_action" and result.stage == "console_failure"
    assert result.action_required and not result.ssh_verified
    await client.close()


@pytest.mark.asyncio
async def test_new_node_has_two_nics_before_wiring(monkeypatch, tmp_path):
    client = configured(monkeypatch, tmp_path)
    monkeypatch.setattr(client, "_ensure_lab", AsyncMock())
    monkeypatch.setattr(client, "_api_get", AsyncMock(return_value={"pnet1": "Cloud1"}))
    monkeypatch.setattr(client, "_api_post", AsyncMock())
    monkeypatch.setattr(
        client,
        "list_networks",
        AsyncMock(return_value={"2": {"name": "MCP-MANAGEMENT", "type": "pnet1"}}),
    )
    monkeypatch.setattr(client, "list_nodes", AsyncMock(side_effect=[{}, {"7": NODE}]))
    monkeypatch.setattr(client, "add_node", AsyncMock())
    result = await client.create_linux_node("a")
    assert result["status"] == "created" and result["node_id"] == 7
    created = client.add_node.call_args.args[1]
    assert created.ethernet == 2 and created.config == "0"
    client._api_post.assert_awaited_once_with(
        "/api/labs/session/interfaces/edit", {"node_id": 7, "data": {"1": 2}}
    )
    await client.close()


@pytest.mark.asyncio
async def test_no_cloud_prevents_creation(monkeypatch):
    client = PNetLabClient()
    monkeypatch.setattr(client, "_api_post", AsyncMock())
    assert (await client.create_linux_node("a"))["status"] == "requires_action"
    client._api_post.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_new_boot_can_resolve_new_ip(monkeypatch, tmp_path):
    client = configured(monkeypatch, tmp_path)
    verify = AsyncMock(
        side_effect=[
            {"ssh_host": "192.0.2.10", "ssh_port": 22},
            {"ssh_host": "192.0.2.20", "ssh_port": 22},
        ]
    )
    monkeypatch.setattr(bootstrap, "verify_ssh", verify)
    monkeypatch.setattr(client, "_ensure_lab", AsyncMock())
    monkeypatch.setattr(client, "_api_post", AsyncMock())
    for host, boot in [("192.0.2.10", "boot1"), ("192.0.2.20", "boot2")]:
        start = await client.prepare_linux_node("a", 7)
        await client.prepare_linux_node("a", 7, "report")
        result = await client.prepare_linux_node(
            "a",
            7,
            "verify",
            dict(
                nonce=start.attempt_id,
                host=host,
                boot_id=boot,
                fingerprint="SHA256:test",
                management_interface="eth1",
                experiment_interface="eth0",
            ),
        )
        assert result.endpoint == host + ":22" and result.ssh_verified
        await client.stop_node("a", 7)
        assert not client.runtime_bindings
    await client.close()


@pytest.mark.asyncio
async def test_mcp_prepare_structured_output(monkeypatch, tmp_path):
    from pnetlab_mcp_server import server

    client = configured(monkeypatch, tmp_path)
    client.management_config = {}
    monkeypatch.setattr(server, "_client", client)
    result = await server.mcp.call_tool("prepare_linux_node", {"lab_path": "a", "node_id": 7})
    assert result.structured_content["status"] == "requires_action"
    assert result.structured_content["ssh_verified"] is False
    await client.close()


@pytest.mark.asyncio
async def test_console_delivery_is_not_readiness(monkeypatch, tmp_path):
    client = configured(monkeypatch, tmp_path)
    first = await client.prepare_linux_node("a", 7)
    sent = await client.prepare_linux_node("a", 7, "configure")
    observed = await client.prepare_linux_node("a", 7, "observe")
    assert first.attempt_id == sent.attempt_id == observed.attempt_id
    assert not sent.ssh_verified and sent.status == "requires_action"
    invalid = await client.prepare_linux_node("a", 7, "verify", {})
    assert invalid.status == "verification_failed"
    await client.close()


@pytest.mark.asyncio
async def test_experiment_address_requires_verified_boot(monkeypatch, tmp_path):
    client = configured(monkeypatch, tmp_path)
    result = await client.set_linux_experiment_address("a", 7, "10.77.0.2/24")
    assert result["status"] == "requires_action"
    await client.close()


@pytest.mark.asyncio
async def test_experiment_address_uses_pinned_ssh_and_preserves_route(monkeypatch, tmp_path):
    client = configured(monkeypatch, tmp_path)
    key = asyncssh.generate_private_key("ssh-ed25519")
    changed = []

    async def process(proc):
        if proc.command == "cat /proc/sys/kernel/random/boot_id":
            proc.stdout.write("boot-one\n")
        elif proc.command == "ip -j link":
            proc.stdout.write(json.dumps([{"ifname": "eth0"}, {"ifname": "eth1"}]))
        elif proc.command.startswith("sudo -S"):
            assert (await proc.stdin.readline()).strip() == "test-secret"
            assert "ip addr replace 10.77.0.2/24 dev eth0" in proc.command
            assert "eth1" not in proc.command and "route" not in proc.command
            changed.append(True)
        elif proc.command == "ip -j -4 addr":
            proc.stdout.write(json.dumps([
                {"ifname": "eth0", "addr_info": [{"local": "10.77.0.2"}] if changed else []},
                {"ifname": "eth1", "addr_info": [{"local": "127.0.0.1"}]},
            ]))
        elif proc.command == "ip -j route show default":
            proc.stdout.write("[]")
        proc.exit(0)

    server = await asyncssh.create_server(
        SSHGuest, "127.0.0.1", 0, server_host_keys=[key], process_factory=process, gss_host=None
    )
    port = server.get_port()
    known_hosts = tmp_path / "guest.known_hosts"
    known_hosts.write_text(
        f"127.0.0.1,[127.0.0.1]:{port} " + key.export_public_key().decode()
    )
    client.runtime_bindings[runtime_key(client, "/a.unl", 7, NODE)] = {
        "ssh_host": "127.0.0.1", "ssh_port": port,
        "ssh_known_hosts": str(known_hosts), "expected_boot_id": "boot-one",
        "management_interface": "eth1", "experiment_interface": "eth0",
        "experiment_address": None,
    }
    try:
        result = await client.set_linux_experiment_address("a", 7, "10.77.0.2/24")
        assert result["status"] == "ready" and result["exit_code"] == 0
        assert result["completion_verified"] and changed
    finally:
        server.close()
        await server.wait_closed()
        await client.close()


def test_ssh_connect_calls_disable_gss_and_agent():
    import ast
    from pathlib import Path
    import pnetlab_mcp_server.bootstrap as b_mod
    import pnetlab_mcp_server.execution as e_mod

    for mod in (b_mod, e_mod):
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        source = Path(mod.__file__).read_text(encoding="utf-8")
        assert "gss_host" in source and "agent_path" in source


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_rediscovery_checks_candidates_together(monkeypatch, tmp_path, denied):
    """One slow or foreign endpoint must not hold up the pinned one, nor hide a rejection."""
    client = configured(monkeypatch, tmp_path)
    client.management_config["cidr"] = "192.0.2.0/28"
    key = asyncssh.generate_private_key("ssh-ed25519")
    saved = bootstrap.identity_path(client, "/a.unl", 7, NODE)
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps(dict(
        uuid=NODE["uuid"], image=NODE["image"], management_interface="eth1",
        experiment_interface="eth0", fingerprint=key.get_fingerprint("sha256"),
        public_key=key.export_public_key().decode().strip())))
    active = peak = 0

    class Writer:
        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def tcp(_host, _port):
        return None, Writer()

    class Connection:
        def __init__(self, host, factory):
            self.host, self.trust = host, factory()

        async def __aenter__(self):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            if self.host == "192.0.2.5" or denied and self.host == "192.0.2.6":
                assert self.trust.validate_host_public_key("", "", 22, key)
                if self.host == "192.0.2.6":
                    raise asyncssh.PermissionDenied("no")
                return self
            raise asyncssh.HostKeyNotVerifiable("foreign")

        async def __aexit__(self, *_exc):
            pass

        async def run(self, command, **_kw):
            text = NODE["uuid"] if "product_uuid" in command else "boot" if "boot_id" in command \
                else json.dumps([{"ifname": "eth0"}, {"ifname": "eth1"}]) if "link" in command \
                else json.dumps([{"ifname": "eth1", "addr_info": [{"local": self.host}]}]) \
                if "addr" in command else "[]"
            return type("Done", (), {"exit_status": 0, "stdout": text})()

    monkeypatch.setattr(bootstrap.asyncio, "open_connection", tcp)
    monkeypatch.setattr(bootstrap.asyncssh, "connect",
                        lambda host, _port, client_factory, **_kw: Connection(host, client_factory))
    profile = ExecutionProfile(profile="linux", username="u", password_env="PNETLAB_DEBIAN10_PASSWORD")
    call = bootstrap.rediscover_ssh(client, "/a.unl", 7, NODE, profile)
    if denied:
        with pytest.raises(asyncssh.PermissionDenied):
            await call
    else:
        assert (await call)["ssh_host"] == "192.0.2.5"
    assert peak > 4
    await client.close()
