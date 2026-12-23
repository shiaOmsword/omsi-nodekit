import re
from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator

from framework.entities import Entity
from framework.messages import MessageKey
from framework.messages import text as message_text


class Installation(StrEnum):
    MANAGED = "managed"
    AUTO = "auto"
    NATIVE = "native"
    DOCKER = "docker"


def service_identifier(value):
    if value is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
        raise ValueError(message_text(MessageKey.SIMPLE_NAME_REQUIRED))
    return value


def remote_path(value: str | None):
    if value is not None and (
        not value.startswith("/")
        or ".." in value.split("/")
        or any(ord(c) < 32 for c in value)
        or len(value) > 1024
    ):
        raise ValueError(message_text(MessageKey.ABSOLUTE_PATH_REQUIRED))
    return value


class CertificateFinding(Entity):
    usage: str
    cert_path: str
    key_path: str
    state: Literal[
        "not_configured", "missing", "unknown", "invalid", "expired", "not_yet_valid", "valid"
    ]
    key_readable: bool | None = None
    not_before: str | None = None
    not_after: str | None = None
    sha256: str | None = None


class ClientFinding(Entity):
    email: str
    enabled: bool
    has_subscription: bool = False


class InboundFinding(Entity):
    id: int
    remark: str
    protocol: str
    listen: str
    port: int
    enabled: bool
    network: str = ""
    security: str = ""
    client_count: int = 0
    clients: list[ClientFinding] = Field(default_factory=list)
    wg_domain: str = ""
    wg_mtu: int = 1420
    wg_dns: str = ""
    xhttp_path: str = ""
    xhttp_mode: str = ""
    xhttp_domain: str | None = None
    tag: str = ""
    server_names: list[str] = Field(default_factory=list)
    target: str = ""
    fingerprint: str = ""
    nodekit_name: str | None = None


class EndpointCheck(Entity):
    name: str
    state: Literal["ok", "error", "warning", "not_checked"]
    detail: str


class PanelFinding(Entity):
    id: str
    installation: str
    active: bool
    service: str | None = None
    container: str | None = None
    image: str | None = None
    database_path: str | None = None
    settings: dict[str, str] = Field(default_factory=dict)
    defaulted_settings: list[str] = Field(default_factory=list)
    certificates: list[CertificateFinding] = Field(default_factory=list)
    network_mode: str | None = None
    networks: list[str] = Field(default_factory=list)
    published_ports: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    inbounds: list[InboundFinding] = Field(default_factory=list)
    inbounds_readable: bool = False
    inbounds_truncated: bool = False


class ProxyRoute(Entity):
    listen: list[str] = Field(default_factory=list)
    hosts: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    upstreams: list[str] = Field(default_factory=list)


class CaddyFinding(Entity):
    id: str
    installation: str
    active: bool
    service: str | None = None
    container: str | None = None
    image: str | None = None
    config_path: str | None = None
    config_source: str = "unavailable"
    network_mode: str | None = None
    networks: list[str] = Field(default_factory=list)
    published_ports: list[str] = Field(default_factory=list)
    host_gateway: str | None = None
    routes: list[ProxyRoute] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    compose_project: str | None = None
    compose_service: str | None = None
    compose_files: list[str] = Field(default_factory=list)
    compose_working_dir: str | None = None
    bridge_networks: list[dict] = Field(default_factory=list)


class FirewallFinding(Entity):
    state: Literal["active", "inactive", "unavailable", "unknown"] = "unknown"
    default_incoming: str | None = None
    default_outgoing: str | None = None
    default_routed: str | None = None
    rules: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class DeploymentProfileFinding(Entity):
    panel_runtime: Literal["native", "docker"]
    caddy_runtime: Literal["none", "native", "docker"]
    required: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    ready: bool


class TunnelHistoryBucket(Entity):
    start_at: str
    restarts: int
    errors: int


class TunnelHistoryEpisode(Entity):
    first_at: str
    last_at: str
    errors: int


