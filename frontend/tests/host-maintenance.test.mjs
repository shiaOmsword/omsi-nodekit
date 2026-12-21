import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { compiled } from './helpers/compiled.mjs';

const { HostMaintenancePanel } = compiled('features/nodes/HostMaintenancePanel.js');
const service = { unit: 'omsi-test-old.service', name: 'old', configured: false, owned: true,
  active_state: 'activating', sub_state: 'auto-restart', enabled_state: 'enabled', result: 'exit-code',
  local_port: 15443, reason: 'removable', fingerprint: 'a'.repeat(64),
  history: { status: 'partial', n_restarts: 51, windows: [{ hours: 24, restarts: 5, errors: 4, partial: true }],
    recent_events: [{ at: '2026-12-20T12:00:00Z', kind: 'timeout' }] } };
const report = { partial: false, services: [service], journal_usage: 'Archived and active journals take up 1G in the file system.',
  temp_logs: [{ name: 'nodekit-tunnel-probe-abcdefgh/private.log', bytes: 2048, modified_at: '2026-12-01T10:00:00Z', fingerprint: 'b'.repeat(64) }],
  logins: { status: 'available', entries: [{ at: '2026-12-20T11:00:00Z', user: 'omsi', address: '192.0.2.1', port: 43210, method: 'publickey' }] } };
const render = (data, locked = false) => renderToStaticMarkup(React.createElement(HostMaintenancePanel, {
  report: data, configured: [], locked, onRefresh() {}, onPreview() {},
}));

test('offers scoped maintenance, displays recent events, counters and login source', () => {
  const html = render(report);
  assert.match(html, /omsi-test-old.service/);
  assert.match(html, /Осиротевшая служба/);
  assert.match(html, /5 \/ 4 \(неполно\)/);
  assert.match(html, /Таймаут подключения/);
  assert.match(html, /192.0.2.1/);
  assert.match(html, /private.log/);
  assert.match(html, /архивные журналы всей VPS/);
});

test('missing reports require discovery and blocked unit offers no enabled deletion', () => {
  assert.match(render(null), /Запусти обнаружение/);
  const html = render({ ...report, services: [{ ...service, reason: 'xray_reference', fingerprint: null }] }, true);
  assert.match(html, /Локальный порт используется Xray/);
  assert.match(html, /disabled=""/);
});

test('manual SSH unit and missing-unit metadata have explicit enabled cleanup actions', () => {
  const html = render({ ...report, services: [
    { ...service, unit: 'manual-ssh.service', owned: false, reason: 'manual_removable', active_state: 'inactive', sub_state: 'dead' },
    { ...service, unit: 'missing-ssh.service', owned: false, reason: 'stale_manifest', active_state: 'inactive', sub_state: 'dead' },
  ] });
  const rows = [...html.matchAll(/<tr[^>]*>[^]*?<\/tr>/g)].map(match => match[0]);
  const manual = rows.find(row => row.includes('manual-ssh.service'));
  const missing = rows.find(row => row.includes('missing-ssh.service'));
  assert.ok(manual && missing);
  assert.match(manual, /Ручная или изменённая служба/);
  assert.match(missing, /Unit отсутствует/);
  assert.match(missing, /Очистить/);
  assert.doesNotMatch(manual, /disabled=""/);
  assert.doesNotMatch(missing, /disabled=""/);
});
