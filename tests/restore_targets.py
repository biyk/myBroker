"""Починка TARGETS/*.lua после трёх багов пайплайна:
  1) вытеснение «минимальный и максимальный уровень» -> съело ручные X5 3000/3603/1691.55,
     HEAD 5100/1954, GMKN 201;
  2) синтетический стоп round(цена*0.9) там, где в сообщении стопа не было;
  3) «Золото» ($4650/унция) матчалось подстрокой в «Южуралзолото» -> уровни в TARGET_UGLD.lua.

Dry-run по умолчанию: сначала план, --write применяет. Git HEAD — единственное место,
где сохранились уровни, выставленные вручную, поэтому перед записью всё копируется
в temp/targets_backup/. Классификация каждой строки Levels:
  * есть в HEAD                     -> уровень пользователя: остаётся, идёт ПЕРВЫМ
    (QUIK показывает только первые MAX_LINES строк таблицы, ручные не должны уезжать за край);
  * нет в HEAD, но число = target/stop сигнала, который и сейчас резолвится в этот файл
                                    -> линия пайплайна, помечаем `-- auto sid=...`;
  * нет в HEAD и число = round(цена*0.9) или round(цена*1.1) по кэшу цен
                                    -> выдуманный уровень, удаляем;
  * нет в HEAD, число принадлежит сигналу, который теперь резолвится в ДРУГОЙ файл или
    никуда                              -> загрязнение, удаляем;
  * нет в HEAD и объяснения нет     -> считаем ручным (неатрибутированное не трогаем).
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import config, targets, tickers  # noqa: E402

LEVELS_OPEN = re.compile(r"^\s*local\s+Levels\s*=\s*\{")
EPS = 0.005


def head_lines(ticker):
    """Строки файла из HEAD. None, если файл не под git (создан пайплайном)."""
    r = subprocess.run(["git", "show", f"HEAD:TARGETS/TARGET_{ticker}.lua"],
                       capture_output=True)
    if r.returncode:
        return None
    return r.stdout.decode("utf-8", "replace").splitlines()


def parse(lines):
    """-> [{'p': разбор, 'raw': строка}] только по строкам-уровням (в порядке файла)."""
    out = []
    for l in lines:
        p = targets._parse_line(l)
        if p:
            out.append({"p": p, "raw": l})
    return out


def num(v):
    """Число из поля сигнала или None (мусор вида '94.8-95.6' / {'min': 7.9} -> None)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    if isinstance(v, str):
        s = v.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
        try:
            return round(float(s), 2)
        except ValueError:
            return None
    return None


def cached_price(ticker):
    """Цена из price_cache/<T>_<дата>.json (самая свежая). None, если кэша нет."""
    if not ticker or not os.path.isdir(config.PRICE_CACHE_DIR):
        return None
    cand = sorted(f for f in os.listdir(config.PRICE_CACHE_DIR) if f.startswith(ticker + "_"))
    if not cand:
        return None
    try:
        with open(os.path.join(config.PRICE_CACHE_DIR, cand[-1]), encoding="utf-8") as f:
            return json.load(f).get("price")
    except Exception:
        return None


def signal_levels(sig, price):
    """Числа, которые сигнал вправе выложить в TARGETS по теперешним правилам."""
    out = []
    t, st, pct = num(sig.get("target")), num(sig.get("stop")), num(sig.get("target_pct"))
    for v in (t, st):
        if v is not None:
            out.append(v)
    if pct is not None and price:
        sign = -1 if (sig.get("direction") or "").lower() == "short" else 1
        out.append(round(price * (1 + sign * pct / 100), 2))
    return out


def build_index(signals):
    """-> (ticker -> [сигнал], все сигналы) с числами каждого сигнала."""
    by_ticker, alls = {}, []
    for s in signals:
        t, reason = tickers.resolve_verbose(s.get("name") or "", s.get("ticker") or "")
        price = cached_price(t)
        item = {"sid": s.get("sid"), "ticker": t, "reason": reason,
                "name": s.get("name"), "levels": signal_levels(s, price), "price": price,
                "verified": s.get("verified")}
        alls.append(item)
        if t:
            by_ticker.setdefault(t, []).append(item)
    return by_ticker, alls


