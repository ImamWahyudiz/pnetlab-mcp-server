"""Executed inside the Debian guest via its authenticated console, not on the MCP host.

Only the dedicated management interface is configured. No default route is added.
"""

import json
import os
import pathlib
import shutil
import subprocess
import sys


def run(args, **kwargs):
    return subprocess.run(
        args,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
        **kwargs,
    ).stdout


def main(settings):
    try:
        if os.geteuid() != 0:
            raise RuntimeError("sudo_required")
        devices = json.loads(run(["ip", "-j", "link"]))
        # PCI bus order, not interface names or volatile ifindex, maps QEMU NIC slots.
        devices = sorted(
            [
                row
                for row in devices
                if pathlib.Path("/sys/class/net", row["ifname"], "device").exists()
            ],
            key=lambda row: str(pathlib.Path("/sys/class/net", row["ifname"], "device").resolve()),
        )
        if len(devices) != 2:
            raise RuntimeError("expected_exactly_two_physical_interfaces")
        experiment, management = [row["ifname"] for row in devices]
        if settings["configure"]:
            run(["ip", "link", "set", management, "up"])
            existing = json.loads(run(["ip", "-j", "-4", "addr", "show", "dev", management]))
            has_address = any(
                address.get("scope") == "global"
                for row in existing
                for address in row.get("addr_info", [])
            )
            networkmanager_connection = None
            if has_address and shutil.which("nmcli"):
                networkmanager_connection = run(
                    ["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", management]
                ).strip()
                if networkmanager_connection == "--":
                    networkmanager_connection = None
            if networkmanager_connection:
                run(["nmcli", "connection", "modify", networkmanager_connection,
                     "ipv4.never-default", "yes", "ipv4.ignore-auto-routes", "yes"])
                run(["nmcli", "device", "reapply", management])
            else:
                if shutil.which("nmcli"):
                    run(["nmcli", "device", "set", management, "managed", "no"])
                    config = pathlib.Path("/etc/NetworkManager/conf.d/90-pnetlab-mcp.conf")
                    config.parent.mkdir(parents=True, exist_ok=True)
                    config.write_text(
                        "[keyfile]\nunmanaged-devices=interface-name:" + management + "\n"
                    )
                if not shutil.which("dhclient"):
                    raise RuntimeError("dhclient_missing")
                # A custom DHCP hook deliberately ignores router and DNS options.
                hook = pathlib.Path("/usr/local/libexec/pnetlab-mcp-dhcp.py")
                hook.parent.mkdir(parents=True, exist_ok=True)
                hook.write_text("""#!/usr/bin/python3
import ipaddress, os, subprocess
if os.environ.get('reason') in ('BOUND', 'RENEW', 'REBIND', 'REBOOT'):
    address = os.environ['new_ip_address'] + '/' + os.environ['new_subnet_mask']
    cidr = str(ipaddress.IPv4Interface(address))
    subprocess.run(['ip', 'addr', 'replace', cidr, 'dev', os.environ['interface']], check=True)
""")
                hook.chmod(0o700)
                unit = pathlib.Path("/etc/systemd/system/pnetlab-mcp-management.service")
                unit.write_text(
                    "[Unit]\nDescription=PNETLab MCP management DHCP (address only)\n"
                    "After=network.target\n\n[Service]\nType=simple\n"
                    "ExecStart=" + shutil.which("dhclient") + " -4 -d -1 -sf "
                    + str(hook) + " -pf /run/pnetlab-mcp-dhclient.pid -lf "
                    "/var/lib/dhcp/pnetlab-mcp-dhclient.leases " + management + "\n"
                    "Restart=on-failure\nRestartSec=5\n\n[Install]\n"
                    "WantedBy=multi-user.target\n"
                )
                run(["systemctl", "daemon-reload"])
                run(["systemctl", "enable", "pnetlab-mcp-management.service"])
                if not has_address:
                    run(["systemctl", "start", "pnetlab-mcp-management.service"])
                    import time
                    for _ in range(20):
                        current = json.loads(run(["ip", "-j", "-4", "addr", "show",
                                                  "dev", management]))
                        if any(a.get("scope") == "global" for row in current
                               for a in row.get("addr_info", [])):
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError("management_dhcp_no_address")
            # A pre-existing DHCP lease may have installed a default route.
            routes = json.loads(run(["ip", "-j", "route", "show", "default"]))
            for route in routes:
                if route.get("dev") == management:
                    run(["ip", "route", "del", "default", "dev", management])
            if not shutil.which("sshd") and not pathlib.Path("/usr/sbin/sshd").exists():
                try:
                    run(["apt-get", "update"])
                    run(
                        ["apt-get", "-y", "install", "openssh-server"],
                        env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
                    )
                except (subprocess.SubprocessError, OSError):
                    raise RuntimeError("openssh_install_failed_check_package_access") from None
            run(["ssh-keygen", "-A"])
            run(["systemctl", "enable", "--now", "ssh"])
        addresses = json.loads(run(["ip", "-j", "-4", "addr"]))

        def address_for(interface):
            for row in addresses:
                if row["ifname"] == interface:
                    return [a["local"] for a in row["addr_info"] if a["scope"] == "global"]
            return []

        management_addresses = address_for(management)
        if len(management_addresses) != 1:
            raise RuntimeError("management_ipv4_missing_or_ambiguous")
        defaults = json.loads(run(["ip", "-j", "route", "show", "default"]))
        if any(row.get("dev") == management for row in defaults):
            raise RuntimeError("management_default_route_present_remove_before_probing")
        try:
            run(["systemctl", "is-active", "ssh"])
        except subprocess.SubprocessError:
            raise RuntimeError("ssh_service_inactive_run_configure") from None
        fingerprint = run(
            ["ssh-keygen", "-lf", "/etc/ssh/ssh_host_ed25519_key.pub", "-E", "sha256"]
        ).split()[1]
        data = dict(
            nonce=settings["nonce"],
            host=management_addresses[0],
            fingerprint=fingerprint,
            boot_id=pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            management_interface=management,
            experiment_interface=experiment,
            experiment_address=next(iter(address_for(experiment)), None),
        )
        pathlib.Path("/run/pnetlab-mcp-bootstrap.json").write_text(json.dumps(data))
        print("\nMCP_BOOTSTRAP_REPORT")
        for key, value in data.items():
            print(key + "=" + str(value))
        print("MCP_BOOTSTRAP_END")
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        # Never print subprocess stdout/stderr or credentials.
        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print("MCP_BOOTSTRAP_ERROR=" + reason)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))
