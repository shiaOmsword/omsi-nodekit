import { useState } from 'react';
import type { TunnelFinding, TunnelHistoryWindow } from '../../types';
import { formatDate } from '../../app/format';

const periods = [
  { hours: 24, label: '24 часа' },
  { hours: 168, label: '7 дней' },
  { hours: 720, label: '30 дней' },
] as const;

export const errorLabels: Record<string, string> = {
  restart: "Запланирован автоматический перезапуск",
  timeout: 'Таймаут подключения / keepalive',
  refused: 'Соединение отклонено',
  disconnected: 'Соединение разорвано',
  network: 'Сеть или DNS недоступны',
  host_key: 'Проверка ключа сервера',
  auth: 'Ошибка аутентификации',
  listener: 'Ошибка локального порта',
  forward_failed: 'Ошибка TCP-канала forwarding',
};

function duration(seconds: number) {
  if (seconds === 0) return '0 с';
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  const rest = seconds % 60;
  return [hours && `${hours} ч`, minutes && `${minutes} мин`, rest && `${rest} с`].filter(Boolean).join(' ');
}

function HistoryChart({ window }: { window: TunnelHistoryWindow }) {
  const max = Math.max(1, ...window.buckets.flatMap(b => [b.restarts, b.errors]));
  return <>
    <div className="row-actions tunnel-history-legend">
      <span><i className="tunnel-history-key restarts" />Автоперезапуски</span>
      <span><i className="tunnel-history-key errors" />Ошибки SSH</span>
      <span className="muted">{window.hours === 24 ? 'По часам' : 'По суткам'} · максимум шкалы {max}</span>
    </div>
    <div className="tunnel-history-chart" role="img" aria-label="Распределение записанных ошибок и автоперезапусков">
      {window.buckets.map(b => <div key={b.start_at} className="tunnel-history-bar-pair"
        title={`${formatDate(b.start_at)} · перезапуски: ${b.restarts}; ошибки: ${b.errors}`}>
        <span className="restarts" style={{ height: `${b.restarts / max * 100}%` }} />
        <span className="errors" style={{ height: `${b.errors / max * 100}%` }} />
      </div>)}
    </div>
    <div className="tunnel-history-axis muted"><span>{formatDate(window.buckets[0]?.start_at)}</span><span>{formatDate(window.buckets.at(-1)?.start_at)}</span></div>
    <details className="report-details"><summary>Значения по интервалам</summary>
      <div className="table-scroll"><table className="data-table"><thead><tr><th>Начало интервала</th><th>Автоперезапуски</th><th>Ошибки</th></tr></thead><tbody>
        {window.buckets.map(b => <tr key={b.start_at}><td>{formatDate(b.start_at)}</td><td>{b.restarts}</td><td>{b.errors}</td></tr>)}
      </tbody></table></div>
    </details>
  </>;
}

