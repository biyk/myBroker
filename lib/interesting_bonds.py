"""Раздел «Интересные облигации» → список ISIN (последний шаг пайплайна).

После финальной обработки берём облигации из `working.json` (ключ `bonds`), для каждой
резолвим ISIN через MOEX и складываем в `interesting_bonds.md` — только ISIN, в столбик
(по одному на строку). Правило заказчика: НОВАЯ облигация (ISIN, которого ещё нет в файле)
дописывается в список; уже имеющиеся не дублируются.

Правила резолва (как договорились):
  · «ГПБ Финанс 001Р-07Р» — запрос на MOEX, берём ЕЁ код; такого выпуска на MOEX нет → пропуск;
  · «корпоративные облигации» — категорийная (неконкретная) запись → пропуск;
  · ISIN пишем только подтверждённый MOEX: значение из сообщения, которого нет в справочнике
    MOEX, НЕ доверяем (модель часто даёт несуществующий/устаревший/чужой код);
  · чтобы не брать чужого эмитента, помимо совпадения номера выпуска требуем общего корня
    названия (longest common substring букв ≥ 3): «Самолет»↔«Азот» дают лишь «гк»=2 → мимо.

Два слоя резолва:
  · offline (без сети по бондам): точное совпадение нормализованного имени со шортнеймом MOEX
    + ISIN сообщения, если он есть в справочнике. Быстрый, безопасный (0 ложных).
  · live (--live по умолчанию): на каждую нерезолвленную запись — запрос поиска MOEX
    (iss/securities.json?q=). --offline отключает сеть entirely.

Справочник MOEX (все облигации + ISIN) — через bond_coupons.load_bond_map(): ОДИН сетевой
запрос на весь список (кэш temp/bond_map.json, TTL 1 день), а не по бумаге.
"""
import argparse
import difflib
import json
import os
import re
import sys
import time
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import bond_coupons as bc  # noqa: E402  (свой curl_get_bond с proxy-fallback)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MD_FILE = os.path.join(ROOT, "interesting_bonds.md")
SKIPPED_FILE = os.path.join(ROOT, "temp", "interesting_bonds_skipped.md")
# служебные файлы памяти о ручных правках владельца interesting_bonds.md:
IGNORED_FILE = os.path.join(ROOT, "temp", "interesting_bonds_ignored.txt")        # убрано вручную — не возвращаем
LASTWRITTEN_FILE = os.path.join(ROOT, "temp", "interesting_bonds_last.txt")        # что мы писали в прошлый раз
WORKING_FILE = os.path.join(ROOT, "working.json")
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{10}$")
LIVE_PAUSE = 0.7       # пауза между live-запросами к MOEX (не банить)
LIVE_MIN_RATIO = 0.55  # порог похожести имени на шортнейм MOEX
LIVE_MIN_LCS = 3       # мин. длина общего корневого куска букв (защита от чужого эмитента)

_TR = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "x", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
    "ь": "", "ы": "y", "э": "e", "ю": "yu", "я": "ya", "і": "i",
})
# категорийные / неконкретные записи — класс, а не выпуск: пропускаем всегда
_CATEGORY = ("облигаци", "bond", "флоатер", "фикс", "американск", "российск", "длинн",
             "коротк", "летни", "рейтинг", "эмитент", "индекс", "субиндекс", "суперфин")


def norm(s):
    """Нижний регистр, кириллица→латиница, только [a-z0-9], ведущие нули групп срезаны."""
    s = (s or "").lower().translate(_TR)
    s = re.sub(r"[^a-z0-9]", "", s)
    s = re.sub(r"(?<=\d)0+(?=\d)", "", s)
    s = re.sub(r"(?<![a-z])0+(\d)", r"\1", s)
    return s


def letters(s):
    return re.sub(r"[^a-z]", "", s)


