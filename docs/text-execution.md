# Text execution and network evidence

## Acceptance status (2026-10-08)

Use these labels consistently: **live verified** means the result came from an
MCP call against the temporary PNETLab lab; **offline verified** means an
automated local test only; **open** means the required live evidence is missing.
An API acknowledgment, console screenshot, or command dispatch is never a
network PASS. The caller must retain the structured result and its evidence log.

| Original requirement | Status | Evidence and remaining acceptance condition |
| --- | --- | --- |
| Raw command text, node/command identity, timestamp, duration, execution status and timeout phase | **Live verified for Cisco and Debian SSH** | Cisco `show version` and complete `show running-config` returned verified echo/prompt; Debian previously returned SSH stdout and exit 0. Serial console has combined transcript and no process exit code. Timeout/disconnect remain inconclusive. |
| Active running-config | **Live verified for Cisco** | MCP `get_running_config` reached `end`; reset flow read back startup-config and then verified the active hostname. Other device families are not implied. |
| Host ping and TCP/22 from the experiment source | **Live verified** | MCP `probe_host` returned ping 2/2 and TCP/22 `connected` from Debian ens3/10.77.0.2 to Cisco 10.77.0.1, each with SSH exit 0 and an evidence log. |
| Lab/node discovery, changing IDs, admin and non-admin permissions | **Live verified for inventory and cross-process rediscovery; reboot rerun open** | MCP listed authorized labs, selected Debian candidates and exact node IDs; a non-admin denial was reported explicitly. A new MCP process rediscovered Debian by pinned host key without a configured guest IP. The final stop/start rediscovery run could not start the stopped guest because automatic approval review hit its usage limit. |
| Exact image identity/version | **Identifier live verified; measurement partly open** | MCP listed exact installed image identifiers; Cisco `show version` returned IOS 15.7(3)M2. Debian/Alpine file hashes were measured through root SSH, outside MCP. `list_image_details` deliberately leaves checksum/runtime version null. |
| Push, stop/wipe/boot, readiness acknowledgment, timeout and evidence log | **Live verified for Cisco** | MCP reset flow checked each acknowledgment, startup-config readback, running status and CLI readiness; JSON evidence was saved. Protocol convergence still needs a lab-specific assertion. |
| Automatic Debian SSH preparation | **Live verified on current boot; post-reboot rerun open** | Batched VNC bootstrap obtained a fresh console report; `prepare_linux_node` verified SSH, host key, boot ID, interfaces and route. `rediscover` then found the endpoint from a new MCP process using the pinned key and configured CIDR. Final stop/start rediscovery remains untested due the approval limit. |

The next acceptance run should start the stopped Debian node, wait for guest
SSH, call `prepare_linux_node(action="rediscover")`, and confirm a new boot ID
and successful SSH command. Reapply the experiment address through MCP before
probing if the guest reboot cleared it. Keep management traffic separate from
the experiment interface.

The new tools return MCP structured content (also rendered as text by MCP clients).
Existing screenshot and send-only tools remain available. No OCR is used.

## Tools

| Tool | Inputs | Result |
| --- | --- | --- |
| `execute_command` | `lab_path`, `node_id`, `command`, `timeout_seconds=30`, `transport="auto"` | `CommandResult` |
| `run_commands` | `lab_path`, `node_ids`, `commands`, `timeout_seconds=60` | Per node and command: cleaned output, status and `log_path` of the full evidence |
| `get_running_config` | `lab_path`, `node_id`, `timeout_seconds=60` | Cisco `show running-config` evidence; never exports to startup-config |
| `probe_host` | `lab_path`, `node_id`, IP `target`, `kind="ping"` or `"tcp"`, `port=22`, `count=3`, `timeout_seconds=15` | Source identity, observation and nested command evidence |
| `list_image_details` | Optional `template` (empty means all installed templates) | Exact default/available image identifiers plus original image option schema |
| `reset_push_boot_node` | `lab_path`, `node_id`, `config`, `readiness_command`, `expected_text`, `timeout_seconds=300` | Explicit stop → wipe → push/readback → start → status/CLI readiness evidence |
| `prepare_linux_node` | `lab_path`, `node_id`, staged console action or `rediscover` | Verified Debian management SSH binding; `rediscover` scans only the configured CIDR using a previously pinned host key |
| `set_linux_experiment_address` | `lab_path`, `node_id`, IPv4 `cidr`, `timeout_seconds=45` | Sets only the verified experiment NIC over SSH and checks the address and management route |