class TunnelHistoryWindow(Entity):
    hours: Literal[24, 168, 720]
    partial: bool
    restarts: int
    errors: int
    error_counts: dict[str, int]
    episode_count: int
    longest_episode_seconds: int
    episodes: list[TunnelHistoryEpisode]
    buckets: list[TunnelHistoryBucket]


class TunnelHistoryEvent(Entity):
    at: str
    kind: str


class TunnelHistoryFinding(Entity):
    status: Literal["available", "partial", "unavailable"]
    n_restarts: int | None = None
    first_entry_at: str | None = None
    last_entry_at: str | None = None
    windows: list[TunnelHistoryWindow] = Field(default_factory=list)
    recent_events: list[TunnelHistoryEvent] = Field(default_factory=list)


class TunnelFinding(Entity):
    mode: Literal["local", "reverse_sender", "reverse_receiver"] = "local"
    installed: bool | None = None
    name: str
    host: str
    ssh_port: int
    local_port: int
    target_port: int
    active: bool
    enabled: bool
    history: TunnelHistoryFinding | None = None


class TCPTuningFinding(Entity):
    current: str
    available: list[str]
    managed_algorithm: str | None = None
    conflict: bool = False
    fingerprint: str


class TLSListenerFinding(Entity):
    port: int = Field(ge=1, le=65535)
    mode: Literal["managed", "legacy", "invalid"]
    server_name: str | None = None
    not_after: str | None = None
    ca_not_after: str | None = None
    ca_sha256: str | None = None
    timer_active: bool = False
    last_state: Literal["ok", "renewed", "error", "unknown"] = "unknown"
    last_attempt: str | None = None
    error: str | None = None


class MaintenanceServiceFinding(Entity):
    unit: str
    name: str
    configured: bool
    owned: bool
    active_state: str
    sub_state: str
    enabled_state: str
    result: str
    local_port: int | None = None
    reason: str
    fingerprint: str | None = None
    history: TunnelHistoryFinding | None = None


class LoginFinding(Entity):
    at: str
    user: str
    address: str
    port: int
    method: str


class LoginHistoryFinding(Entity):
    status: Literal["available", "partial", "unavailable"]
    entries: list[LoginFinding] = Field(default_factory=list)


class TempLogFinding(Entity):
    name: str
    bytes: int
    modified_at: str
    fingerprint: str


class HostMaintenanceFinding(Entity):
    services: list[MaintenanceServiceFinding] = Field(default_factory=list)
    partial: bool
    logins: LoginHistoryFinding
    temp_logs: list[TempLogFinding] = Field(default_factory=list)
    journal_usage: str | None = None


class InstallationReport(Entity):
    observed_at: str
    ssh_host: str | None = None
    ssh_port: int | None = None
    panels: list[PanelFinding] = Field(default_factory=list)
    selected_panel: str | None = None
    caddy: list[CaddyFinding] = Field(default_factory=list)
    capabilities: dict[str, bool] = Field(default_factory=dict)
    profiles: list[DeploymentProfileFinding] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    subscription_checks: list[EndpointCheck] = Field(default_factory=list)
    subscription_url_template: str | None = None
    caddy_attachment: Literal["ready", "required", "unknown"] = "unknown"
    firewall: FirewallFinding | None = None
    network_checks: list[EndpointCheck] = Field(default_factory=list)
    panel_access: dict | None = None
    routing: dict | None = None
    egress: dict | None = None
    traffic_checks: list[EndpointCheck] = Field(default_factory=list)
    tunnels: list[TunnelFinding] = Field(default_factory=list)
    tls_listeners: list[TLSListenerFinding] = Field(default_factory=list)
    ssh_exits: list[dict] = Field(default_factory=list)
    tcp_tuning: TCPTuningFinding | None = None
    network_benchmark: dict | None = None
    host_maintenance: HostMaintenanceFinding | None = None


class KeySelection(Entity):
    key_id: str | None
    yaml: str

    @field_validator("key_id")
    @classmethod
    def key_id_format(cls, value):
        return validate_key_id(value) if value is not None else value


class InstallationSelection(Entity):
    yaml: str
    installation: Installation


def validate_key_id(value):
    if not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError(message_text(MessageKey.SSH_KEY_ID_INVALID))
    return value
