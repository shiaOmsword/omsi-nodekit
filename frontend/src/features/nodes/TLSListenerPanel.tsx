import type { TLSListenerFinding } from '../../types';
import { Button } from '../../framework/components';
import { formatDate } from '../../app/format';

export function TLSListenerPanel({ items, busy, onRefresh, onRenew }: {
  items?: TLSListenerFinding[]; busy: boolean;
  onRefresh: () => void; onRenew: (port: number, expectedCA: string) => void;
}) {
  return <section className="card">
    <div className="section-heading">
      <div><h2>SSH-TLS сертификаты</h2><p>Управляемые TLS-серверы этой VPS: срок действия, таймер и результат продления.</p></div>
      <Button disabled={busy} onClick={onRefresh}>Обновить</Button>
    </div>
    <div className="card-content">
      {!items?.length ? <p className="feature-hint">Управляемые TLS-серверы не обнаружены. Ручные stunnel и самоподписанные сертификаты Nodekit не заменяет автоматически.</p> :
        <div className="table-scroll"><table className="data-table">
          <thead><tr><th>Сервер</th><th>Сертификат до</th><th>CA до</th><th>Автопродление</th><th>Последняя проверка</th><th>Действие</th></tr></thead>
          <tbody>{items.map(item => {
            const days = item.not_after ? Math.ceil((Date.parse(item.not_after) - Date.now()) / 86400000) : null;
            return <tr key={item.port}>
              <td><strong>TCP {item.port}</strong><p>{item.server_name || '—'}</p></td>
              <td>{formatDate(item.not_after || null)}{days !== null && Number.isFinite(days) && <p className={days <= 30 ? 'report-warning' : 'muted'}>{days <= 0 ? 'Истёк' : `Осталось ${days} дн.`}</p>}</td>
              <td>{formatDate(item.ca_not_after || null)}</td>
              <td>{item.mode === 'legacy' ? 'Старый сертификат — требуется переход на новый listener' : item.mode === 'invalid' ? 'Проверка владения не прошла' : item.timer_active ? 'Ежедневно · за 30 дней' : 'Таймер выключен / неактивен'}</td>
              <td>{item.last_state === 'unknown' ? 'Нет данных' : item.last_state === 'error' ? 'Ошибка' : item.last_state === 'renewed' ? 'Сертификат обновлён' : 'Срок проверен'}
                {item.last_attempt && <p>{formatDate(item.last_attempt)}</p>}
                {item.error && <p className="report-warning">{item.error}</p>}
              </td>
              <td><Button small disabled={busy || item.mode !== 'managed' || !item.ca_sha256}
                onClick={() => item.ca_sha256 && onRenew(item.port, item.ca_sha256)}>Продлить сейчас</Button></td>
            </tr>;
          })}</tbody>
        </table></div>}
      <p className="feature-hint">Продление не меняет доверенный CA и ключи SSH. Перезапуск общего TLS-сервера кратковременно прерывает все его туннели. Статус обновляется при обнаружении или ручном продлении.</p>
    </div>
  </section>;
}