`list_labs()` now uses the authenticated account's current workspace folder.
An explicit `folder="/"` still requests the global root and can be denied by
PNETLab. Folder requests use `/api/folders?path=...`, including subfolders.
This respects PNETLab workspace permissions. `get_lab` reads one atomic topology
snapshot, including node image, console metadata, session, and interfaces.

Both admin and non-admin accounts use the same client and tools. There is no
hardcoded username or local role override: PNETLab authorizes each request.
An admin can explicitly request `/` or another folder allowed by the server;
omitting the folder still uses that account's current folder, even for admins.
Non-admin accounts use their permitted workspace paths. A denied execution
returns `permission_denied`, without sending a device command or switching to
another account. Administrative operations can still be denied by the server;
their availability is not implied by being listed as an MCP tool.
Use a dedicated account for either role to avoid session conflicts. Changing
`PNETLAB_USERNAME`/`PNETLAB_PASSWORD` requires restarting the MCP process.
Console-port timeouts are connectivity observations, not proof of a role restriction.

## Configure and start

Install with `uv sync --extra dev` or `pip install -e '.[dev]'` on Python 3.11 or newer.
The server uses the MCP Python SDK 2.
Restart the MCP server process after installation so it advertises the new tools.
Merely editing this checkout does not reload an already-running connector.

Set these environment variables on the MCP process:

```text
PNETLAB_EXECUTION_PROFILES=/absolute/path/to/execution-profiles.json
PNETLAB_EXECUTION_LOG_DIR=/absolute/path/to/execution-logs
```

Copy `execution-profiles.example.json` to `execution-profiles.json`, replace the
lab/node identifiers and SSH settings, and remove unused sample entries. Keys are
normalized lab paths (leading slash and `.unl`) and string node IDs. Profiles are
read at server startup. Passwords are references to environment variables, never
literal password fields. If a console is already authenticated, no login profile
is necessary. Optional `console_host` overrides only the advertised hostname
(for NAT); the console port still comes from node metadata, not arithmetic.

Supported automatic profiles are Cisco IOL/IOS/IOS-XE, VPCS, and Linux/Docker.
Docker still needs a real image and configured SSH service. Windows and unknown
templates return `unsupported`; they remain visible in inventory. Linux uses an
explicit SSH management endpoint even when its PNETLab console is VNC. Do not set
`profile="cisco"` on unrelated devices: this selects Cisco prompt semantics.

SSH verifies host keys using `ssh_known_hosts` or the standard known-hosts file.
Set `PNETLAB_MANAGEMENT_CIDR` once to the reachable management subnet (at most
256 addresses) to enable `prepare_linux_node(action="rediscover")` after the
first trusted console bootstrap. The saved identity contains the host public
key, node UUID, image and interface names, not a permanent guest IP. A missing,
changed or ambiguous identity never yields `ready`.
The management connection must remain reachable during the ACL experiment. A
failure to reach this management endpoint is an execution failure, not evidence
about the tested destination. Linux probes require `ping` or `python3` (TCP) in
the guest. The separate `prepare_linux_node` flow can configure a selected
Debian guest after trusted VNC login; `execute_command` itself never changes it.

## Interpret results

- `status="completed"` and `completion_verified=true` indicate the transport's
  completion criterion was observed, **not that an assurance assertion passed**.
- Telnet captures a combined `raw_output` transcript after command dispatch.
  `output` removes terminal ANSI/echo/pagination/prompt formatting. `stdout`,
  `stderr`, and `exit_code` are null because serial consoles do not provide these
  channels. `completion_method="command_echo_and_prompt"` identifies a prompt
  observation, not a process exit status. A detected Cisco CLI error sets
  `command_success=false`; otherwise console success remains unknown (`null`).
- SSH preserves `stdout`, `stderr`, `exit_code`, and `exit_signal` independently.
  `raw_output` and `output` contain stdout; stderr is not falsely interleaved.
  A nonzero exit code can still have `status="completed"`.