def has(levels, lv):
    return any(abs(lv - x) < EPS for x in levels)


def classify(ticker, cur, by_ticker, alls, head_levels):
    """По одной записи на строку cur: (статус, пояснение, sid-для-метки)."""
    mine, sid_of = [], {}
    for it in by_ticker.get(ticker, []):
        for lv in it["levels"]:
            mine.append(lv)
            sid_of.setdefault(round(lv, 2), it["sid"])
    price = cached_price(ticker)
    out = []
    for e in cur:
        lv = e["p"]["level"]
        if has(head_levels, lv):
            out.append(("keep_head", "уровень из HEAD (ручной)", None))
        elif has(mine, lv):
            out.append(("keep_auto", f"число сигнала {sid_of.get(round(lv, 2))}",
                        sid_of.get(round(lv, 2))))
        elif price and (abs(lv - round(price * 0.9, 2)) < EPS
                        or abs(lv - round(price * 1.1, 2)) < EPS):
            out.append(("del", f"выдуманный уровень: {price} ×0.9 / ×1.1", None))
        else:
            alien = [it for it in alls if has(it["levels"], lv)]
            if alien:
                a = alien[0]
                out.append(("del", f"загрязнение: число сигнала {a['sid']} ({a['name']!r}) "
                                   f"→ {a['ticker'] or 'никуда (' + a['reason'] + ')'}", None))
            else:
                out.append(("protect", "нет в HEAD, не объяснён сигналом → считаем ручным", None))
    return out


def retag(raw, sid):
    """Добавить/заменить метку происхождения `-- auto sid=...` (эвакуация трогает только их)."""
    body = re.split(r"\s*--\s*auto\s+sid=", raw)[0].rstrip()
    if not body.endswith("},"):
        return raw
    return f"{body} -- auto sid={sid}"