def last_num(s):
    """Номер выпуска = последний цифровой токен без ведущих нулей:
    «001Р-07Р»→7, «ОФЗ 26243»→26243, «Селигдар2Р»→2. Нет цифр → None."""
    m = re.findall(r"\d+", s or "")
    return str(int(m[-1])) if m else None


def common_root(a, b):
    """Длина самого длинного общего куска строк (для защиты от чужого эмитента)."""
    return difflib.SequenceMatcher(None, a, b).find_longest_match(0, len(a), 0, len(b)).size


class Resolver:
    def __init__(self):
        self.bm = bc.load_bond_map() or {}
        self.isin_set = {info.get("isin") for info in self.bm.values() if info.get("isin")}
        self.norm_index = {}
        for sid, info in self.bm.items():
            self.norm_index.setdefault(norm(info.get("shortname", "")), []).append(info)

    @staticmethod
    def is_category(name):
        low = (name or "").lower().replace("-", " ").replace("  ", " ")
        return any(w in low for w in _CATEGORY)

    def offline(self, name, isin):
        if name and self.is_category(name):
            return None, None
        qn = norm(name)
        if qn and qn in self.norm_index:                      # 1) точный шортнейм MOEX
            got = self.norm_index[qn][0].get("isin")
            if got:
                return got, "exact"
        if isin and ISIN_RE.match(str(isin)) and isin in self.isin_set:  # 2) ISIN подтверждён
            return isin, "isin-confirmed"
        return None, None

    def live(self, name):
        """Запрос поиска MOEX по имени → облигации того же эмитента и выпуска → ISIN."""
        if not name or self.is_category(name):
            return None, None
        qn = norm(name)
        qnum = last_num(qn)
        qroot = letters(qn)
        if qnum is None or len(qroot) < LIVE_MIN_LCS:         # нет номера выпуска / пустой корень
            return None, "no-code"
        url = ("https://iss.moex.com/iss/securities.json?q=" + quote(name) +
               "&iss.meta=off&iss.only=securities"
               "&securities.columns=secid,shortname,isin,type,group&limit=40")
        data = bc.curl_get_bond(url) or bc.curl_get_bond(url, proxy=True)
        if not data:
            return None, "live-noanswer"
        rows = data.get("securities", {}).get("data", [])
        cols = data.get("securities", {}).get("columns", [])
        best, br = None, 0.0
        for r in rows:
            row = dict(zip(cols, r))
            if row.get("group") != "stock_bonds":
                continue
            csn = row.get("shortname") or ""
            if last_num(norm(csn)) != qnum:                   # не тот номер выпуска — мимо
                continue
            if common_root(qroot, letters(norm(csn))) < LIVE_MIN_LCS:  # чужой эмитент — мимо
                continue
            ratio = difflib.SequenceMatcher(None, qn, norm(csn)).ratio()
            if ratio > br:
                br, best = ratio, row
        if best and br >= LIVE_MIN_RATIO and best.get("isin"):
            return best["isin"], f"live({best.get('shortname')}|{br:.2f})"
        return None, None

    def resolve(self, name, isin, live=False):
        got, how = self.offline(name, isin)
        if got or not live:
            return got, how
        return self.live(name)


def read_existing_isins():
    """ISIN, уже лежащие в interesting_bonds.md (чтобы дописывать только новые)."""
    if not os.path.exists(MD_FILE):
        return []
    out = []
    with open(MD_FILE, encoding="utf-8") as f:
        for line in f:
            tok = line.strip()
            if ISIN_RE.match(tok):
                out.append(tok)
    return out


