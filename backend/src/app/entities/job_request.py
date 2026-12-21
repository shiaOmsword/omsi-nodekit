from typing import Literal

from pydantic import Field, model_validator

from framework.messages import MessageKey
from framework.messages import text as message_text

from .base import StrictModel
from .network import (
    BackupClientImport,
    BalancerChange,
    InboundChange,
    NetworkBenchmarkRequest,
    RouteChange,
    SubscriptionMaintenance,
    SystemRestoreRequest,
    TCPTuningRequest,
    TLSRenewRequest,
    TrafficRequest,
    TunnelControlRequest,
    TunnelRequest,
    TunnelRestartRequest,
    TunnelRouteRequest,
    TunnelSetupRequest,
    TunnelTLSRequest,
    WireGuardChange,
    XHTTPChange,
)
from .records import JobAction


class HostMaintenanceRequest(StrictModel):
    operation: Literal[
        "remove_tunnel",
        "remove_unowned_tunnel",
        "stop_remove_tunnel",
        "remove_temp_log",
        "vacuum_journal",
    ]
    target: str | None = Field(default=None, max_length=200)
    expected_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_target(self):
        if self.operation == "vacuum_journal":
            valid = self.target is None and self.expected_fingerprint is None
        else:
            valid = bool(self.target and self.expected_fingerprint)
        if not valid:
            raise ValueError(message_text(MessageKey.HOST_MAINTENANCE_CONFLICT))
        return self


class JobRequest(StrictModel):
    action: JobAction
    backup_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    inbound: InboundChange | None = None
    wireguard: WireGuardChange | None = None
    traffic: TrafficRequest | None = None
    tcp_tuning: TCPTuningRequest | None = None
    system_restore: SystemRestoreRequest | None = None
    network_benchmark: NetworkBenchmarkRequest | None = None
    tunnel_setup: TunnelSetupRequest | None = None
    tunnel_control: TunnelControlRequest | None = None
    host_maintenance: HostMaintenanceRequest | None = None
    xray: BalancerChange | RouteChange | None = Field(default=None, discriminator="operation")
    tunnel: TunnelRequest | None = None
    tunnel_restart: TunnelRestartRequest | None = None
    tunnel_tls: TunnelTLSRequest | None = None
    tls_renew: TLSRenewRequest | None = None
    tunnel_route: TunnelRouteRequest | None = None
    xhttp: XHTTPChange | None = None
    client_import: BackupClientImport | None = None
    subscription_maintenance: SubscriptionMaintenance | None = None

    @model_validator(mode="after")
    def operation_arguments(self):
        for action, value in (
            (JobAction.TUNNEL_SETUP, self.tunnel_setup),
            (JobAction.TUNNEL_CONTROL, self.tunnel_control),
            (JobAction.XRAY, self.xray),
        ):
            if (self.action == action) != (value is not None):
                raise ValueError(message_text(MessageKey.XRAY_CONFIG_INVALID))
        if (self.action == JobAction.HOST_MAINTENANCE) != (self.host_maintenance is not None):
            raise ValueError(message_text(MessageKey.HOST_MAINTENANCE_CONFLICT))
        if (self.action == JobAction.TUNNEL_ROUTE) != (self.tunnel_route is not None):
            raise ValueError(message_text(MessageKey.TUNNEL_ROUTE_INVALID))
        if (self.action == JobAction.WIREGUARD) != (self.wireguard is not None):
            raise ValueError(message_text(MessageKey.WIREGUARD_BACKUP_INVALID))
        if self.wireguard and (self.wireguard.operation == "restore") != bool(self.backup_id):
            raise ValueError(message_text(MessageKey.WIREGUARD_BACKUP_INVALID))
        if (self.action == JobAction.INBOUND) != (self.inbound is not None):
            raise ValueError(message_text(MessageKey.INBOUND_REQUEST_INVALID))
        if (self.action == JobAction.SYSTEM_RESTORE) != (self.system_restore is not None):
            raise ValueError(message_text(MessageKey.SYSTEM_BACKUP_INVALID))
        if (self.action == JobAction.TCP_TUNING) != (self.tcp_tuning is not None):
            raise ValueError(message_text(MessageKey.TCP_TUNING_REQUEST_INVALID))
        if (self.action == JobAction.NETWORK_BENCHMARK) != (self.network_benchmark is not None):
            raise ValueError(message_text(MessageKey.NETWORK_BENCHMARK_INVALID))
        if (self.action == JobAction.TRAFFIC) != (self.traffic is not None):
            raise ValueError(message_text(MessageKey.INBOUND_REQUEST_INVALID))
        if (self.action == JobAction.TLS_RENEW) != (self.tls_renew is not None):
            raise ValueError(message_text(MessageKey.TLS_RENEW_INVALID))
        if (self.action == JobAction.TUNNEL_TLS) != (self.tunnel_tls is not None):
            raise ValueError(message_text(MessageKey.TLS_SETUP_INVALID))
        if (self.action == JobAction.TUNNEL_RESTART) != (self.tunnel_restart is not None):
            raise ValueError(message_text(MessageKey.TUNNEL_RESTART_REQUEST_INVALID))
        if (self.action == JobAction.TUNNEL) != (self.tunnel is not None):
            raise ValueError(message_text(MessageKey.INBOUND_REQUEST_INVALID))
        if (self.action == JobAction.XHTTP) != (self.xhttp is not None):
            raise ValueError(message_text(MessageKey.INBOUND_REQUEST_INVALID))
        if (self.action == JobAction.CLIENT_IMPORT) != (self.client_import is not None):
            raise ValueError(message_text(MessageKey.BACKUP_CLIENTS_INVALID))
        if (self.action == JobAction.SUBSCRIPTION_MAINTENANCE) != (
            self.subscription_maintenance is not None
        ):
            raise ValueError(message_text(MessageKey.SUB_CACHE_REQUEST_INVALID))
        if (
            self.action in {JobAction.CLIENT_IMPORT, JobAction.SYSTEM_RESTORE}
            and not self.backup_id
        ):
            raise ValueError(message_text(MessageKey.RESTORE_BACKUP_REQUIRED))
        return self
