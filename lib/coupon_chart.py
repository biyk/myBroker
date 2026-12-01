# -*- coding: utf-8 -*-
"""
Генератор HTML-страницы с накопительным графиком купонных выплат.
Использует lib/bond_coupons.py для расчёта купонов по портфелю bonds.txt.

Запуск:
    python -m lib.coupon_chart                # горизонт 12 месяцев
    python -m lib.coupon_chart --months 24    # горизонт 24 месяца
Результат:
    coupons_chart.html
"""
import sys, os, json, argparse, webbrowser
from datetime import datetime, date, timedelta

sys.stdin.reconfigure(encoding='utf-8', errors='replace')
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

# корень проекта на sys.path: запуск и `python -m lib.coupon_chart`, и по пути
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.bond_coupons import (
    parse_bonds_txt, load_bond_map, find_secid,
    load_coupon_cache, save_coupon_cache, fetch_bond_coupon,
    coupon_schedule,
)


def collect_payments(months_ahead=12):
    """Собирает все будущие купонные выплаты по портфелю."""
    today = date.today()
    horizon_end = today + timedelta(days=months_ahead * 31)

    portfolio = parse_bonds_txt()
    if not portfolio:
        print("Портфель облигаций пуст")
        return [], []

    print("Загружаю справочник облигаций MOEX...")
    bond_map = load_bond_map()
    print(f"  {len(bond_map)} облигаций")

    print("Загружаю кэш купонов...")
    cache = load_coupon_cache()
    print(f"  {len(cache)} записей")

    # Fallback: некоторые погашенные/исключённые из листинга облигации
    # отсутствуют в свежем bond_map, но есть в кэше купонов — используем его
    def find_secid_fallback(name):
        secid = find_secid(name, bond_map)
        if secid:
            return secid
        # поиск в кэше купонов по SHORTNAME/SECID
        name_clean = name.lower().replace(" ", "").replace("-", "").replace(".", "")
        for csecid, info in cache.items():
            if not isinstance(info, dict):
                continue
            sname = str(info.get("SHORTNAME", "") or info.get("shortname", ""))
            sname_clean = sname.lower().replace(" ", "").replace("-", "").replace(".", "")
            if name_clean == sname_clean:
                return csecid
            if name.lower() in sname.lower():
                return csecid
            # также пробуем по SECID напрямую
            if csecid.lower().replace(" ", "").replace("-", "") == name_clean:
                return csecid
        return None

    events = []   # [(date_iso, name, isin, amount, kind)]
    skipped = []
    for name, position in portfolio:
        secid = find_secid_fallback(name)
        if not secid:
            skipped.append((name, "нет в справочнике"))
            continue
        info = fetch_bond_coupon(secid, cache)
        if not info:
            skipped.append((name, "нет данных MOEX"))
            continue
        dates, mat_date, face_value, estimated = coupon_schedule(secid, info)
        if not dates:
            skipped.append((name, "нет купонов"))
            continue
        isin = info.get("ISIN", "") or bond_map.get(secid, {}).get("isin", "")
        for d, val in dates:
            if d < today or d > horizon_end or position <= 0:
                continue
            amount = round(val * position, 2)
            kind = "купон"
            if mat_date and d >= mat_date and face_value:
                kind = "купон+погашение"
                amount = round(amount + face_value * position, 2)
            events.append({
                "date": d.isoformat(),
                "name": name,
                "isin": isin,
                "amount": amount,
                "kind": kind,
                "est": d in estimated,
            })

    save_coupon_cache(cache)

    events.sort(key=lambda e: e["date"])
    print(f"Событий: {len(events)}, пропущено облигаций: {len(skipped)}")
    for name, reason in skipped:
        print(f"  ! {name}: {reason}")
    return events, skipped


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Накопительный график купонных выплат</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-plugin-zoom@2.0.1/dist/chartjs-plugin-zoom.min.js"></script>
<style>
  :root {
    --bg: #0f1420; --panel: #171e2e; --border: #26304a;
    --text: #dbe3f4; --muted: #7d8aa8; --accent: #4da3ff; --green: #35c48d;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: "Segoe UI", Arial, sans-serif; padding: 18px;
  }
  h1 { font-size: 20px; margin: 0 0 14px; }
  .controls {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 12px 14px; margin-bottom: 16px;
  }
  .controls label { font-size: 13px; color: var(--muted); }
  .controls input[type=date], .controls select {
    background: #0c111c; color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 8px; font-size: 13px;
  }
  .controls button {
    background: var(--accent); border: none; color: #04101f; font-weight: 600;
    border-radius: 6px; padding: 7px 14px; cursor: pointer; font-size: 13px;
  }
  .controls button.secondary { background: #2a3654; color: var(--text); }
  .totals {
    display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px;
  }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px 16px; min-width: 170px;
  }
  .card .t { font-size: 12px; color: var(--muted); }
  .card .v { font-size: 20px; font-weight: 700; margin-top: 2px; }
  .grid { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; }
  @media (max-width: 1000px) { .grid { grid-template-columns: 1fr; } }
  .panel {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 14px;
  }
  .panel h2 { font-size: 15px; margin: 0 0 10px; }
  #chartBox { height: 420px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  th { color: var(--muted); font-weight: 600; position: sticky; top: 0; background: var(--panel); }
  #tableBox { max-height: 430px; overflow-y: auto; }
  .kind-redemption { color: #ffd479; }
  .hint { color: var(--muted); font-size: 12px; margin-top: 8px; }
</style>
</head>
<body>
<h1>💰 Накопительные поступления по купонам облигаций</h1>

<div class="controls">
  <label>С <input type="date" id="dateFrom"></label>
  <label>По <input type="date" id="dateTo"></label>
  <select id="preset">
    <option value="">— период —</option>
    <option value="month">Текущий месяц</option>
    <option value="quarter">Квартал</option>
    <option value="halfyear">Полгода</option>
    <option value="year">Год</option>
    <option value="all">Весь горизонт</option>
  </select>
  <button onclick="applyRange()">Показать</button>
  <button class="secondary" onclick="resetRange()">Сброс</button>
  <span style="width:1px;height:22px;background:var(--border)"></span>
  <label style="display:flex;align-items:center;gap:5px;color:var(--text)">
    <input type="checkbox" id="fCoupon" checked> Купоны
  </label>
  <label style="display:flex;align-items:center;gap:5px;color:var(--text)">
    <input type="checkbox" id="fRedemption" checked> Погашения
  </label>
  <label style="display:flex;align-items:center;gap:5px;color:var(--muted);font-size:12px">
    (включая «купон+погашение»)
  </label>
</div>

<div class="totals">
  <div class="card"><div class="t">Выплаты за период</div><div class="v" id="sumPeriod">—</div></div>
  <div class="card"><div class="t">Накоплено к концу периода</div><div class="v" id="cumEnd">—</div></div>
  <div class="card"><div class="t">Купоны за период</div><div class="v" id="sumCoupon" style="color:var(--accent)">—</div></div>
  <div class="card"><div class="t">Погашения за период</div><div class="v" id="sumRedemption" style="color:#ffd479">—</div></div>
  <div class="card"><div class="t">Событий</div><div class="v" id="cnt">—</div></div>
  <div class="card"><div class="t">Из них погашений</div><div class="v" id="redCount">—</div></div>
</div>

<div class="grid">
  <div class="panel">
    <h2>График поступлений</h2>
    <div id="chartBox"><canvas id="chart"></canvas></div>
    <div class="hint">Колёсико — зум, перетаскивание — панорама, двойной клик — сброс зума.</div>
  </div>
  <div class="panel">
    <h2>Детализация выплат</h2>
    <div id="tableBox">
      <table>
        <thead><tr><th>Дата</th><th>Облигация</th><th class="num">Сумма, ₽</th><th>Тип</th></tr></thead>
        <tbody id="tbody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const EVENTS = __EVENTS__;
const TODAY = "__TODAY__";
const HORIZON_END = "__HORIZON__";

let chart = null;

function fmt(n) {
  return n.toLocaleString("ru-RU", { maximumFractionDigits: 0 });
}

function initDates() {
  const f = document.getElementById("dateFrom");
  const t = document.getElementById("dateTo");
  f.value = TODAY; f.min = TODAY; f.max = HORIZON_END;
  t.value = HORIZON_END; t.min = TODAY; t.max = HORIZON_END;
}

function applyRange() {
  const from = document.getElementById("dateFrom").value || TODAY;
  const to = document.getElementById("dateTo").value || HORIZON_END;
  render(from, to);
}

function resetRange() {
  initDates();
  render(TODAY, HORIZON_END);
}

function presetChanged() {
  const p = document.getElementById("preset").value;
  if (!p) return;
  const start = new Date(TODAY);
  const end = new Date(start);
  if (p === "month") end.setMonth(end.getMonth() + 1);
  if (p === "quarter") end.setMonth(end.getMonth() + 3);
  if (p === "halfyear") end.setMonth(end.getMonth() + 6);
  if (p === "year") end.setFullYear(end.getFullYear() + 1);
  if (p === "all") end.setTime(new Date(HORIZON_END).getTime());
  const iso = d => d.toISOString().slice(0, 10);
  document.getElementById("dateFrom").value = iso(start);
  document.getElementById("dateTo").value = iso(end > new Date(HORIZON_END) ? new Date(HORIZON_END) : end);
  applyRange();
}

function render(from, to) {
  const showCoupon = document.getElementById("fCoupon").checked;
  const showRedemption = document.getElementById("fRedemption").checked;
  // kind: "купон" — чистый купон; "купон+погашение" — смешанное; погашения = все не-купоны
  const sel = EVENTS.filter(e =>
    e.date >= from && e.date <= to &&
    (e.kind === "купон" ? showCoupon : showRedemption)
  );

  // Накопительная сумма по дням (включая день перед периодом как стартовую точку)
  let beforeSum = 0;
  for (const e of EVENTS) {
    if (e.date >= from) continue;
    if (e.kind === "купон" ? showCoupon : showRedemption) beforeSum += e.amount;
  }

  const byDay = {};
  for (const e of sel) byDay[e.date] = (byDay[e.date] || 0) + e.amount;

  const labels = [];
  const cumData = [];
  const barData = [];
  let running = beforeSum;
  const days = Object.keys(byDay).sort();
  for (const d of days) {
    running += byDay[d];
    labels.push(d.slice(8, 10) + "." + d.slice(5, 7));
    cumData.push(Math.round(running));
    barData.push(Math.round(byDay[d]));
  }

  const sumPeriod = sel.reduce((s, e) => s + e.amount, 0);
  const sumCoup = sel.filter(e => e.kind === "купон").reduce((s, e) => s + e.amount, 0);
  const sumRed = sumPeriod - sumCoup;
  document.getElementById("sumPeriod").textContent = fmt(sumPeriod) + " ₽";
  document.getElementById("sumCoupon").textContent = fmt(sumCoup) + " ₽";
  document.getElementById("sumRedemption").textContent = fmt(sumRed) + " ₽";
  document.getElementById("cumEnd").textContent = fmt(running) + " ₽";
  document.getElementById("cnt").textContent = sel.length;
  document.getElementById("redCount").textContent =
    sel.filter(e => e.kind !== "купон").length;

  // Таблица
  const tbody = document.getElementById("tbody");
  tbody.innerHTML = "";
  for (const e of sel) {
    const tr = document.createElement("tr");
    const cls = e.kind === "купон" ? "" : ' class="kind-redemption"';
    tr.innerHTML =
      "<td>" + e.date.split("-").reverse().join(".") + "</td>" +
      "<td>" + e.name + "</td>" +
      '<td class="num">' + fmt(e.amount) + "</td>" +
      "<td" + cls + ">" + e.kind + (e.est ? " · оценка" : "") + "</td>";
    tbody.appendChild(tr);
  }

  // График
  const ctx = document.getElementById("chart");
  if (chart) chart.destroy();
  chart = new Chart(ctx, {
    type: "bar",
    data: {
      labels,
      datasets: [
        {
          label: "Выплата в день, ₽",
          data: barData,
          backgroundColor: "rgba(77,163,255,.45)",
          yAxisID: "y",
          order: 2,
        },
        {
          label: "Накопленно, ₽",
          data: cumData,
          type: "line",
          borderColor: "#35c48d",
          backgroundColor: "rgba(53,196,141,.12)",
          fill: true,
          tension: 0.25,
          pointRadius: 2,
          yAxisID: "y1",
          order: 1,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        y: {
          position: "left",
          title: { display: true, text: "Разовая выплата, ₽" },
          ticks: { callback: v => fmt(v) },
          grid: { color: "rgba(255,255,255,.05)" },
        },
        y1: {
          position: "right",
          title: { display: true, text: "Накопительно, ₽" },
          ticks: { callback: v => fmt(v) },
          grid: { drawOnChartArea: false },
        },
        x: { ticks: { maxRotation: 60, autoSkipPadding: 12 } },
      },
      plugins: {
        legend: { labels: { color: "#dbe3f4" } },
        tooltip: {
          callbacks: {
            label: c => c.dataset.label + ": " + fmt(c.parsed.y) + " ₽",
          },
        },
        zoom: {
          zoom: { wheel: { enabled: true }, pinch: { enabled: true }, mode: "x" },
          pan: { enabled: true, mode: "x" },
          limits: { x: { minRange: 5 } },
        },
      },
    },
  });
}

document.getElementById("preset").addEventListener("change", presetChanged);
document.getElementById("fCoupon").addEventListener("change", applyRange);
document.getElementById("fRedemption").addEventListener("change", applyRange);
initDates();
render(TODAY, HORIZON_END);
</script>
</body>
</html>
"""


def build_html(events, months_ahead=12):
    """Собрать HTML-строку графика по событиям (без записи на диск и без браузера)."""
    html = HTML_TEMPLATE.replace("__EVENTS__", json.dumps(events, ensure_ascii=False))
    html = html.replace("__TODAY__", date.today().isoformat())
    horizon = (date.today() + timedelta(days=months_ahead * 31)).isoformat()
    html = html.replace("__HORIZON__", horizon)
    return html


def write_html(events, months_ahead=12, out_path=None):
    """Записать coupons_chart.html; возвращает абсолютный путь. Без webbrowser —
    вызывается из пайплайна; авто-открытие окна остаётся только в main()."""
    out = out_path or os.path.abspath("coupons_chart.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(build_html(events, months_ahead))
    return out


def main():
    parser = argparse.ArgumentParser(prog="python -m lib.coupon_chart", description="HTML-график купонных выплат")
    parser.add_argument("--months", type=int, default=12, help="Горизонт в месяцах (по умолчанию 12)")
    args = parser.parse_args()

    events, _skipped = collect_payments(args.months)
    total = sum(e["amount"] for e in events)
    print(f"\nИтого выплат за {args.months} мес.: {total:,.2f} ₽".replace(",", " "))

    out = write_html(events, args.months)
    print(f"Сохранено: {out}")
    try:
        webbrowser.open("file:///" + out.replace("\\", "/"))
    except Exception:
        pass


if __name__ == "__main__":
    main()
