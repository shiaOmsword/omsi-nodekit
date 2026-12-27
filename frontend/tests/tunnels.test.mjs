import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { stringify } from 'yaml';
import { renderToStaticMarkup } from 'react-dom/server';
import { compiled } from './helpers/compiled.mjs';

const { TunnelModal } = compiled('features/nodes/TunnelModal.js');
const { PlanModal } = compiled('features/operations/PlanModal.js');
const noop = () => {};
const record = { id: 'ultra', name: 'Ultra', yaml: stringify({ tunnels: [
  { name: 'gb', host: '203.0.113.20', ssh_port: 2222, local_port: 15443, target_port: 8443 },
] }) };
const inbound = { id: 1, tag: 'in-xhttp', remark: '<phone>', port: 10080, network: 'xhttp', enabled: true, fingerprint: 'a'.repeat(64) };
const report = { routing: { readable: true, fingerprint: 'b'.repeat(64), balancers: [], rules: [], outbounds: [{ tag: '<gb-exit>', protocol: 'vless' }, { tag: 'direct', protocol: 'freedom' }] }, selected_panel: 'managed:ultra', panels: [{ id: 'managed:ultra', installation: 'managed', inbounds: [inbound] }],
  egress: { outbounds: [{ tag: '<gb-exit>', protocol: 'vless' }, { tag: 'direct', protocol: 'freedom' }, { tag: 'ssh-ultra-gb', protocol: 'vless' }] } };
const common = { busy: false, error: '', onClose: noop };

test('SSH preparation exposes public exit selectors without changing inbound routes', () => {
  const html = renderToStaticMarkup(React.createElement(TunnelModal, { ...common, record, report, onPreview: noop }));
  assert.ok(!html.includes('name="id"') && html.includes('203.0.113.20:2222'));
  assert.ok(html.includes('127.0.0.1:15443') && html.includes('127.0.0.1:8443'));
  assert.ok(!html.includes('&lt;phone&gt;') && html.includes('&lt;gb-exit&gt;'));
  assert.ok(!html.includes('value="direct"') && !html.includes('value="ssh-ultra-gb"'));
  assert.match(html, /<input(?=[^>]*type="checkbox")(?=[^>]*required)[^>]*>/);
  assert.ok(html.includes('Посмотреть план') && html.includes('телефон → Москва'));
});

test('SSH preparation refuses an absent saved-template fingerprint', () => {
  const stale = { ...report, routing: undefined };
  const html = renderToStaticMarkup(React.createElement(TunnelModal, { ...common, record, report: stale, onPreview: noop }));
  assert.ok(html.includes('Обнови обнаружение') && !html.includes('value="1"'));
});

test('SSH plan clearly identifies the remote mutation and restart', () => {
  const html = renderToStaticMarkup(React.createElement(PlanModal, { ...common, record, action: 'tunnel',
    plan: { files: {}, steps: [], remote_dir: '/opt/omsi-nodekit/ultra' }, onReload: noop, onLaunch: noop }));
  assert.ok(html.includes('Изменяет сервер') && html.includes('Xray перезапустится'));
  assert.ok(!html.includes('Сервисы на VPS не изменяются'));
});

test('SSH-TLS preparation shows the outer TLS port and the separate SSH port', () => {
  const tlsRecord = { ...record, yaml: stringify({ tunnels: [
    { name: 'gb', host: '203.0.113.20', ssh_port: 2222, local_port: 15443, target_port: 8443,
      tls: { port: 4443, server_name: 'exit.example.com' } },
  ] }) };
  const html = renderToStaticMarkup(React.createElement(TunnelModal, { ...common, record: tlsRecord, report, onPreview: noop }));
  assert.ok(html.includes('SSH-TLS') && html.includes('203.0.113.20:4443') && html.includes('SSH:2222'));
});

test('reverse receiver can join Xray exits, sender is not offered for Xray routing', () => {
  const reverseRecord = { ...record, yaml: stringify({ tunnels: [
    { name: 'reverse-sender', mode: 'reverse_sender', host: '203.0.113.30', local_port: 18443, target_port: 19620 },
    { name: 'reverse-receiver', mode: 'reverse_receiver', host: '203.0.113.40', local_port: 18443, target_port: 19620 },
  ] }) };
  const html = renderToStaticMarkup(React.createElement(TunnelModal, { ...common, record: reverseRecord, report, onPreview: noop }));
  assert.ok(html.includes('Reverse SSH') && html.includes('reverse-receiver') && html.includes('127.0.0.1:18443'));
  assert.ok(!html.includes('reverse-sender') && !html.includes('203.0.113.30'));
});

test('linked reverse receiver offers automatic provisioning without any existing VLESS outbound', () => {
  const linked = { ...record, yaml: stringify({
    tunnels: [{ name: 'pl', mode: 'reverse_receiver', host: '203.0.113.20', local_port: 15443, target_port: 19620 }],
    reverse_links: [{ receiver: 'pl', sender_node: 'pol', sender_tunnel: 'ru', inbound: 'ru-exit' }],
  }) };
  const withoutVless = { ...report, routing: { ...report.routing, outbounds: [{ tag: 'direct', protocol: 'freedom' }] } };
  const html = renderToStaticMarkup(React.createElement(TunnelModal, { ...common, record: linked, report: withoutVless, onPreview: noop }));
  assert.match(html, /value="nodekit-auto-reverse" selected=""/);
  assert.match(html, /Автоматически создать reverse inbound и outbound/);
});
