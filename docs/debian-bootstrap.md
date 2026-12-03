# Debian10 discovery and SSH bootstrap

`linux-debian-10` uses the same guest credential profile across labs and node IDs.
Credentials are read from `PNETLAB_DEBIAN10_USERNAME` and
`PNETLAB_DEBIAN10_PASSWORD` in the local, ignored `.env`. Startup loads `.env`
without overriding process environment. Set `PNETLAB_ENV_FILE` to an absolute
path when launching MCP from another working directory. `.env.example` contains
placeholders. Restart the MCP process after changing startup settings or this code.

Profile fields merge in this order (last wins): template, built-in Debian image
defaults, configured image, legacy per-node entry, `nodes` per-node entry.
An explicit `username` replaces `username_env`, and vice versa. Set
`password_env: null` when overriding an image to use key-only authentication.
Existing `{ "/lab.unl": { "7": { ... } } }` files remain supported. See
[`execution-profiles.example.json`](../execution-profiles.example.json).

## Deployment prerequisites

Configure `PNETLAB_MANAGEMENT_NETWORK_TYPE` once, for example `pnet1`, **only
after the operator has identified the corresponding host bridge/cloud and
verified the route from the MCP machine**. The cloud needs DHCP for this version.
An available type in `/api/list/networks` is not proof of reachability. Neither
`nat0` nor `pnet0` is selected automatically. A routed management subnet also
needs a return path from the guest which does not replace the experiment default
route; this version does not automatically install such a route.

`PNETLAB_MANAGEMENT_NETWORK_NAME` defaults to `MCP-MANAGEMENT`. Every lab reuses
or creates a network with that name and the deployment's configured type.
`PNETLAB_KNOWN_HOSTS_DIR` defaults to ignored `artifacts/ssh-hosts`.

The guest must have Python 3, `ip`, and `sudo`. It needs `dhclient` only when
the management NIC has no address and NetworkManager has not already obtained
one. Bootstrap can install
`openssh-server` if apt access works, then enable its service. Debian10 package
repositories may need operator maintenance; bootstrap never rewrites apt sources.
Guest sudo is independent of the PNETLab account's admin/non-admin role.

## Tool sequence

1. Call `discover_linux_nodes()` to enumerate the authenticated account's folder.
   Traverse returned folders using `folder`, choose a lab, then call
   `discover_linux_nodes(lab_path)`. Multiple image matches return `select_node`
   with names and IDs; explicitly select the source node. IDs are only local to
   their current lab and session.
2. For a new node, call `create_linux_node(lab_path, name)`. It creates a **stopped**
   QEMU guest with two NICs from the start, connects NIC index 1 to management,
   and leaves NIC index 0 for the experiment. Wire NIC 0 using the normal topology
   workflow and start the node. It never calls `nodes/edit` or changes an old node.
   A failed mutation can leave partial resources; inspect the returned node ID
   and inventory before retrying.
3. Call `prepare_linux_node(lab_path, node_id)` (`action="inspect"`). It checks
   running state, two NICs, management network type and network separation.
   Existing one-NIC nodes return an action requirement without stop/wipe/edit.
4. Inspect the returned VNC screenshot. This is a **console-assisted state
   machine**, not unattended OCR. An agent capable of viewing images selects
   `login_username` / `login_password` at the matching prompt, then
   `open_terminal` on an unlocked Debian desktop. Credentials are looked up
   locally, not passed in tool arguments. Do not send a password at a shell prompt.
5. At a shell prompt select `configure`; supply `sudo_password` only when the
   sudo prompt is visibly requesting it. Use `observe` while setup runs, including
   after a timeout. Never blindly replay a timed-out command. Use `report` for an
   already configured guest. The helper identifies the two physical NICs by PCI
   order (experiment first, management second); customized QEMU PCI layouts are
   outside this automatic mapping's supported scope.
6. Transcribe the visible `MCP_BOOTSTRAP_REPORT` into `console_report` and call
   `action="verify"`. Fields: `nonce`, `host`, `fingerprint`, `boot_id`,
   `management_interface`, `experiment_interface`, `experiment_address` (JSON
   null if the console says None). The report is usable for ten minutes and must
   match the current attempt. Host-key fingerprint must come from this trusted
   console, never from an unverified network scan.
7. Verification pins the Ed25519 fingerprint during SSH handshake, compares the
   report and live boot ID, checks interface addresses and the default route,
   and requires successful SSH commands with exit status 0. Only then does it
   write a dedicated `known_hosts` entry and return `status="ready"` and
   `ssh_verified=true`. Console delivery alone never means success.
