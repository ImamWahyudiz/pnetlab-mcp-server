# Changelog

## 2026-10-09 — TOPO-01 evidence workflow

This fork now records the work completed after the upstream README snapshot.

### MCP implementation

- Added consistent raw-text execution envelopes with operation identity, node/lab context, timestamps, transport and completion status, timeout/truncation flags, stderr, exit status, errors, and persisted logs.
- Added `environment_snapshot`, `reset_trial`, `collect_router_evidence`, `probe_path`, `ensure_tcp22_service`, experiment-source probes, running-config collection, and lab backup workflow.
- Added image-based execution profiles with per-node, image, and template precedence.
- Added `.env` loading without overwriting process environment variables. Debian credentials use `PNETLAB_DEBIAN10_USERNAME` and `PNETLAB_DEBIAN10_PASSWORD`.
- Added console-assisted Debian bootstrap, pinned host keys, guest UUID matching, boot identity checks, endpoint rediscovery, and runtime-only node bindings.
- Added persistent management DHCP handling that rejects management default routes and keeps experiment probes on the experiment NIC.
- Added bridge/network creation and interface attachment helpers while preserving existing links.

### Live verification

- Increased the isolated PNETLab VM from 4 GB to 7 GB RAM to run four routers and four Debian 10 hosts together under TCG.
- Verified router reset with SHA-256 artifacts, startup-config readback, boot, and CLI readiness.
- Verified OSPF neighbors, route selection through R2, four reachability pairs, and numeric traceroute.
- Verified ACL04 permit/deny behavior for all four TCP/22 source/destination pairs, live config attachment, and counters.
- Rebooted C2 and verified endpoint rediscovery, changed boot ID, safe management routing, ping, and TCP/22 recovery.
- Exported environment, OSPF, ACL, reboot, raw execution logs, and final lab backup artifacts.

### Validation

- Offline test suite: 78 passed.
- Live scope: `/topo01-mcp-trial-20261008.unl`; Praktikum 4 was not modified.
- Semantic PASS/FAIL remains the responsibility of the deterministic evaluator, outside MCP.

### Security and operational notes

- `.env` remains local and is ignored by Git; credentials are not placed in tool results or evidence logs.
- `execute_command` is intentionally privileged within the PNETLab account and execution profile. Restrict MCP server and PNETLab account access.
- Node IDs and discovered IPs are runtime-scoped; they are not treated as permanent identity across labs or recreates.
