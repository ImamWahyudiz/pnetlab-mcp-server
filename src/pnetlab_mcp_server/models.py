"""Pydantic models for PNETLab API entities and MCP tool inputs."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class CommandResult(BaseModel):
    """Execution evidence, not a network-assurance verdict."""

    execution_id: str
    lab_path: str
    node_id: int
    node_name: str | None = None
    session_id: str | int | None = None
    node_session_id: str | int | None = None
    template: str | None = None
    image: str | None = None
    command: str
    transport: str = "auto"
    endpoint: str | None = None
    started_at: str
    finished_at: str = ""
    duration_ms: float = 0
    timeout_seconds: float
    status: Literal[
        "completed", "timeout", "connection_error", "authentication_error",
        "unsupported", "output_limit", "invalid_request", "cancelled", "internal_error",
        "permission_denied",
    ] = "connection_error"
    command_sent: bool = False
    completion_verified: bool = False
    completion_method: str | None = None
    timed_out: bool = False
    timeout_phase: str | None = None
    truncated: bool = False
    raw_output: str = ""
    output: str = ""
    stdout: str | None = None
    stderr: str | None = None
    exit_code: int | None = None
    exit_signal: str | None = None
    command_success: bool | None = None
    error: str | None = None
    log_path: str | None = None
    log_error: str | None = None


class ProbeResult(BaseModel):
    source_lab: str
    source_node_id: int
    source_interface: str | None = None
    action_required: str | None = None
    source_address: str | None = None
    target: str
    kind: Literal["ping", "tcp"]
    port: int | None = None
    count: int | None = None
    outcome: Literal[
        "reachable", "no_reply", "connected", "refused", "timeout", "unreachable",
        "execution_error", "unverified",
    ] = "unverified"
    packets_sent: int | None = None
    packets_received: int | None = None
    execution: CommandResult


class NodeType(str, Enum):
    """Node virtualisation type."""

    QEMU = "qemu"
    DYNAMIPS = "dynamips"
    IOL = "iol"
    DOCKER = "docker"
    VPCS = "vpcs"


class AddNodeInput(BaseModel):
    """Parameters for adding a node to a PNETLab lab."""

    lab_path: str = Field(description="Lab path (e.g. '/My Lab.unl')")
    template: str = Field(description="Template key (e.g. 'vpcs', 'i86bi_linux_l3', 'c3725')")
    name: str = Field(default="", description="Node display name (auto if empty)")
    node_type: str = Field(default="iol", description="qemu | dynamips | iol | docker | vpcs")
    ram: int | None = Field(default=None, description="RAM in MB (template default when omitted)")
    cpu: int | None = Field(default=None, description="vCPU count (template default when omitted)")
    ethernet: int | None = Field(
        default=None,
        description="Ethernet interface groups. For IOL, 1 group = ports e0/0..e0/3.",
    )
    serial: int | None = Field(
        default=None, description="Serial interface count (template default when omitted)"
    )
    image: str = Field(
        default="", description="Specific image filename (template default if empty)"
    )
    qemu_options: str = Field(default="", description="QEMU options override at node creation")
    icon: str = Field(default="", description="Canvas icon (template default when omitted)")
    nvram: int | None = Field(
        default=None, description="NVRAM in KB (template default when omitted)"
    )
    console: str = Field(default="", description="Console type (template default when omitted)")
    left: int = Field(default=100, description="Canvas X position")
    top: int = Field(default=200, description="Canvas Y position")
    config: str = Field(
        default="1", description="Startup-config: '1'=enabled (loads on boot), '0'=none"
    )
    delay: int | None = Field(
        default=None, description="Boot delay in seconds (template default when omitted)"
    )