def split_levels(lines):
    """(до, внутренность, после) таблицы Levels в файле или (None, None, None)."""
    for i, l in enumerate(lines):
        if LEVELS_OPEN.match(l):
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == "}":
                    return lines[:i + 1], lines[i + 1:j], lines[j:]
            break
    return None, None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="применить план (по умолчанию печать)")
    ap.add_argument("--ticker", default="", help="обработать один файл")
    ap.add_argument("--quiet", action="store_true", help="не печатать строки, только итог")
    args = ap.parse_args()

    with open("working.json", encoding="utf-8") as f:
        w = json.load(f)
    by_ticker, alls = build_index(w.get("signals", []))

    stats = {"keep_head": 0, "keep_auto": 0, "del": 0, "protect": 0, "restore": 0}
    report, new_content = [], {}
    files = [f for f in sorted(os.listdir("TARGETS")) if f.endswith(".lua")]
    if args.ticker:
        files = [f for f in files if f == f"TARGET_{args.ticker}.lua"]

    for fn in files:
        ticker = fn[len("TARGET_"):-len(".lua")]
        fp = os.path.join("TARGETS", fn)
        with open(fp, encoding="utf-8") as f:
            lines = f.read().splitlines()
        head = head_lines(ticker)
        head_entries = parse(head) if head is not None else []
        head_levels = [e["p"]["level"] for e in head_entries]
        head_inner = split_levels(head)[1] if head is not None else []
        cur = parse(lines)
        before, inner, after = split_levels(lines)
        if before is None:
            print(f"  ⚠ {fn}: не найден блок Levels — пропущен без изменений")
            continue
        # всё, что внутри Levels, но не распознано как уровень (закомментированные
        # запасные уровни вида `-- { level = 300 ... }`, строки с нестандартными полями)
        # — сохраняем как есть, иначе починка молча их сотрёт
        other = [l for l in inner if targets._parse_line(l) is None and l.strip()]
        cls = classify(ticker, cur, by_ticker, alls, head_levels)
        for st, _, _ in cls:
            stats[st] += 1

        keep_idx = [i for i, (st, _, _) in enumerate(cls) if st != "del"]
        sid_of_idx = {i: sid for i, (_, _, sid) in enumerate(cls)}
        keep = [cur[i] for i in keep_idx]
        keep_levels = {e["p"]["level"] for e in keep}
        cur_levels = [e["p"]["level"] for e in cur]
        raw_of_level = {e["p"]["level"]: e["raw"] for e in cur}
        # HEAD-уровни: какие пайплайн удалил (берём текст из HEAD, другого источника нет)
        restore = [e for e in head_entries if not has(keep_levels, e["p"]["level"])]
        stats["restore"] += len(restore)
        removed = [(e, why) for e, (st, why, _) in zip(cur, cls) if st == "del"]
        if not (restore or removed or any(st == "keep_auto" for st, _, _ in cls)):
            continue

        # «ручной» блок = расположение строк из HEAD один-в-один (включая закомментированные
        # запасные уровни): живые уровни берём текущим текстом (вдруг правили после
        # коммита), удалённые пайплайном — дословно из HEAD, другого источника нет
        manual, n_back = [], 0
        for l in head_inner:
            e = targets._parse_line(l)
            if e is None:
                manual.append(l)
            elif has(cur_levels, e["level"]):
                manual.append(raw_of_level[e["level"]])
            else:
                manual.append(l)
                n_back += 1
        extra_other = [l for l in other if l not in set(head_inner)]
        auto = []
        for i in keep_idx:
            e = cur[i]
            if has(head_levels, e["p"]["level"]):
                continue                      # этот уровень уже идёт в manual-блоке
            sid = sid_of_idx.get(i)
            auto.append(retag(e["raw"], sid) if sid else e["raw"])
        final = manual + extra_other + auto
        if n_back != len(restore):
            print(f"  ⚠ {fn}: нестыковка подсчёта возвращённых ({n_back} != {len(restore)})")

        report.append((ticker, restore, removed, cls, cur))
        n_levels = sum(1 for l in final if targets._parse_line(l))
        if n_levels > targets.MAX_LINES:
            print(f"  ⚠ {fn}: уровней {n_levels} > лимита {targets.MAX_LINES}: "
                  f"QUIK покажет только первые {targets.MAX_LINES}")
        new_content[fp] = "\r\n".join(before + final + after) + "\r\n"

    if not args.quiet:
        print("\n" + "=" * 78)
        for ticker, restore, removed, cls, cur in report:
            print(f"TARGET_{ticker}.lua")
            for e in restore:
                print(f"  + ВЕРНУТЬ  {e['raw'].strip()}")
            for e, why in removed:
                print(f"  − УДАЛИТЬ  {e['raw'].strip()}")
                print(f"      ← {why}")
            for e, (st, why, sid) in zip(cur, cls):
                if st == "keep_auto":
                    print(f"  ~ МЕТКА    {e['raw'].strip()} → auto sid={sid}")
                elif st == "protect":
                    print(f"  ? РУЧНАЯ   {e['raw'].strip()}")
                    print(f"      ← {why}")
        print("=" * 78)
    print(f"план: вернуть {stats['restore']}, удалить {stats['del']}, "
          f"пометить {stats['keep_auto']}, без изменений {stats['keep_head']} ручных из HEAD "
          f"+ {stats['protect']} неатрибутированных")
    if not args.write:
        print("\nничего не записано (dry-run). Применение: --write")
        return
    bak = "temp/targets_backup"
    os.makedirs(bak, exist_ok=True)
    for fp in new_content:
        dst = os.path.join(bak, os.path.basename(fp))
        if not os.path.exists(dst):
            shutil.copy2(fp, dst)
    for fp, content in new_content.items():
        with open(fp, "w", encoding="utf-8", newline="") as f:
            f.write(content)
    print(f"\nзаписано {len(new_content)} файлов, оригиналы в {bak}/")


if __name__ == "__main__":
    main()
