import sys, os, json, subprocess
# корень проекта на sys.path: запуск и `python -m lib.bond_coupons`, и по пути
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import datetime, date, timedelta
from lib.moex.helpers import load_env

sys.stdin.reconfigure(encoding='utf-8', errors='replace')
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

load_env()

def curl_get_bond(url, proxy=False, timeout=20):
    cmd = ["curl.exe", "-sk", "--connect-timeout", "15", "--max-time", str(timeout)]
    if proxy:
        p = os.getenv("PROXY")
        if p:
            cmd += ["--socks5", p.replace("socks5://", "")]
    result = subprocess.run(cmd + [url], capture_output=True)
    if result.returncode != 0 or not result.stdout:
        return None
    try:
        return json.loads(result.stdout.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None

BONDS_FILE = "bonds.txt"
BOND_CACHE = "temp/bond_map.json"
CACHE_TTL_DAYS = 1
BONDIZATION_CACHE = "temp/bondization_cache.json"
BONDIZATION_TTL_DAYS = 7

def parse_bonds_txt():
    result = []
    with open(BONDS_FILE, encoding="utf-8") as f:
        header = f.readline()
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            # cols: номер, Инструмент, % активов, Вид, Позиция
            if len(parts) >= 5:
                name = parts[1].strip()
                try:
                    position = int(parts[4].strip())
                except ValueError:
                    position = 0
                if position > 0:
                    result.append((name, position))
    return result

def fetch_bond_list():
    url = (
        "https://iss.moex.com/iss/engines/stock/markets/bonds/securities.json"
        "?iss.meta=off&iss.only=securities"
        "&securities.columns=SECID,SHORTNAME,ISIN"
    )
    data = curl_get_bond(url)
    if not data:
        data = curl_get_bond(url, proxy=True)
    if not data:
        # НЕ пустой список: пустой mapping {} — иначе кэш bond_map заполнится
        # списком и find_secid (bond_map.items()) падал с AttributeError.
        return {}
    rows = data.get("securities", {}).get("data", [])
    mapping = {}
    for r in rows:
        secid = r[0]
        sname = r[1] or ""
        isin = r[2] or ""
        mapping[secid] = {"shortname": sname, "isin": isin}
    return mapping

def load_bond_map():
    if os.path.exists(BOND_CACHE):
        mtime = os.path.getmtime(BOND_CACHE)
        age = datetime.now().timestamp() - mtime
        if age < CACHE_TTL_DAYS * 86400:
            with open(BOND_CACHE, encoding="utf-8") as f:
                cached = json.load(f)
            # кэш могли записать список/мусор — отдаём только dict
            if isinstance(cached, dict):
                return cached
            return {}
    mapping = fetch_bond_list()
    os.makedirs("temp", exist_ok=True)
    with open(BOND_CACHE, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=2)
    return mapping

def find_secid(name, bond_map):
    name_lower = name.lower().replace(" ", "").replace("-", "").replace(".", "")
    for secid, info in bond_map.items():
        sname = info.get("shortname", "").lower().replace(" ", "").replace("-", "").replace(".", "")
        if name_lower == sname:
            return secid
    for secid, info in bond_map.items():
        sname = info.get("shortname", "")
        if name.lower() in sname.lower():
            return secid
    return None

COUPON_CACHE_FILE = "temp/bond_coupon_cache.json"

def load_coupon_cache():
    if not os.path.exists(COUPON_CACHE_FILE):
        return {}
    try:
        with open(COUPON_CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}

def save_coupon_cache(cache):
    os.makedirs("temp", exist_ok=True)
    with open(COUPON_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, default=str)

def fetch_bond_coupon(secid, cache):
    now_ts = datetime.now().timestamp()
    stale = cache.get(secid) if isinstance(cache.get(secid), dict) else None
    if stale and isinstance(stale, dict) and "_ts" in stale:
        age = now_ts - stale["_ts"]
        if age < 86400:
            return stale
    url = (
        f"https://iss.moex.com/iss/engines/stock/markets/bonds/securities/{secid}.json"
        "?iss.meta=off&iss.only=securities"
        "&securities.columns=SECID,SHORTNAME,COUPONVALUE,NEXTCOUPON,COUPONPERIOD,MATDATE,FACEVALUE,COUPONPERCENT,ISIN"
    )
    data = curl_get_bond(url)
    if not data:
        data = curl_get_bond(url, proxy=True)
    if not data:
        # MOEX не ответил (погашенная/делистингованная бумага) — используем stale-кэш
        if stale and stale.get("COUPONVALUE") and stale.get("NEXTCOUPON"):
            return stale
        return None
    rows = data.get("securities", {}).get("data", [])
    if not rows:
        if stale and stale.get("COUPONVALUE") and stale.get("NEXTCOUPON"):
            return stale
        return None
    row = rows[0]
    cols = data["securities"]["columns"]
    result = dict(zip(cols, row))
    result["_ts"] = datetime.now().timestamp()
    cache[secid] = result
    return result

def _iso_date(value):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _to_float(value):
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _load_bondization_cache():
    try:
        with open(BONDIZATION_CACHE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_bondization_cache(cache):
    try:
        os.makedirs(os.path.dirname(BONDIZATION_CACHE), exist_ok=True)
        with open(BONDIZATION_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except OSError:
        pass


def fetch_bondization_coupons(secid):
    """Расписание купонов из /securities/<SECID>/bondization.json:
    [(date, value|None)]. None — купон периода ещё не определён (флоатеры/ОФЗ-ПК).
    Кэш temp/bondization_cache.json (TTL BONDIZATION_TTL_DAYS)."""
    cache = _load_bondization_cache()
    hit = cache.get(secid)
    now_ts = datetime.now().timestamp()
    if isinstance(hit, dict) and hit.get("coupons") is not None:
        if now_ts - float(hit.get("_ts") or 0) < BONDIZATION_TTL_DAYS * 86400:
            return [(_iso_date(d), v) for d, v in hit["coupons"] if _iso_date(d)]

    url = (f"https://iss.moex.com/iss/securities/{secid}/bondization.json"
           "?iss.meta=off&iss.only=coupons")
    data = curl_get_bond(url)
    if not data:
        data = curl_get_bond(url, proxy=True)
    if not data:
        return []
    block = data.get("coupons") or {}
    cols = block.get("columns") or []
    rows = block.get("data") or []
    out = []
    for row in rows:
        rec = dict(zip(cols, row))
        d = _iso_date(rec.get("coupondate"))
        if not d:
            continue
        v = rec.get("value")
        out.append((d, _to_float(v) if v not in (None, "") else None))
    out.sort(key=lambda x: x[0])
    if out:  # пустое расписание не кэшируем — на следующем прогоне попробуем снова
        cache[secid] = {"_ts": now_ts, "coupons": [[d.isoformat(), v] for d, v in out]}
        _save_bondization_cache(cache)
    return out


def coupon_dates_from_bondization(secid):
    """Запасной путь, когда в блоке securities COUPONVALUE=0 (флоатеры/ОФЗ-ПК):
    расписание берём из bondization, неизвестные будущие купоны оцениваем
    последним известным значением. Возвращает (dates, estimated_dates)."""
    raw = fetch_bondization_coupons(secid)
    if not raw:
        return [], set()
    last = None
    dates, estimated = [], set()
    for d, v in raw:
        if v is not None:
            last = v
            dates.append((d, v))
        elif last is not None:
            dates.append((d, last))
            estimated.add(d)
    return dates, estimated


def coupon_schedule(secid, info, date_from=None):
    """Единая точка для купонов: (dates, mat_date, face_value, estimated_dates).

    Основной путь — compute_coupon_dates (COUPONVALUE из securities). Если там
    COUPONVALUE=0/пусто — расписание из bondization; неизвестные будущие купоны
    (value=None) оцениваются последним известным значением и попадают в
    estimated_dates."""
    dates, mat_date, face_value = compute_coupon_dates(info, date_from)
    if dates:
        return dates, mat_date, face_value, set()
    dates, estimated = coupon_dates_from_bondization(secid)
    if not dates:
        return [], mat_date, face_value, set()
    mat_date = _iso_date(info.get("MATDATE"))
    face_value = _to_float(info.get("FACEVALUE"))
    return dates, mat_date, face_value, estimated


def compute_coupon_dates(info, date_from=None):
    val = info.get("COUPONVALUE")
    next_c = info.get("NEXTCOUPON")
    period = info.get("COUPONPERIOD")
    mat = info.get("MATDATE")
    if not val or not next_c:
        return [], None, 0
    face_value = info.get("FACEVALUE")
    try:
        face_value = float(face_value) if face_value else 0
    except (TypeError, ValueError):
        face_value = 0
    try:
        val = float(val)
    except (TypeError, ValueError):
        val = 0
    try:
        period = int(period) if period else 182
    except (TypeError, ValueError):
        period = 182
    dates = []
    d = datetime.strptime(next_c, "%Y-%m-%d").date()
    next_coupon_date = d  # save for backward calculation
    mat_date = None
    if mat:
        try:
            mat_date = datetime.strptime(mat, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            pass
    while True:
        dates.append((d, val))
        if mat_date and d >= mat_date:
            break
        if len(dates) > 100:
            break
        d += timedelta(days=period)
        if mat_date and d > mat_date:
            break
    # Backward: generate dates before NEXTCOUPON within query range
    if date_from:
        bd = next_coupon_date - timedelta(days=period)
        while bd >= date_from:
            dates.append((bd, val))
            bd -= timedelta(days=period)
    dates.sort(key=lambda x: x[0])
    return dates, mat_date, face_value

def main():
    import argparse
    parser = argparse.ArgumentParser(prog="python -m lib.bond_coupons", description="Расчёт купонных выплат по облигациям")
    parser.add_argument("--bond", help="Фильтр по конкретной облигации (название из bonds.txt)")
    parser.add_argument("--week", action="store_true", help="Купоны на этой неделе")
    parser.add_argument("--month", action="store_true", help="Купоны в этом месяце")
    parser.add_argument("--next-month", dest="next_month", action="store_true", help="Купоны в следующем месяце")
    parser.add_argument("--from", dest="date_from", help="Начало периода (YYYY-MM-DD)")
    parser.add_argument("--to", dest="date_to", help="Конец периода (YYYY-MM-DD)")
    args = parser.parse_args()

    today = date.today()
    if args.week:
        date_from = today - timedelta(days=today.weekday())
        date_to = date_from + timedelta(days=6)
    elif args.month:
        date_from = today.replace(day=1)
        if today.month == 12:
            date_to = today.replace(year=today.year+1, month=1, day=1) - timedelta(days=1)
        else:
            date_to = today.replace(month=today.month+1, day=1) - timedelta(days=1)
    elif args.next_month:
        if today.month == 12:
            date_from = today.replace(year=today.year+1, month=1, day=1)
        else:
            date_from = today.replace(month=today.month+1, day=1)
        if date_from.month == 12:
            date_to = date_from.replace(year=date_from.year+1, month=1, day=1) - timedelta(days=1)
        else:
            date_to = date_from.replace(month=date_from.month+1, day=1) - timedelta(days=1)
    elif args.date_from:
        date_from = datetime.strptime(args.date_from, "%Y-%m-%d").date()
        date_to = datetime.strptime(args.date_to, "%Y-%m-%d").date() if args.date_to else date_from + timedelta(days=365)
    else:
        date_from = today
        date_to = today + timedelta(days=365)

    print(f"Период: {date_from} — {date_to}")
    print()

    portfolio = parse_bonds_txt()
    if not portfolio:
        print("Облигации не найдены в bonds.txt")
        return

    if args.bond:
        name_lower = args.bond.lower()
        portfolio = [(n, p) for n, p in portfolio if name_lower in n.lower()]
        if not portfolio:
            print(f"Облигация '{args.bond}' не найдена в портфеле")
            return

    print("Загружаю справочник облигаций MOEX...")
    bond_map = load_bond_map()
    print(f"Загружено {len(bond_map)} облигаций")
    print("Загружаю кэш купонов...")
    coupon_cache = load_coupon_cache()
    print(f"  {len(coupon_cache)} записей")
    print()

    found_any = False
    grand_total = 0.0
    results = []
    skipped = {"not_found": 0, "no_data": 0, "zero_coupon": 0}

    for name, position in portfolio:
        secid = find_secid(name, bond_map)
        if not secid:
            skipped["not_found"] += 1
            continue
        info = fetch_bond_coupon(secid, coupon_cache)
        if not info:
            skipped["no_data"] += 1
            continue
        sname = info.get("SHORTNAME", name)
        dates, mat_date, face_value, estimated = coupon_schedule(secid, info, date_from)
        if not dates:
            skipped["zero_coupon"] += 1
            continue
        period_total = 0
        period_payments = []
        for d, v in dates:
            if date_from <= d <= date_to:
                payment = round(v * position, 2)
                label = "Купон (оценка)" if d in estimated else "Купон"
                if mat_date and d == mat_date and face_value:
                    fv_payment = round(face_value * position, 2)
                    payment += fv_payment
                    label = "Купон + Погашение"
                period_total += payment
                period_payments.append((d, payment, label))
        if mat_date and face_value and date_from <= mat_date <= date_to:
            already = any(d == mat_date for d, _, _ in period_payments)
            if not already:
                fv_payment = round(face_value * position, 2)
                period_total += fv_payment
                period_payments.append((mat_date, fv_payment, "Погашение"))
        if not period_payments:
            continue
        found_any = True
        grand_total += period_total
        isin = info.get("ISIN", "")
        coupon_pct = info.get("COUPONPERCENT", "")

        # Merge sort by date
        period_payments.sort(key=lambda r: r[0])
        results.append((sname, name, position, period_payments, period_total, isin, coupon_pct))

    if not found_any:
        print("Купонных выплат в выбранном периоде нет")
        return

    results.sort(key=lambda r: r[3][0][0])

    print("=" * 70)
    for sname, name, position, payments, total, isin, pct in results:
        pct_str = f" ({pct}%)" if pct else ""
        print(f"  {sname}{pct_str}")
        print(f"    ISIN: {isin}  |  Позиция: {position} шт.")
        for d, p, label in payments:
            note = {"Купон (оценка)": "оценка", "Купон + Погашение": "купон + погашение",
                    "Погашение": "погашение"}.get(label)
            suffix = f"  ({note})" if note else ""
            print(f"      {d} — {p:,.2f} ₽{suffix}")
        print(f"    Итого: {total:,.2f} ₽")
        print()
    print("=" * 70)
    print(f"  ВСЕГО К ВЫПЛАТЕ: {grand_total:,.2f} ₽")
    if any(skipped.values()):
        parts = []
        if skipped["not_found"]:
            parts.append(f"{skipped['not_found']} не найдены на MOEX")
        if skipped["zero_coupon"]:
            parts.append(f"{skipped['zero_coupon']} без расписания купонов")
        if skipped["no_data"]:
            parts.append(f"{skipped['no_data']} без данных")
        print(f"  Пропущено: {', '.join(parts)}")
    print("=" * 70)

    now_ts = datetime.now().timestamp()
    for v in coupon_cache.values():
        if isinstance(v, dict) and "_ts" not in v:
            v["_ts"] = now_ts
    save_coupon_cache(coupon_cache)

if __name__ == "__main__":
    main()
