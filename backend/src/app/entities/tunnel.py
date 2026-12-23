import re
from typing import Literal

from pydantic import field_validator, model_validator

from app.defaults import NODE_DEFAULTS as D
from framework.messages import MessageKey
from framework.messages import text as message_text

from .base import Host, Port, Slug, StrictModel, User


def validate_remote_path(value: str) -> str:
    if not re.fullmatch(r"/(?:[a-zA-Z0-9_.-]+/)*[a-zA-Z0-9_.-]+", value):
        raise ValueError(message_text(MessageKey.REMOTE_KEY_PATH_INVALID))
    if ".." in value.split("/"):
        raise ValueError(message_text(MessageKey.PARENT_PATH_FORBIDDEN))
    return value


class TunnelTLS(StrictModel):
    port: Port
    server_name: Host
    ca_file: str = "/etc/ssl/certs/ca-certificates.crt"

    @field_validator("ca_file")
    @classmethod
    def remote_path(cls, value: str) -> str:
        return validate_remote_path(value)


class Tunnel(StrictModel):
    name: Slug
    host: Host
    mode: Literal["local", "reverse_sender", "reverse_receiver"] = "local"
    user: User = D.tunnel_user
    ssh_port: Port = D.ssh_port
    local_port: Port = D.tunnel_local_port
    target_port: Port = D.xray_port
    identity_file: str = D.tunnel_identity_file
    known_hosts_file: str = D.tunnel_known_hosts
    # First-contact trust is opt-in; changed keys are never automatically accepted.
    host_key_policy: Literal["strict", "accept-new"] = D.tunnel_host_key_policy
    tls: TunnelTLS | None = None

    @model_validator(mode="after")
    def valid_mode(self):
        if self.mode != "local" and self.tls is not None:
            raise ValueError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
        return self

    @field_validator("name")
    @classmethod
    def reserved_name(cls, value):
        if value == "panel":
            raise ValueError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
        return value

    @field_validator("identity_file", "known_hosts_file")
    @classmethod
    def remote_path(cls, value: str) -> str:
        return validate_remote_path(value)