- `session_id` is the lab session; `node_session_id` is the distinct console/node
  session from PNETLab. Both accompany node name, image, template and endpoint.
- `command_sent=true` conservatively means dispatch was attempted and delivery
  is possible. Never retry blindly after timeout or disconnect. Commands are
  never automatically replayed by this execution path.
- The deadline includes queueing, inventory, authentication and execution;
  `timeout_phase` identifies where it expired. Partial output is returned.
  Closing a console or SSH connection does **not** guarantee the remote command
  terminated. Caller cancellation also closes resources and records evidence.
- Output is limited to 4 MiB of decoded UTF-8 text across captured streams;
  exceeding it produces `output_limit`, `truncated=true`, and no verified completion.
- One command per `execute_command` call, without control characters/newlines. Supported Cisco
  calls start in exec mode and automatically request `enable` when needed;
  configuration-mode consoles are rejected. Interactive dialogs, configuration
  mode transitions and commands which change the hostname are not supported by
  this prompt-based operation. Use the existing interactive tools for them.

All public client operations share a reentrant session lock. This serializes new
and old tools within one client so another call cannot switch the bound lab or
use its console halfway through an operation. It cannot lock browser consoles,
other processes or another client sharing the PNETLab account. Use a dedicated
account and close competing console connections; do not reset a node to take over.

### Several commands or nodes: `run_commands`

- Only `show`, `ping` and `traceroute` with a literal target are accepted, plus
  the IOS filters `include`, `exclude`, `begin`, `section` and `count`. Probe
  options are bounded (`repeat`/`-c` up to 99, `timeout` up to 9). Pipes that write
  a file, filesystem arguments such as `flash:`, control characters and anything else reject the whole call before
  a connection is opened.
- Cisco and VPCS only. A Linux node is reported as `unsupported`; use
  `execute_command` for it.
- Up to ten nodes run at the same time, each over one console session, with at most
  200 commands per call. `timeout_seconds` covers the whole call.
- A node stops at its first command that does not complete, because late output
  could be mistaken for the next answer. Its remaining commands are `cancelled`
  with `command_sent=false`. Other nodes continue.
- `status="partial"` means at least one command did not complete, was truncated or
  returned a CLI error. `log_path` holds the same `CommandResult` evidence that
  `execute_command` returns, including `raw_output`.
- An uncertain mutation, also one from another process, stops further sends.

Each command writes a UUID-named JSON file under `PNETLAB_EXECUTION_LOG_DIR`
(default `artifacts/executions` in the MCP working directory). A direct Python
client must pass `execution_log_dir` to enable persistence. `log_error` is explicit
if storage fails. Configured passwords used during execution are redacted. Command
and configuration output can contain other sensitive device data; these logs are
local evidence and are gitignored, not automatically published.

## Probe observations and adapter usage

Probe traffic originates in the selected Linux guest, never on the MCP server.
Targets must be IPv4/IPv6 literals. TCP connects and closes without authenticating
to the target service. Outcomes distinguish `connected`, `refused`, `timeout`,
`unreachable`, and execution failures. ICMP reports sent/received packet counts
and `reachable` (at least one reply) or `no_reply`; the evaluator decides whether
partial loss satisfies its requirement. A TCP timeout alone does not prove an
ACL rule caused the drop.

Adapters should consume MCP `structuredContent`, preserve the result as evidence,
and evaluate only complete, non-truncated observations. Treat execution failures,
unverified output, unsupported profiles, and missing required logs as inconclusive
rather than PASS. For Cisco, parse the expected command output rather than treating
the returning prompt as a semantic success. For probes, use the nested execution
result and the observation together. The MCP package does not change the external
research evaluator or its schemas.

Inventory filenames are identifiers, not measured OS versions or cryptographic
fingerprints. `runtime_version` and `checksum` are null until separately verified.
Use `show version` to obtain runtime evidence; no image hashing is invented.

`reset_push_boot_node` acts only when explicitly called for a selected node.
It requires startup-config enabled, checks each PNETLab acknowledgment, reads
the stored config back, waits for running status, then requires verified CLI
output containing caller-supplied `expected_text`. It records each stage and
its command evidence. The expected text proves only the chosen readiness
condition; the evaluator must still check protocol convergence separately.
VPCS is unsupported because it ignores startup-config. A mismatch or timeout
stops the sequence and reports the last completed stage; it never reports ready
from an API acknowledgment alone.