def read_set_file(path):
    """Список ISIN из служебного файла (по строке на ISIN, без дублей)."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            tok = line.strip()
            if ISIN_RE.match(tok) and tok not in out:
                out.append(tok)
    return out


def write_set_file(path, isins):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(isins) + ("\n" if isins else ""))


def write_md(isins, header_note):
    os.makedirs(os.path.dirname(SKIPPED_FILE), exist_ok=True)
    lines = ["# Интересные облигации — ISIN", "", f"> {header_note}", ""]
    lines += list(isins)
    with open(MD_FILE, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")


def load_bonds():
    if not os.path.exists(WORKING_FILE):
        return []
    with open(WORKING_FILE, encoding="utf-8") as f:
        return json.load(f).get("bonds", [])


def run(live=True, reset=False, verbose=True):
    """Собрать ISIN из working.json:bonds; в interesting_bonds.md дописать НОВЫЕ (не дублируя).
    reset=True — переписать файл заново только текущим набором. Возвращает (isins_all, new)."""
    bonds = load_bonds()
    res = Resolver()
    resolved = {}   # isin -> (name, how)
    skipped = []    # (name, reason)
    seen = set()
    for b in bonds:
        name, isin = b.get("name"), b.get("isin")
        key = (name, isin)
        if key in seen:
            continue
        seen.add(key)
        got, how = res.resolve(name, isin, live=live)
        if live and not got:
            time.sleep(LIVE_PAUSE)
        if got:
            resolved.setdefault(got, (name, how))
        else:
            skipped.append((name, how or "unresolved"))

    # память о ручных правках владельца: сравниваем что писали в прошлый раз с тем, что сейчас в файле
    existing = [] if reset else read_existing_isins()
    prev_written = read_set_file(LASTWRITTEN_FILE)
    ignored = set(read_set_file(IGNORED_FILE))
    if not reset:
        # владелец УБРАЛ строку, которую мы раньше добавили, → больше не возвращаем
        removed = [i for i in prev_written if i not in set(existing)]
        if removed:
            print(f"  [бонды→ISIN] учтено удалений владельцем: {len(removed)}", flush=True)
            ignored.update(removed)

    # ISIN, убранные вручную, не должны ни дублироваться, ни возвращаться
    resolved_kept = {k: v for k, v in resolved.items() if k not in ignored}
    merged, seen_i = [], set()
    for isin in existing + sorted(resolved_kept):
        if isin not in seen_i:
            seen_i.add(isin)
            merged.append(isin)
    new = [i for i in resolved_kept if i not in set(existing)]

    note = (f"ISIN резолв через MOEX ({'live+offline' if live else 'offline'}); "
            f"источник working.json:bonds ({len(bonds)} записей). "
            f"Всего в списке: {len(merged)}; новых добавлено: {len(new)}; "
            f"сегодня пропущено: {len(skipped)}; игнорируется (убрано вручную): {len(ignored)}.")
    write_set_file(IGNORED_FILE, sorted(ignored))
    write_set_file(LASTWRITTEN_FILE, merged)
    write_md(merged, note)
    with open(SKIPPED_FILE, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("# Пропущенные записи (не резолвится ISIN)\n\n")
        for nm, why in skipped:
            f.write(f"- [{why}] {nm!r}\n")
    if verbose:
        print(f"[interesting_bonds] {note}", flush=True)
        if new:
            print("  новые ISIN:", flush=True)
            for isin in new:
                nm, how = resolved[isin]
                print(f"    {isin}  <- {nm!r} [{how}]", flush=True)
        print(f"  список: {MD_FILE} | пропущенные: {SKIPPED_FILE} | игнор(убрано): {IGNORED_FILE}", flush=True)
    return merged, new


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m lib.interesting_bonds",
                                 description="ISIN интересных облигаций из working.json → interesting_bonds.md (столбик, дописывать новые)")
    ap.add_argument("--offline", action="store_true",
                    help="только офлайн-резолв (без сетевых запросов MOEX по бумаге)")
    ap.add_argument("--reset", action="store_true",
                    help="переписать interesting_bonds.md заново, не дописывая к существующему")
    args = ap.parse_args(argv)
    run(live=not args.offline, reset=args.reset)


if __name__ == "__main__":
    main()
