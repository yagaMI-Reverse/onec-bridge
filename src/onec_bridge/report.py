"""HTML-отчёт прогона: KPI + журнал операций со светофором.

Один самодостаточный файл: ни CDN, ни сборки, ни шрифтов извне -- отчёт должен
открываться у бухгалтера на машине без интернета и уходить в скриншот.

Доступность: статус передаётся не только цветом (значок + подпись), контраст
проверен для светлой и тёмной темы, анимации выключаются при prefers-reduced-motion.
"""

from __future__ import annotations

import datetime as _dt
import html
from pathlib import Path

from .models import Action, Light
from .pipeline import RunResult

_LIGHT_LABEL = {
    Light.GREEN: "Зелёный",
    Light.YELLOW: "Жёлтый",
    Light.RED: "Красный",
}
_ACTION_LABEL = {
    Action.CREATED: "документ создан",
    Action.DUPLICATE_SKIPPED: "дубль отсечён",
    Action.CLARIFICATION: "запрос на уточнение",
    Action.EXCEPTION: "очередь исключений",
    Action.ERROR: "ошибка обмена",
}

_CSS = """
:root{
  --bg:#f8fafc; --surface:#ffffff; --surface-2:#f1f5f9; --fg:#0f172a; --fg-muted:#475569;
  --border:#dbeafe; --primary:#1e40af; --accent:#b45309;
  --green:#15803d; --green-bg:#dcfce7; --yellow:#a16207; --yellow-bg:#fef3c7;
  --red:#b91c1c; --red-bg:#fee2e2; --shadow:0 1px 2px rgba(15,23,42,.06),0 8px 24px rgba(15,23,42,.06);
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#0b1220; --surface:#111a2e; --surface-2:#0f1728; --fg:#e2e8f0; --fg-muted:#94a3b8;
    --border:#1e293b; --primary:#60a5fa; --accent:#fbbf24;
    --green:#4ade80; --green-bg:#052e16; --yellow:#fbbf24; --yellow-bg:#3f2d05;
    --red:#f87171; --red-bg:#450a0a; --shadow:0 1px 2px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.35);
  }
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
  font-family:"Segoe UI",Inter,system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
  font-size:16px;line-height:1.55;-webkit-font-smoothing:antialiased}
.wrap{max-width:1200px;margin:0 auto;padding:32px 20px 64px}
header h1{font-size:1.6rem;margin:0 0 4px;letter-spacing:-.01em}
header p{margin:0;color:var(--fg-muted);font-size:.95rem}
.badge{display:inline-block;margin-top:12px;padding:4px 10px;border-radius:999px;
  background:var(--surface-2);border:1px solid var(--border);color:var(--fg-muted);font-size:.8rem}
.kpis{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));margin:24px 0 8px}
.kpi{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:16px;box-shadow:var(--shadow)}
.kpi .label{font-size:.8rem;color:var(--fg-muted);text-transform:uppercase;letter-spacing:.04em}
.kpi .value{font-size:1.9rem;font-weight:600;margin-top:6px;
  font-variant-numeric:tabular-nums;font-family:Consolas,"SF Mono",ui-monospace,monospace}
.kpi .hint{font-size:.82rem;color:var(--fg-muted);margin-top:2px}
.kpi.green .value{color:var(--green)} .kpi.yellow .value{color:var(--yellow)} .kpi.red .value{color:var(--red)}
.bar{display:flex;height:12px;border-radius:999px;overflow:hidden;margin:20px 0 28px;border:1px solid var(--border)}
.bar span{display:block}
.bar .g{background:var(--green)} .bar .y{background:var(--yellow)} .bar .r{background:var(--red)}
h2{font-size:1.1rem;margin:32px 0 12px}
table{width:100%;border-collapse:collapse;background:var(--surface);border:1px solid var(--border);
  border-radius:14px;overflow:hidden;box-shadow:var(--shadow)}
thead th{text-align:left;font-size:.78rem;text-transform:uppercase;letter-spacing:.04em;
  color:var(--fg-muted);background:var(--surface-2);padding:10px 12px;border-bottom:1px solid var(--border)}
tbody td{padding:10px 12px;border-bottom:1px solid var(--border);vertical-align:top;font-size:.92rem}
tbody tr:last-child td{border-bottom:none}
td.num{text-align:right;font-variant-numeric:tabular-nums;
  font-family:Consolas,"SF Mono",ui-monospace,monospace;white-space:nowrap}
.status{display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:999px;
  font-size:.8rem;font-weight:600;white-space:nowrap}
.status svg{width:10px;height:10px;flex:none}
.status.green{background:var(--green-bg);color:var(--green)}
.status.yellow{background:var(--yellow-bg);color:var(--yellow)}
.status.red{background:var(--red-bg);color:var(--red)}
.purpose{max-width:42ch}
details{margin-top:6px}
details summary{cursor:pointer;color:var(--primary);font-size:.83rem;outline-offset:3px}
details summary:focus-visible{outline:2px solid var(--primary);border-radius:4px}
details ul{margin:6px 0 0 0;padding-left:18px;color:var(--fg-muted);font-size:.85rem}
.scroll{overflow-x:auto}
footer{margin-top:32px;color:var(--fg-muted);font-size:.83rem}
@media (prefers-reduced-motion: no-preference){
  details[open] ul{animation:fade .18s ease-out}
  @keyframes fade{from{opacity:0;transform:translateY(-2px)}to{opacity:1;transform:none}}
}
@media (max-width:640px){ .wrap{padding:20px 12px 48px} .kpi .value{font-size:1.5rem} }
"""