## Verification

```text
python -m pytest
python tests/live_text_preflight.py
python tests/live_text_preflight.py --commands
```

The default pytest suite is only `tests/offline`: local fake Telnet/SSH endpoints
and HTTP mocks. Legacy scripts in `tests/` may mutate live labs and are deliberately
excluded from default discovery; do not run `pytest tests` indiscriminately.
The live preflight loads `.env` without displaying credentials, checks workspace
and image inventory, and reads the already-bound session. `--commands` additionally
runs Cisco `show version`/`show running-config` and VPCS `show ip` on existing running
nodes. It never creates a lab, starts/stops/wipes a node, or exports startup-config.
Use `--folder /your/account` to inspect a specific permitted workspace folder.
With `--commands`, failed executions produce a nonzero process exit code.

### Validation snapshot — 2026-10-07

- 24 offline tests passed on Python 3.11 with MCP 1.30.0, telnetlib3 4.0.3,
  and AsyncSSH 2.24.1. New modules/tests pass Ruff; source compilation and
  `git diff --check` pass. Unrelated existing lint findings remain in legacy code.
- Live HTTP inventory returned `praktikum 3.unl` and `praktikum 4.unl` from the
  account folder, image choices (including multiple IOL filenames), and ten nodes
  in the current session. Global `/` is forbidden for this account; explicit
  authorized folder requests and its subfolder succeeded.
- Live Cisco and VPCS connection attempts timed out at `connect` on the metadata
  console ports 30041 and 30048. Both returned `command_sent=false` and
  `completion_verified=false`, with JSON evidence under `artifacts/executions`.
  Therefore live CLI completion and running-config capture remain **unverified**.
- No Linux SSH management profile was available. Linux SSH transport is tested
  against a local SSH server and probe parsing is tested offline; actual guest
  ping/TCP reachability remains **unverified**.
- Transport wheels were fetched from official PyPI with SHA256 verification
  because the `uv` downloader timed out; installed dependency compatibility was
  checked. The pre-existing untracked `uv.lock` was not replaced or regenerated.

