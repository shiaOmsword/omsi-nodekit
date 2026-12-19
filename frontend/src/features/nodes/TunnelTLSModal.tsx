import { useState } from 'react';
import { parse } from 'yaml';
import type { JobOptions, NodeRecord, NodeSummary, TunnelConfig } from '../../types';
import { FormDialog } from '../../framework/components';
import type { FormField, FormValues } from '../../framework/components';
import { tunnelEndpoint } from '../../app/format';

export function TunnelTLSModal({ record, name, nodes, busy, error, onClose, onPreview }: {
  record: NodeRecord; name: string; nodes: NodeSummary[]; busy: boolean; error: string;
  onClose: () => void; onPreview: (options: JobOptions) => void;
}) {
  const config = parse(record.yaml);
  const tunnels: TunnelConfig[] = config.tunnels || [];
  const target = tunnels.find(t => t.name === name)!;
  const siblings = tunnels.filter(t => t.name !== name && t.tls &&
    t.host.toLowerCase() === target.host.toLowerCase() &&
    (t.ssh_port ?? 22) === (target.ssh_port ?? 22));
  const exits = nodes.filter(n => n.id !== record.id && n.state !== 'archived');
  const firstExit = exits.length === 1 ? exits[0].id : '';
  const [values, setValues] = useState<FormValues>({
    exit: firstExit,
    mode: siblings[0]?.name || ':new',
    port: '4443',
    server_name: firstExit ? `nodekit-${firstExit}.internal` : '',
    source_ip: /^\d{1,3}(\.\d{1,3}){3}$/.test(config.ssh.host) ? config.ssh.host : '',
  });
  const [validation, setValidation] = useState('');
  const reuse = siblings.find(t => t.name === values.mode);
  // Use a separate sentinel that can never be confused with a tunnel name.
  const provision = values.mode === ':new';
  const fields: FormField[] = [
    { name: 'exit', label: 'EU-нода', type: 'select', required: true,
      options: [{ value: '', label: 'Выбери ноду' }, ...exits.map(n => ({ value: n.id, label: n.name }))],
      hint: `SSH host должен совпадать с ${target.host}.` },
    { name: 'mode', label: 'TLS-сервер', type: 'select', required: true,
      options: [...siblings.map(t => ({ value: t.name, label: `Переиспользовать ${t.name} · ${tunnelEndpoint(t)}` })),
        { value: ':new', label: 'Подготовить новый stunnel' }] },
    ...(provision ? [
      { name: 'port', label: 'Внешний TLS-порт', type: 'number' as const, min: 1, max: 65535, required: true },
      { name: 'server_name', label: 'DNS-имя сертификата', required: true,
        hint: 'Отдельная DNS-запись и публичный домен не требуются.' },
      { name: 'source_ip', label: 'Публичный IPv4 RU-ноды', required: true,
        hint: 'Используется для разрешения входящего TCP в активном UFW на EU-ноде.' },
    ] : []),
  ];
  return <FormDialog title={`SSH-TLS · ${name}`} description="Подготовить TLS и применить транспорт к одному установленному туннелю."
    fields={fields} values={values} busy={busy} error={error || validation}
    submit="Подготовить план" onClose={onClose}
    onChange={(key, value) => {
      setValidation('');
      setValues(prev => ({ ...prev, [key]: value, ...(key === 'exit' ? { server_name: value ? `nodekit-${value}.internal` : '' } : {}) }));
    }}
    onSubmit={() => {
      const exit = exits.find(n => n.id === values.exit);
      if (!exit || (!reuse && !provision)) {
        setValidation('Выбери EU-ноду и способ подключения TLS.');
        return;
      }
      onPreview({ tunnel_tls: {
        name, exit_node_id: exit.id, exit_revision: exit.revision,
        ...(reuse ? { reuse_name: reuse.name } : {
          port: Number(values.port), server_name: String(values.server_name).trim(),
          source_ip: String(values.source_ip).trim(),
        }),
      } });
    }}>
    <p className="feature-hint">{reuse ? 'Готовый TLS-сервер и CA будут использованы без изменений EU-ноды.' : 'Nodekit установит недостающие пакеты, создаст отдельный stunnel, стабильный CA и ежедневное автопродление. На RU-ноду передаётся только публичный CA. Чужие службы не будут изменены.'}</p>
    <p className="feature-hint">Перед изменением службы проверяются сертификат, SSH-ключ и авторизация. Только выбранный туннель кратковременно прервётся; Xray и локальные порты останутся прежними.</p>
    {!exits.length && <p className="report-warning">Сначала добавь EU VPS в список нод Nodekit.</p>}
  </FormDialog>;
}
