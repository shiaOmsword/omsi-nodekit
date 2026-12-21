import { useState } from 'react';
import { formatBytes, formatDate } from '../../app/format';
import { Button } from '../../framework/components';
import type { HostMaintenanceReport, HostMaintenanceRequest, TunnelFinding } from '../../types';
import { errorLabels } from './TunnelHistoryPanel';

const reasons: Record<string, string> = {
  configured: 'Есть в YAML — сначала исключи из настроек',
  unowned: 'Не удалось распознать безопасный SSH-forward',
  manual_removable: 'Ручная или изменённая служба — можно удалить',
  stale_manifest: 'Unit отсутствует — можно очистить запись',
  unit_drift: 'Unit изменён, есть зависимости или drop-in',
  xray_unavailable: 'Не удалось прочитать обе конфигурации Xray',
  xray_reference: 'Локальный порт используется Xray',
  running_removable: 'Служба запущена или перезапускается — можно остановить и удалить',
  active: 'Не удалось подтвердить состояние службы — обнови инвентаризацию',
  metadata_conflict: 'Общий пул или конфликт метаданных',
  removable: 'Осиротевшая служба — можно удалить',
};

export function HostMaintenancePanel({ report, observedAt, configured, locked, onRefresh, onPreview }: {
  report?: HostMaintenanceReport | null; observedAt?: string; configured: TunnelFinding[];
  locked: boolean; onRefresh: () => void; onPreview: (request: HostMaintenanceRequest) => void;
}) {
  const [selected, setSelected] = useState('');
  const [showConfigured, setShowConfigured] = useState(false);
  const histories = report?.services.map(s => ({
    unit: s.unit, history: s.history || (s.configured ? configured.find(t => s.name === t.name)?.history : undefined),
  })) || [];
  const current = histories.find(h => h.unit === selected) || histories[0];
  const services = (report?.services || []).filter(s => showConfigured || !s.configured);
  return <section className="card">
    <div className="section-heading">
      <div><h2>Обслуживание VPS</h2><p>Systemd, журналы и последние успешные SSH-входы · {formatDate(observedAt)}</p></div>
      <Button disabled={locked} onClick={onRefresh}>Обновить инвентаризацию</Button>
    </div>
    <div className="card-content">
      {!report ? <p>Запусти обнаружение для чтения текущего состояния сервера.</p> : <>
        <div className="report-section">
          <h3>SSH-службы на сервере</h3>
          <label><input type="checkbox" checked={showConfigured} onChange={e => setShowConfigured(e.target.checked)} /> Показать также службы из YAML</label>
          {report.partial && <p className="report-warning">Инвентаризация ограничена или неполна. Отсутствие службы в списке не доказывает её отсутствие.</p>}
          <div className="table-scroll"><table className="data-table"><thead><tr>
            <th>Systemd unit</th><th>Порт</th><th>Состояние / автозапуск</th><th>Рестарты / ошибки за 24 ч</th><th>Причина</th><th>Действие</th>
          </tr></thead><tbody>
            {services.map(s => { const history = histories.find(h => h.unit === s.unit)?.history;
              const day = history?.windows.find(w => w.hours === 24);
              const ghost = s.reason === 'stale_manifest';
              const running = s.reason === 'running_removable';
              const removable = ghost || running || ['removable', 'manual_removable'].includes(s.reason);
              return <tr key={s.unit}>
              <td><code>{s.unit}</code></td><td><code>{s.local_port ?? '—'}</code></td>
              <td>{s.active_state} / {s.sub_state} · {s.enabled_state}<br />{s.result}</td>
              <td>{day ? day.restarts + ' / ' + day.errors + (day.partial ? ' (неполно)' : '') : '—'}</td>
              <td>{reasons[s.reason] || s.reason}</td>
              <td><Button small className="maintenance-delete" disabled={locked || !s.fingerprint || !removable}
                onClick={() => s.fingerprint && onPreview({ operation: ghost ? 'remove_unowned_tunnel' : 'stop_remove_tunnel', target: s.unit, expected_fingerprint: s.fingerprint })}>{ghost ? 'Очистить' : running ? 'Остановить и удалить' : 'Удалить'}</Button></td>
            </tr>; })}
          </tbody></table></div>
          {!services.length && <p>Дополнительные SSH-службы не обнаружены в прочитанной области.</p>}
          <p className="feature-hint">SSH-службы без ссылок в YAML/Xray можно остановить и удалить вручную, даже если systemd показывает active или auto-restart и владение Nodekit не подтверждено. Это прервёт соединения через выбранную службу. Если unit уже отсутствует, можно очистить запись. Неизвестные форматы и используемые пулы защищены.</p>
        </div>
        <div className="report-section">
          <h3>Последние события SSH-туннелей</h3>
          {current ? <>
            <label htmlFor="maintenance-log-unit">Служба</label>
            <select id="maintenance-log-unit" value={current.unit} onChange={e => setSelected(e.target.value)}>
              {histories.map(h => <option key={h.unit} value={h.unit}>{h.unit}</option>)}
            </select>
            <p className="muted">{current.history?.status === 'partial' ? 'Неполный журнал' : current.history?.status === 'available' ? 'Журнал прочитан' : 'Журнал недоступен'} · NRestarts: {current.history?.n_restarts ?? '—'}</p>
            <div className="table-scroll"><table className="data-table"><thead><tr><th>Время</th><th>Событие</th></tr></thead><tbody>
              {(current.history?.recent_events || []).map((e, i) => <tr key={i}><td>{formatDate(e.at)}</td><td>{errorLabels[e.kind] || e.kind}</td></tr>)}
            </tbody></table></div>
            {!current.history?.recent_events?.length && <p>Распознанных событий нет в доступном отчёте.</p>}
          </> : <p>Нет обнаруженных SSH-служб.</p>}
          <p className="feature-hint">До 50 последних распознанных событий на службу. Сырые сообщения с возможными секретами не передаются.</p>
        </div>
        <div className="report-section">
          <h3>Журналы и временные файлы</h3>
          <p>Системный журнал: {report.journal_usage ?? 'размер недоступен'}</p>
          <Button disabled={locked || report.journal_usage === null} onClick={() => onPreview({ operation: 'vacuum_journal' })}>Удалить архивы journald старше 30 дней</Button>
          <p className="feature-hint">Действует на архивные журналы всей VPS, не только SSH; старые записи входа также могут исчезнуть. Активные файлы и auth.log не обнуляются. Операция только вручную через план.</p>
          <h4>Приватные диагностические логи старше 7 дней</h4>
          <div className="table-scroll"><table className="data-table"><thead><tr><th>Файл</th><th>Размер</th><th>Изменён</th><th>Действие</th></tr></thead><tbody>
            {report.temp_logs.map(l => <tr key={l.name}><td><code>{l.name}</code></td><td>{formatBytes(l.bytes)}</td><td>{formatDate(l.modified_at)}</td>
              <td><Button small disabled={locked} onClick={() => onPreview({ operation: 'remove_temp_log', target: l.name, expected_fingerprint: l.fingerprint })}>Удалить лог</Button></td></tr>)}
          </tbody></table></div>
          {!report.temp_logs.length && <p>Подходящих старых диагностических логов не найдено.</p>}
        </div>
        <div className="report-section">
          <h3>Последние успешные подключения к SSH</h3>
          <p className="muted">{report.logins.status === 'unavailable' ? 'Журнал SSH недоступен' : report.logins.status === 'partial' ? 'Неполные данные' : 'Прочитан доступный журнал'} · до 50 записей за 7 дней. Включает автоматические подключения.</p>
          <div className="table-scroll"><table className="data-table"><thead><tr><th>Время</th><th>Пользователь</th><th>Источник</th><th>Метод</th></tr></thead><tbody>
            {report.logins.entries.map((l, i) => <tr key={i}><td>{formatDate(l.at)}</td><td>{l.user}</td><td><code>{l.address} · {l.port}</code></td><td>{l.method}</td></tr>)}
          </tbody></table></div>
          {!report.logins.entries.length && <p>Успешные входы не найдены в прочитанных записях.</p>}
        </div>
      </>}
    </div>
  </section>;
}