_DOT = '<svg viewBox="0 0 8 8" aria-hidden="true"><circle cx="4" cy="4" r="4" fill="currentColor"/></svg>'


def _esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def render(result: RunResult, out_path: Path, *, title: str = "onec-bridge — журнал прогона",
           note: str = "") -> Path:
    counts = result.counts
    total = max(counts["total"], 1)
    created = counts[Action.CREATED.value]
    duplicates = counts[Action.DUPLICATE_SKIPPED.value]
    errors = counts[Action.ERROR.value]

    kpis = [
        ("Операций в выписке", counts["total"], "", ""),
        ("Зелёные", counts[Light.GREEN.value], "разнесены правилами/LLM", "green"),
        ("Жёлтые", counts[Light.YELLOW.value], "запрос на уточнение", "yellow"),
        ("Красные", counts[Light.RED.value], "очередь исключений", "red"),
        ("Автоматически", f"{result.auto_rate * 100:.1f}%", "без участия человека", ""),
        ("Создано документов", created, "записей в 1С за прогон", ""),
        ("Отсечено дублей", duplicates, "ключ операции уже был в 1С", ""),
        ("Время прогона", f"{result.elapsed_s:.2f} с",
         f"{result.odata_requests} запросов к OData", ""),
    ]
    kpi_html = "".join(
        f'<div class="kpi {cls}"><div class="label">{_esc(label)}</div>'
        f'<div class="value">{_esc(value)}</div>'
        f'<div class="hint">{_esc(hint)}</div></div>'
        for label, value, hint, cls in kpis
    )

    bar = "".join(
        f'<span class="{cls}" style="width:{counts[light.value] / total * 100:.2f}%"></span>'
        for light, cls in ((Light.GREEN, "g"), (Light.YELLOW, "y"), (Light.RED, "r"))
    )

    rows = []
    for o in result.outcomes:
        p, d = o.payment, o.decision
        reasons = "".join(f"<li>{_esc(r)}</li>" for r in d.reasons) or "<li>—</li>"
        doc = _esc(o.doc_number or "—")
        if o.error:
            doc = f'<span style="color:var(--red)">{_esc(o.error)}</span>'
        rows.append(
            f"<tr>"
            f'<td class="num">{_esc(p.number)}</td>'
            f'<td class="num">{p.date:%d.%m.%Y}</td>'
            f'<td class="num">{p.amount:,.2f}</td>'.replace(",", " ")
            + f"<td>{'приход' if p.direction.value == 'in' else 'расход'}</td>"
            f"<td>{_esc(d.counterparty.name or p.counterparty_name)}</td>"
            f'<td class="purpose">{_esc(p.purpose) or "—"}'
            f"<details><summary>почему такое решение</summary><ul>{reasons}</ul></details></td>"
            f"<td>{_esc(d.cashflow_item or '—')}"
            + (f'<div class="hint" style="font-size:.78rem;color:var(--fg-muted)">источник: '
               f"{_esc(d.source)}</div>" if d.source != "none" else "")
            + "</td>"
            f'<td><span class="status {d.light.value}">{_DOT}{_LIGHT_LABEL[d.light]}</span>'
            f'<div style="font-size:.78rem;color:var(--fg-muted);margin-top:4px">'
            f"{_ACTION_LABEL[o.action]}</div></td>"
            f"<td>{doc}</td>"
            f"</tr>"
        )

    mode = "СУХОЙ ПРОГОН (в 1С ничего не писалось)" if result.dry_run else "запись в 1С включена"
    generated = _dt.datetime.now().strftime("%d.%m.%Y %H:%M")

    html_doc = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title><style>{_CSS}</style></head>
<body><div class="wrap">
<header>
  <h1>{_esc(title)}</h1>
  <p>Источник: <code>{_esc(Path(result.source).name)}</code> · {_esc(mode)} · сформирован {generated}</p>
  <div class="badge">Данные синтетические. Реальные выписки и реквизиты в проекте не используются.</div>
  {f'<div class="badge">{_esc(note)}</div>' if note else ''}
</header>
<section class="kpis">{kpi_html}</section>
<div class="bar" role="img" aria-label="Доли статусов: зелёные {counts[Light.GREEN.value]}, жёлтые {counts[Light.YELLOW.value]}, красные {counts[Light.RED.value]}">{bar}</div>
<h2>Журнал операций</h2>
<div class="scroll"><table>
<thead><tr><th>№</th><th>Дата</th><th>Сумма, ₽</th><th>Тип</th><th>Контрагент</th>
<th>Назначение платежа</th><th>Статья ДДС</th><th>Статус</th><th>Документ 1С</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<footer>Ошибок обмена: {errors}. Запросов к OData: {result.odata_requests}. Вызовов LLM: {result.llm_calls}.</footer>
</div></body></html>"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_doc, encoding="utf-8")
    return out_path
