import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { compiled } from './helpers/compiled.mjs';

const { TunnelHistoryPanel } = compiled('features/nodes/TunnelHistoryPanel.js');
const tunnel = { name: 'es-2', host: 'example.net', ssh_port: 2222, local_port: 15544, target_port: 8443, active: true, enabled: true };
const from = '2026-12-16T12:26:38+00:00';
const to = '2026-12-16T12:56:54+00:00';
const window = { hours: 24, partial: true, restarts: 139, errors: 138, error_counts: { timeout: 138 }, episode_count: 1,
  longest_episode_seconds: 1816, episodes: [{ first_at: from, last_at: to, errors: 138 }],
  buckets: [{ start_at: from, restarts: 139, errors: 138 }] };
const render = (tunnels) => renderToStaticMarkup(React.createElement(TunnelHistoryPanel, { tunnels, observedAt: to }));

test('history renders period selector, actual events, separate counter and partial-data warning', () => {
  const html = render([{ ...tunnel, history: { status: 'partial', n_restarts: 797, first_entry_at: from, last_entry_at: to, windows: [window] } }]);
  assert.ok(html.includes('24 часа') && html.includes('7 дней') && html.includes('30 дней'));
  assert.ok(html.includes('>139<') && html.includes('>138<') && html.includes('>797<'));
  assert.ok(html.includes('Неполные данные') && html.includes('Таймаут подключения'));
  assert.ok(html.includes('30 мин 16 с') && html.includes('Значения по интервалам'));
  assert.ok(html.includes('не равен точному простою') && html.includes('не измеряется'));
});

test('unavailable journal and older discovery reports are not rendered as healthy zeros', () => {
  assert.ok(render([tunnel]).includes('Обнови обнаружение'));
  const html = render([{ ...tunnel, history: { status: 'unavailable', n_restarts: null, first_entry_at: null, last_entry_at: null, windows: [] } }]);
  assert.ok(html.includes('Недоступен') && html.includes('>—<'));
  assert.ok(!html.includes('tunnel-history-chart'));
});

test('a readable but empty journal does not assert uninterrupted uptime', () => {
  const empty = { ...window, partial: false, restarts: 0, errors: 0, error_counts: {}, episode_count: 0,
    longest_episode_seconds: 0, episodes: [], buckets: [{ start_at: from, restarts: 0, errors: 0 }] };
  const html = render([{ ...tunnel, history: { status: 'available', n_restarts: 0, first_entry_at: null, last_entry_at: null, windows: [empty] } }]);
  assert.ok(html.includes('Нет записей') && html.includes('не доказывает непрерывную доступность'));
});
