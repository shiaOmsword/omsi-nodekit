import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { compiled } from './helpers/compiled.mjs';
import { stringify } from 'yaml';

const { TunnelTLSModal } = compiled('features/nodes/TunnelTLSModal.js');
const noop = () => {};

function render(siblings) {
  const record = {
    id: 'ingress', name: 'Ingress', revision: 'abc', state: 'active',
    yaml: stringify({
      ssh: { host: '203.0.113.10' },
      tunnels: [{ name: 'nd-2', host: '203.0.113.20' }, ...siblings],
    }),
  };
  return renderToStaticMarkup(React.createElement(TunnelTLSModal, {
    record, name: 'nd-2', nodes: [record, { id: 'exit', name: 'Germany', revision: 'def', state: 'active' }],
    onClose: noop, onPreview: noop, busy: false, error: '',
  }));
}

test('SSH-TLS prefers a sibling with the same host and SSH port', () => {
  const html = render([
    { name: 'nd-1', host: '203.0.113.20', tls: { port: 4443, server_name: 'exit.example.test' } },
    { name: 'other-port', host: '203.0.113.20', ssh_port: 2222, tls: { port: 4444, server_name: 'exit.example.test' } },
    { name: 'other-host', host: '203.0.113.21', tls: { port: 4443, server_name: 'other.example.test' } },
  ]);
  assert.match(html, /value="nd-1" selected=""/);
  assert.match(html, /Готовый TLS-сервер/);
  assert.doesNotMatch(html, /other-port|other-host|Внешний TLS-порт/);
});

test('new listener displays certificate name, port and ingress IP', () => {
  const html = render([]);
  assert.match(html, /value=":new" selected=""/);
  assert.match(html, /Внешний TLS-порт/);
  assert.match(html, /nodekit-exit.internal/);
  assert.match(html, /Публичный IPv4 RU-ноды/);
});