Primary references: [PNETLab API routes](https://github.com/pnetlab/pnetlab_main/blob/main/api.php),
[node metadata](https://github.com/pnetlab/pnetlab_main/blob/main/includes/api_nodes.php),
[Telnet wrapper](https://github.com/pnetlab/pnetlab_wrapper/blob/main/qemu_wrapper.c),
[telnetlib3](https://telnetlib3.readthedocs.io/en/latest/api/client.html), and
[AsyncSSH](https://asyncssh.readthedocs.io/en/latest/api.html).

### Validation snapshot — 2026-10-08, local PNETLab 192.168.202.131

- MCP stdio discovery listed the temporary lab, found both Debian candidates,
  and returned exact PNET image identifiers `linux-debian-10` and
  `linux-alpine-base-3-20-3`. Runtime versions and image checksums remain
  unmeasured by the API.
- The temporary Debian-TCG node booted because this PNET VM lacks `/dev/kvm`.
  The default KVM node did not stay running; normal image boot requires nested
  virtualization. Only the temporary smoke lab was used.
- The updated guest bootstrap ran on Debian with `configure=true`: exit 0,
  SSH host fingerprint and boot ID returned, management IP 192.168.202.133,
  and no management default route. Its NetworkManager DHCP path needs no
  `dhclient` when an address is already active.
- Through MCP stdio, `execute_command` returned stdout `mcp-verified`, exit 0,
  verified completion and a JSON evidence log. VPCS console command set
  10.77.0.1/24, then MCP `probe_host` from Debian ens3/10.77.0.2 got 2/2
  replies and exit 0. A prior no-reply outcome before VPCS configuration was
  correctly reported as a negative observation, not transport failure.
- Both Debian/VPCS test nodes were stopped afterward. Cisco acceptance was
  pending at the time of this snapshot and was completed later the same day.
- A separate read-only root SSH check measured the installed QEMU base files:
  Debian `linux-debian-10/virtioa.qcow2` (1,402,273,792 bytes), SHA-256
  `6de6af5c7f8a196458bb1c5b73a697d4b8f0c1613e8ad3546d7a204159ca320c`;
  Alpine `alpine-base-3-20-3/virtioa.qcow2` (73,400,320 bytes), SHA-256
  `58a0c710dd94856332f188fd557939334ec7c4f2fd74b6ca78515f11692b4418`.
  The PNET template exposes Alpine through a `linux-alpine-base-3-20-3`
  symlink. These hashes identify the exact installed files; they do not prove
  guest OS version. MCP `list_image_details` remains API-only and reports
  `runtime_version`/`checksum` as null rather than pretending to measure them.

### Cisco IOL live acceptance — 2026-10-08

- Two locally supplied IOL images were installed and identified by MCP
  `list_image_details` under template `iol`. The L3 image
  `i86bi_Linux-L3-AdvEnterpriseK9-M2_157_3_May_2018.bin` booted in the
  temporary lab. Live `show version` reported IOS 15.7(3)M2.
- The first boot exposed IOS's initial configuration dialog. `execute_command`
  now reports that as `unsupported` before sending the requested command;
  explicit reset orchestration recognizes that exact prompt and declines the
  dialog once. It will not repeatedly poll an action requirement.
- IOS pagination initially caused a misleading first-page result. The adapter
  now sends `terminal length 0` before the requested Cisco command. Live
  `get_running_config` returned the complete configuration through `end`,
  with verified command echo and prompt. A serial console still cannot provide
  a process exit code, stdout and stderr as separate streams.
- `reset_push_boot_node` succeeded through stop, wipe, startup-config push and
  readback, start, running status, initial-dialog handling, and verified
  running-config containing `hostname MCP-IOL-TEST`. Its evidence was saved
  under `artifacts/executions`. The Cisco test node was stopped afterward.
- The earlier Debian experiment ping and TCP/22 timeout observations remain
  valid. A positive TCP/22 probe across two separate experiment nodes has not
  been performed; it needs a target with SSH enabled on the experiment link.

### Follow-up acceptance — 2026-10-08

- MCP reset/push/boot configured the temporary Cisco L3 node as an SSH target
  at 10.77.0.1/24 on its experiment link. A subsequent MCP `show ip ssh`
  returned `SSH Enabled - version 1.99` after an RSA key was generated.
- Debian booted and accepted the image-profile login, but its prior management
  SSH address was no longer reachable. A fresh VNC login reached the desktop;
  Guacamole then closed the console connection with policy code 797 while the
  guest report was being sent. The adapter now returns `connection_error` with
  an explicit console-recovery action for this WebSocket failure.
- Because a fresh endpoint and host key could not be verified, no new Debian
  SSH command or positive TCP/22 probe was claimed. Both temporary nodes were
  stopped through MCP. The full offline suite passed (62 tests), and Ruff
  passed on the changed execution/bootstrap/orchestration and live scripts.

### MCP-only completion run — 2026-10-08

- The Debian VNC bootstrap succeeded when long guest input was split across
  Guacamole sessions. The console reported the new DHCP address `.134`; MCP
  SSH verification matched its host key, boot ID, interfaces and routes, then
  returned `ready`. A verified MCP `execute_command` returned stdout and exit 0.
- `set_linux_experiment_address` configured Debian ens3/10.77.0.2/24 over the
  verified MCP SSH binding, with exit 0 and no management default route.
  `probe_host` then returned ping `reachable` (2/2) and TCP/22 `connected` to
  Cisco 10.77.0.1, both with verified SSH exit 0. TCP evidence:
  `artifacts/executions/69235946-d414-4726-bb5b-c714e4fb7647.json`.
- A new MCP process called `prepare_linux_node(action="rediscover")` without a
  guest IP profile and returned `ready` at `.134` using the pinned host key.
- Cisco did not retain active SSH across an earlier stop/start. MCP
  `reset_push_boot_node` restored its config; `send_console` generated the
  key and saved configuration, and MCP `show ip ssh` confirmed it active before
  the successful TCP probe.
- The final Debian stop succeeded through MCP. Its following start was not
  executed: automatic approval review reported a usage limit until 20:20.
  Therefore rediscovery after this *latest* reboot is still open. Cisco remains
  running in the isolated temporary lab; Debian is stopped.