8. Run `execute_command` or `probe_host`. Experiment interface/address come from
   the verified runtime mapping, or explicit source arguments for legacy nodes.
   Ping binds both interface and source; TCP uses `SO_BINDTODEVICE` and source
   `bind()`. Prepared Debian TCP probes use sudo with the guest password delivered
   through SSH stdin, never in command text. There is no unbound fallback when
   sudo or interface binding fails. No broad sudoers rule or Python capability
   is installed. `refused`/`timeout` are observations, not automatic ACL verdicts.
9. After reboot/wipe/recreation, repeat preparation and verification. Lifecycle
   calls invalidate runtime endpoints; every command using a discovered endpoint
   checks the boot ID before sending the requested command. A changed boot or
   failed SSH attempt removes the binding. IP addresses are not written to profile
   configuration. Runtime keys include server, account, lab, lab session, node
   session, node ID and image.

Bootstrap modifies only the dedicated management NIC. When NetworkManager
already has an address, its connection is set to `ipv4.never-default=yes` and
reapplied. If the NIC has no address, a `dhclient` hook obtains one without
installing a management default route or DNS settings. The helper does not
replace the experiment default route. Preparation must be repeated after a
guest reboot because the endpoint and boot identity can change. The known-hosts
files are trust records, not an endpoint-discovery cache.

## Actionable failures

The response includes `status`, `stage`, `action_required`, and optionally a
console screenshot. If a console failure is visible, call `report_failure` with
`console_report={"error": "..."}` to record a specific action requirement:

| Error | Required action |
| --- | --- |
| `login_failed` | Check guest credentials and login screen |
| `sudo_denied` | Grant the guest account suitable sudo rights |
| `dhclient_missing` | Install isc-dhcp-client in the guest image |
| `management_networkmanager_connection_missing` | Inspect the active NetworkManager connection for NIC 1 |
| `management_ipv4_missing_or_ambiguous` | Check DHCP and NIC 1 wiring |
| `openssh_install_failed_check_package_access` | Fix package access or preinstall SSH |
| `ssh_service_inactive_run_configure` | Configure/inspect the SSH service |
| `management_default_route_present_remove_before_probing` | Remove management default, preserve experiment routing |
| `console_unavailable` | Check console authorization/connectivity |

These reports are console observations, not verified network evidence. SSH
authentication failure, host-key mismatch, stale evidence, API permissions and
timeouts never produce `ready`. Account permissions are enforced by PNETLab for
both admin and non-admin accounts; no server-root SSH account is needed.

## Validation and remaining live acceptance

Offline tests use a real local SSH server for credential checks, host-key pinning,
stdout/exit status, boot identity, address validation, sudo stdin, and preventing
management-sourced probes. API stubs cover discovery, per-node precedence,
two-NIC creation, existing-node preservation and lifecycle invalidation. The
reboot/new-IP workflow is additionally covered with a mocked verifier; this is
not a substitute for live PNETLab acceptance.

Live trial on 2026-10-07 with the non-admin account created
`/24106050062/praktikum/MCP-Cloud-Trial-20261007-133328.unl`, a two-NIC Debian
node, and a `pnet0` management cloud. The node booted, the Debian guest login
succeeded, and `sshd` was active. DHCP on management `ens4` sent repeated
`DHCPDISCOVER` for 45 seconds and received no offer, so there is no proven SSH
endpoint. The full acceptance sequence remains **incomplete**: SSH command,
experiment ping/TCP, reboot and rediscovery were not run. Existing Praktikum 3
and 4 labs were not stopped, wiped or rewired. The trial lab is retained for
further checks. Before using pnet0 for deployment, its address allocation or a
known safe static allocation and return route must be established.

Two lightweight VPCS probes in the same trial lab also requested DHCP on
`pnet1` and `pnet2`; both still reported `0.0.0.0`. This says only that these
three observed cloud paths yielded no lease in the trial. A `pnet3` trial could
not yield a verdict because the VPCS Guacamole console closed before its IP
output was captured. `pnet4`–`pnet9` were not tested. None of this proves that
static addressing is unavailable. Trial nodes 1, 2 and 3 were stopped after
the checks; the lab remains saved.
The VNC bootstrap command is split into short lines and checks the complete
payload hash before execution, after a single long VNC line was visibly garbled
in the first trial.

PNETLab endpoint shapes were checked against the upstream
[`api.php`](https://github.com/pnetlab/pnetlab_main/blob/main/api.php):
`/api/list/networks`, session `networks/add`, and session `interfaces/edit`.

On the user's local PNETLab 192.168.202.131, a later temporary lab proved the
management bridge reachable. A Debian guest booted under QEMU TCG, the updated
bootstrap returned exit 0 and a 192.168.202.133 SSH endpoint, and MCP stdio
returned verified SSH stdout/exit status and 2/2 experiment-interface ping
replies. The separate local VM lacks `/dev/kvm`; normal KVM-backed Debian start
still requires nested virtualization. See the 2026-10-08 validation snapshot in
`text-execution.md`.
