import { parse, stringify } from 'yaml';
import type { DeploymentTarget, Installation, TunnelConfig } from '../types';

export interface PanelAccessConfig {
  mode: 'disabled' | 'basic_auth' | 'ip_allowlist';
  username?: string | null; password_hash?: string | null; allowed_ips?: string[];
}
export interface NodeConfig {
  id: string;
  name: string;
  ssh: {
    host: string;
    port?: number;
    user?: string;
    key_id?: string | null;
    identity_file?: string;
    known_hosts_file?: string;
    sudo?: boolean;
    sudo_password?: string | null;
    sudo_password_env?: string | null;
  };
  panel?: {
    installation?: Installation;
    port?: number;
    base_path?: string;
    subscription_port?: number;
    subscription_path?: string;
    [key: string]: unknown;
  };
  caddy?: { panel_access?: PanelAccessConfig; enabled?: boolean; domain?: string; https_port?: number; tls_mode?: 'acme' | 'internal'; [key: string]: unknown };
  deployment?: DeploymentTarget | null;
  tunnels?: TunnelConfig[];
  [key: string]: unknown;
}
function isMapping(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

export function readConfig(text: string): NodeConfig {
  const data = parse(text, { maxAliasCount: 100 });
  if (
    !isMapping(data) ||
    !isMapping(data.ssh) ||
    (data.tunnels !== undefined &&
      (!Array.isArray(data.tunnels) || data.tunnels.some(t => !isMapping(t)))) ||
    (data.reverse_links !== undefined && (!Array.isArray(data.reverse_links) || data.reverse_links.some(t => !isMapping(t)))) ||
    (data.panel !== undefined && !isMapping(data.panel)) ||
    (data.caddy !== undefined && !isMapping(data.caddy)) ||
    (data.deployment != null && (!isMapping(data.deployment) ||
      (data.deployment.inbounds !== undefined && !Array.isArray(data.deployment.inbounds))))
  )
    throw new Error('Некорректная конфигурация ноды');
  return data as unknown as NodeConfig;
}
export function writeConfig(config: NodeConfig) {
  return stringify(config, { lineWidth: 0 });
}
export function tryConfig(text: string): NodeConfig | null {
  try {
    return readConfig(text);
  } catch {
    return null;
  }
}
export function isIPv4(host: string): boolean {
  const parts = host.split('.');
  return parts.length === 4 && parts.every((part) => /^(0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255);
}

export function dockerIpPreset(host: string) {
  return isIPv4(host) ? { runtime: 'docker', caddy: 'docker', tls_mode: 'internal', domain: host } as const : null;
}

export const defaultTarget = (): DeploymentTarget => ({
  role: 'exit',
  panel_runtime: 'docker',
  caddy_mode: 'docker',
  caddy_id: null,
  subscription_bind: '127.0.0.1',
  install_docker: false,
  manage_ufw: true,
  manage_caddy_ports: true,
  inbounds: [],
});

export function preserveDeploymentIntent(
  original: string,
  suggested: string,
  panelAbsent: boolean,
) {
  const previous = readConfig(original);
  const next = readConfig(suggested);
  if (panelAbsent && previous.deployment && next.deployment) {
    const runtime =
      previous.deployment.role === next.deployment.role
        ? previous.deployment.panel_runtime
        : next.deployment.panel_runtime;
    next.deployment = {
      ...next.deployment,
      panel_runtime: runtime,
      inbounds: previous.deployment.inbounds,
      install_docker:
        previous.deployment.install_docker &&
        (runtime === 'docker' || next.deployment.caddy_mode === 'docker'),
      manage_ufw: previous.deployment.manage_ufw ?? true,
      manage_caddy_ports: previous.deployment.manage_caddy_ports ?? true,
    };
  }
  return writeConfig(next);
}