export function TunnelHistoryPanel({ tunnels, observedAt }: { tunnels: TunnelFinding[]; observedAt?: string }) {
  const [hours, setHours] = useState<number>(24);
  const [selectedName, setSelectedName] = useState('');
  const rows = tunnels.map(t => ({ tunnel: t, window: t.history?.windows.find(w => w.hours === hours) }));
  const available = rows.filter(r => r.window);
  const selected = available.find(r => r.tunnel.name === selectedName) || available[0];
  const window = selected?.window;
  const history = selected?.tunnel.history;
  return <div className="report-section tunnel-history-panel">
    <div className="section-heading">
      <div><h3>История SSH-туннелей</h3><p>Записи systemd/journald на VPS · отчёт {formatDate(observedAt)}</p></div>
      <div className="row-actions"><label htmlFor="tunnel-history-period">Период</label>
        <select id="tunnel-history-period" value={hours} onChange={e => setHours(Number(e.target.value))}>
          {periods.map(p => <option key={p.hours} value={p.hours}>{p.label}</option>)}
        </select>
      </div>
    </div>
    {!rows.length || !rows.some(r => r.tunnel.history) ? <p>Обнови обнаружение, чтобы получить историю с VPS.</p> : <>
      <div className="table-scroll"><table className="data-table"><thead><tr>
        <th>Туннель</th><th>Автоперезапуски за период</th><th>Ошибки SSH</th><th>Эпизоды ошибок</th><th>Макс. интервал ошибок</th><th>NRestarts сейчас</th><th>Журнал</th>
      </tr></thead><tbody>
        {rows.map(({ tunnel, window: w }) => <tr key={tunnel.name}>
          <td><strong>{tunnel.name}</strong></td><td>{w?.restarts ?? '—'}</td><td>{w?.errors ?? '—'}</td>
          <td>{w?.episode_count ?? '—'}</td><td>{w?.episode_count ? duration(w.longest_episode_seconds) : '—'}</td>
          <td>{tunnel.history?.n_restarts ?? '—'}</td>
          <td>{!tunnel.history ? 'Нет отчёта' : tunnel.history.status === 'unavailable' ? 'Недоступен' : w?.partial ? 'Неполные данные' : !tunnel.history.first_entry_at ? 'Нет записей' : 'Прочитан'}</td>
        </tr>)}
      </tbody></table></div>
      <p className="feature-hint">NRestarts — текущий счётчик systemd, не число аварий за период. Эпизод объединяет соседние ошибки SSH с разрывом не более 90 секунд. Интервал от первой до последней ошибки не равен точному простою.</p>
      {available.length > 0 && window && history && <>
        <div className="row-actions tunnel-history-selection"><label htmlFor="tunnel-history-name">Детали туннеля</label>
          <select id="tunnel-history-name" value={selected.tunnel.name} onChange={e => setSelectedName(e.target.value)}>
            {available.map(r => <option key={r.tunnel.name} value={r.tunnel.name}>{r.tunnel.name}</option>)}
          </select>
        </div>
        {window.partial && <p className="report-warning">Журнал за выбранный период прочитан не полностью. Показаны только найденные записи.</p>}
        <p className="muted">Прочитанные записи: {history.first_entry_at ? `${formatDate(history.first_entry_at)} — ${formatDate(history.last_entry_at)}` : 'нет'}</p>
        <HistoryChart window={window} />
        <h4>Причины ошибок</h4>
        {Object.keys(window.error_counts).length ? <div className="table-scroll"><table className="data-table"><thead><tr><th>Причина</th><th>Записей</th></tr></thead><tbody>
          {Object.entries(window.error_counts).sort((a, b) => b[1] - a[1]).map(([code, count]) => <tr key={code}><td>{errorLabels[code] || 'Другая ошибка SSH'}</td><td>{count}</td></tr>)}
        </tbody></table></div> : <p>Распознанных ошибок в прочитанных записях нет.</p>}
        <h4>Последние эпизоды ошибок ({window.episodes.length} из {window.episode_count})</h4>
        {window.episodes.length ? <div className="table-scroll"><table className="data-table"><thead><tr><th>Первая ошибка</th><th>Последняя ошибка</th><th>Интервал</th><th>Записей</th></tr></thead><tbody>
          {window.episodes.map(e => <tr key={e.first_at}><td>{formatDate(e.first_at)}</td><td>{formatDate(e.last_at)}</td><td>{duration(Math.max(0, (Date.parse(e.last_at) - Date.parse(e.first_at)) / 1000))}</td><td>{e.errors}</td></tr>)}
        </tbody></table></div> : <p>Эпизодов ошибок SSH в прочитанных записях нет.</p>}
      </>}
      <p className="feature-hint">История относится к имени службы, включая прежние endpoint. Ротация журнала может скрывать старые события. Отсутствие записей не доказывает непрерывную доступность; успешный HTTPS-выход этой статистикой не измеряется.</p>
    </>}
  </div>;
}
