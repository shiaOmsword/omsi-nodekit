import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { compiled } from './helpers/compiled.mjs';

const { TLSListenerPanel } = compiled('features/nodes/TLSListenerPanel.js');
const noop = () => {};

function render(items) {
  return renderToStaticMarkup(React.createElement(TLSListenerPanel, {
    items, busy: false, onRefresh: noop, onRenew: noop,
  }));
}
test('managed certificate exposes early renewal and last error', () => {
  const html = render([{
    port: 4443, mode: 'managed', server_name: 'exit.example.test',
    not_after: '2099-01-01T00:00:00Z', ca_not_after: '2099-12-01T00:00:00Z',
    ca_sha256: 'a'.repeat(64), timer_active: true, last_state: 'error',
    error: 'Certificate verification failed',
  }]);
  assert.match(html, /Продлить сейчас/);
  assert.match(html, /Ежедневно · за 30 дней/);
  assert.match(html, /Certificate verification failed/);
  assert.doesNotMatch(html, /disabled=""/);
});
test('legacy pinned certificate cannot be renewed in place', () => {
  const html = render([{ port: 4443, mode: 'legacy', timer_active: false, last_state: 'unknown' }]);
  assert.match(html, /требуется переход на новый listener/);
  assert.match(html, /disabled=""/);
});
