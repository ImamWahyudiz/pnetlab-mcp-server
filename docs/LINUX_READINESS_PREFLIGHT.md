# Linux readiness preflight

`ensure_linux_ready(lab_path, node_id, cidr, gateway=None, start_if_stopped=False,
require_tcp22=False, timeout_seconds=600)` is an infrastructure operation for Debian
nodes already enrolled with a trusted SSH key and QEMU UUID. It is not a semantic
probe or a research trial.

It reads lifecycle status, optionally issues one start, polls trusted SSH
rediscovery, verifies the current guest boot, applies the caller's explicit
experiment address/gateway, and optionally enables/verifies TCP22. The deadline
includes waiting for the client session lock. It neither wipes/recreates nodes
nor enrolls a new key. Missing trust, authentication failure, ambiguous identity,
invalid inventory, or a configuration failure stops the operation.

Only read-only readiness checks can repeat within the deadline. A start or address/
service mutation is never automatically replayed after an uncertain response.
Every completed step and the active action are captured in an operation receipt.
A timeout does not establish that an in-flight mutation had no effect: audit the
receipt and current state before starting another operation.

Why this is needed: `status=2` establishes QEMU running, not guest SSH readiness.
A fresh MCP process has no in-memory runtime binding. A trusted rediscovery can
restore it, but its `ready` means SSH identity is verified; the experiment address
can still be absent after reboot. The new preflight returns `ready` only after
explicit experiment addressing and requested listener checks succeed.

Call it before a trial, in the same MCP session subsequently used for probes.
The research deployment adapter owns this call. Compilers, Jinja templates, LLM
translators, and assurance evaluators must not invoke it.
