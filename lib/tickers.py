"""Резолв названия/тикера из ответа LLM в реальный тикер MOEX.

find_ticker() из instruments.py слишком мягок (порог 0.5): «ЮГК (БТС-Золото)»
он превращал в SMLT, и пайплайн писал уровни в чужой файл. Здесь строгая цепочка:
явный тикер из карты → алиасы → точное совпадение имени → вхождение токенов →
difflib с высоким порогом. Ничего не подошло — пустая строка (сигнал в unresolved).
"""
import difflib
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .instruments import INSTRUMENT_MAP

# разговорные/латинские названия → тикер MOEX (ключи — в нижнем регистре)
ALIASES = {
    "headhunter": "HEAD", "хэдхантер": "HEAD", "headhunter group": "HEAD",
    "yandex": "YDEX", "yandex n.v.": "YDEX", "яндекс": "YDEX",
    "cian": "CNRU", "циан": "CNRU",
    "positive technologies": "POSI", "позитив технологии": "POSI",
    "inarktika": "AQUA", "нарвья флот": "AQUA", "нарвья": "AQUA",
    "t-technologies": "T", "t technologies": "T", "т-технологии": "T", "т-техно": "T",
    "group astr": "ASTR", "astr group": "ASTR", "астра": "ASTR",
    "lenta": "LENT", "лента": "LENT",
    "sberbank": "SBER", "сбер": "SBER", "сбербанк": "SBER",
    "gazprom": "GAZP", "газпром": "GAZP",
    "gazprom nefr": "SIBN", "газпром нефть": "SIBN",
    "rosneft": "ROSN", "роснефть": "ROSN",
    "tatneft": "TATN", "татнефть": "TATN",
    "novatek": "NVTK", "новатэк": "NVTK",
    "norilsk nickel": "GMKN", "горник": "GMKN", "гмк норникель": "GMKN",
    "severstal": "CHMF", "северсталь": "CHMF",
    "nlmk": "NLMK", "ммк": "MAGN",
    "mts": "MTSS", "мтс": "MTSS", "ozon": "OZON", "озон": "OZON",
    "rusal": "RUAL", "русал": "RUAL",
    "polyus": "PLZL", "полюс": "PLZL",
    "mosbirzha": "MOEX", "мосбиржа": "MOEX", "московская биржа": "MOEX",
    "vtb": "VTBR", "втб": "VTBR", "mkb": "CBOM", "мкб": "CBOM",
    "magnet": "MGNT", "магнит": "MGNT", "vesh": "WUSH", "вуш": "WUSH",
    "beluga": "BELU", "новобев": "BELU",
    "русгидро": "HYDR", "алроса": "ALRS",
    "pic": "PIKK", "пик": "PIKK", "apri": "APRI", "апри": "APRI",
    "samolyot": "SMLT", "самолёт": "SMLT", "самолет": "SMLT",
    "югк": "UGLD", "бтс-золото": "UGLD", "бтс золото": "UGLD",
    "южуралзолото": "UGLD", "yuzhuralzoloto": "UGLD",
    # names из прогона 2026-09-28: LLM выдаёт «X5 Group» и «ВИ.ру», в справочнике — «ИКС 5» и «ВсеИнструменты.ру»
    "x5": "X5", "х5": "X5", "икс 5": "X5", "икс5": "X5", "x5 group": "X5", "огк x5": "X5",
    "ви.ру": "VSEH", "виру": "VSEH", "всеинструменты": "VSEH", "все инструменты": "VSEH",
    # Банк «Санкт-Петербург» в справочнике был только «БСП», модель пишет полное название
    "бсп": "BSPB", "санкт-петербург": "BSPB", "банк санкт-петербург": "BSPB", "bspb": "BSPB",
}

# служебные слова, которые не должны влиять на сравнение
_NOISE = {"ао", "пао", "мкп", "ооо", "зао", "аоэ", "гк", "группа", "холдинг",
          "холднг", "акции", "акци", "обыкн", "преф", "ап", "апп", "рф", "тикер"}

# А «ао/ап/преф/обыкн/п» из этого списка — НЕ просто мусор: это ПРИЗНАК ТИПА АКЦИИ.
# «Сбербанк» и «Сбербанк-п» — два разных инструмента с двумя разными файлами
# индикатора, но `_NOISE` вырезает «п»/«преф»/«ап» из обоих, и после этого они
# становятся одним и тем же ключом «сбербанк» (а «Сбербанк» ещё и в ALIASES
# жёстко записан как SBER) — преф молча резолвился в обычную акцию и уровни
# писались не в тот TARGET_<T>.lua. Здесь эти слова собираются обратно в
# отдельный признак, который перекрывает выбор тикера, где бы он ни был найден
# (алиас, точное совпадение, токен, нечёткое сравнение — все выходят через `_ok`).
_PREF_WORDS = {"п", "преф", "ап", "апп", "pref", "preferred"}
_COMMON_WORDS = {"ао", "обыкн", "обыкновенная", "обыкновенные", "обыч", "common"}

_MIN_RATIO = 0.75      # порог нечёткого совпадения (в instruments.py 0.5 — мало)
_MIN_TOKEN = 4         # минимальная длина токена для «вхождения»

# устаревшие/дублирующиеся коды → живой тикер MOEX. Применяются и ДО проверки
# «тикер есть в справочнике» (на входе), и на ЛЮБОМ найденном коде (на выходе):
# модель часто выдаёт старый код, он встречается в INSTRUMENT_MAP (историческая
# строка) и резолвер доверяет ему; то же имя матчится в эту же мёртвую строку
# («iЦиан» → CIAN), из-за чего уровни уезжают в отдельный TARGET_<СТАРЫЙ_КОД>.lua
# на несуществующий инструмент.
REDIRECTS = {
    "CIAN": "CNRU",   # CIAN — старый код GDR «Циана», с 2024 на MOEX торгуется как CNRU
}

# Сырьё, валюта и индексы — НЕ акции из справочника. Их «таргеты» из выпусков
# теханализа ($4650/унция, $100 за баррель) иначе уезжают в чужие файлы индикаторов:
# «Золото» матчится подстрокой в «Южуралзолото» и давал TARGET_UGLD.lua с уровнями
# 4650/4680 рядом с ценой акции ~0,9₽.
NON_EQUITY = {
    "золото", "серебро", "платина", "палладий", "нефть", "газ", "уголь",
    "брент", "югалс", "доллар", "евро", "юань", "рубль", "металл",
    "gold", "silver", "xau", "xag", "brent", "urals", "wti", "usd", "eur", "cny",
    "rnfd", "imoex", "mcftr", "rtsi", "индекс",
}

# Коды инструментов, которых нет в нашем справочнике, но которые модель пишет как
# тикер. Это не российская акция: доверять такому коду нельзя.
NON_EQUITY_TICKERS = {"GOLD", "SILVER", "BRENT", "WTI", "URALS", "XAU", "XAG",
                     "USD", "EUR", "CNY", "RUB", "IMOX", "IMOEX", "RTSI"}

# ETF-коды из broker.txt (решение 2026-09-28: периметр — только сигналы).
# Это не акции из справочника; раньше резолвер возвращал 'unknown-code',
# и оператор думал, что надо добавить в INSTRUMENT_MAP — теперь 'non-equity',
# то есть «мы это сознательно не обрабатываем».
NON_EQUITY_TICKERS |= {
    "TBRU", "LQDT", "TPAY", "TLCB", "ESGR", "TUSD", "SBGD", "SBMX", "RSHU",
    "TMOS", "TITR", "TEUR", "TDIV", "TBEU", "SIPO", "SCLI", "SCFT", "SBSC",
    "SBRS", "SBRI", "SBPS", "SBMM", "SBHI", "SBGB", "SBFR", "SBDS", "SBCN",
    "SBBY", "SAFE", "PSMM", "FMMM", "BCSD", "BCSB", "AKUP",
}


def _norm_key(value):
    return re.sub(r"[^a-zа-я0-9]+", "", (value or "").lower())


def _share_class(value):
    """-> 'pref' | 'common' | None по отдельным словам исходного текста.
    Именно «п»/«преф»/«ап» различают обыкновенную и привилегированную акцию
    одного эмитента — терять их нельзя."""
    words = re.findall(r"[a-zа-я0-9]+", (value or "").lower())
    for w in words:
        if w in _PREF_WORDS:
            return "pref"
    for w in words:
        if w in _COMMON_WORDS:
            return "common"
    return None


def _ok(code, reason, cls=None):
    """Единственная точка выхода «найдено»: код прогоняется через REDIRECTS,
    иначе исторический код становится целевым файлом индикатора. Вторым шагом
    — через тип акции (обычка/преф), иначе «Сбербанк-п» молча остаётся SBER."""
    code = REDIRECTS.get(code, code)
    return _apply_share_class(code, cls), reason


def _norm(value):
    v = (value or "").lower()
    v = re.sub(r"[^a-zа-я0-9]+", " ", v)
    tokens = [t for t in v.split() if t not in _NOISE and len(t) >= 2]
    return tokens, " ".join(tokens)


def _compact(tokens):
    return "".join(tokens)


# base_joined (имя без мусора И без слова-типа акции) -> {cls: тикер}. Собирается
# один раз при импорте, ПОСЛЕ определения _norm (иначе NameError). Две строки
# INSTRUMENT_MAP считаются «парой» только если их нормализованные имена совпали,
# а тип акции различается (или один из них None — «обычная» без явной метки).
_SHARE_GROUPS = {}
for _t, _iname in INSTRUMENT_MAP.items():
    _cls = _share_class(_iname)
    _base = _norm(_iname)[1]
    # из base вырезается само слово-признак, иначе «сбербанк п» и «сбербанк» —
    # разные строки и никогда не встретятся как кандидаты на пару
    if _cls:
        _w = _PREF_WORDS if _cls == "pref" else _COMMON_WORDS
        _base = " ".join(t for t in _base.split() if t not in _w)
    if _base:
        _SHARE_GROUPS.setdefault(_base, {})[_cls] = _t
# группы из одного и того же инструмента бесполезны — это не пара «обычка/преф»,
# а просто дубль имени в справочнике (например «РСетиЛЭ» у LSNG и LSNGP)
_SHARE_GROUPS = {b: g for b, g in _SHARE_GROUPS.items() if len(set(g.values())) >= 2}


def _apply_share_class(code, cls):
    """Если тип акции известен из запроса и у найденного тикера есть брат с тем
    же base-именем и этим типом — вернуться к нему, а не к выбранному (обычно
    выбранному только потому, что тот раньше стоит в словаре)."""
    if not cls:
        return code
    group = _SHARE_GROUPS.get(_norm(INSTRUMENT_MAP.get(code, ""))[1])
    if not group:
        return code
    return group.get(cls, code)


def resolve(name, ticker=""):
    """-> тикер из INSTRUMENT_MAP или '' (не определён)."""
    return resolve_verbose(name, ticker)[0]


def resolve_verbose(name, ticker=""):
    """-> (тикер, причина). Причина нужна, чтобы unresolved был починяемым:
    'non-equity' правится чёрным списком, 'unknown-code' — справочником, а
    'no-match' — алиасом в ALIASES."""
    # Defensive: legacy working.json (old JSON-agent) sometimes stored a numeric
    # price in the `ticker` field (e.g. {"name":"\u0414\u0438\u0430\u0441\u043e\u0444\u0442","ticker":1300}).
    # Coerce to str so a junk numeric code simply falls through to name-based
    # resolution instead of crashing `.upper()`; `name` gets the same guard.
    if not isinstance(ticker, str):
        ticker = "" if ticker is None else str(ticker)
    if not isinstance(name, str):
        name = "" if name is None else str(name)
    raw = (ticker or "").upper().strip()
    # тип акции из имени — сквозной признак, применяется к результату НА ЛЮБОМ
    # шаге ниже (алиас/точное/токен/нечёткое/явный тикер), а не только там, где
    # он случайно успел бы «дотянуться» до пары
    qcls = _share_class(name)
    if raw in REDIRECTS:
        raw = REDIRECTS[raw]
    if raw in NON_EQUITY_TICKERS:
        return "", "non-equity"
    if raw and raw in INSTRUMENT_MAP:
        # явный тикер из справочника — доверяем, НО тип акции из имени сильнее:
        # модель часто даёт обычный код (SBER), тогда как в тексте прямо «-п»
        return _ok(raw, "map", qcls)

    tokens, joined = _norm(name or "")
    if not joined:
        tokens, joined = _norm(raw)
    if not joined:
        return "", "empty"
    if joined in NON_EQUITY or _norm_key(name) in NON_EQUITY or _norm_key(raw) in NON_EQUITY:
        return "", "non-equity"
    # решение 2026-09-28: периметр — только сигналы из Telegram, ETF в TARGETS не
    # кладём никогда; 'non-equity' вместо 'unknown-code' tells оператору, что это
    # сознательный пропуск, а не пробел в справочнике
    if "etf" in tokens or "имущество" in tokens:
        return "", "non-equity"
    # имя может быть самим кодом — LLM иногда пишет "LQDT" в name без ticker-поля
    for tok in tokens:
        if tok.upper() in NON_EQUITY_TICKERS:
            return "", "non-equity"

    # 1) алиасы по исходному тексту (слова/фразы)
    low = (name or "").lower()
    for alias, t in ALIASES.items():
        if re.search(r"(?<![a-zа-я])" + re.escape(alias) + r"(?![a-zа-я])", low) and t in INSTRUMENT_MAP:
            return _ok(t, "alias", qcls)

    # 2) точное совпадение нормализованного имени
    for t, iname in INSTRUMENT_MAP.items():
        _, ic = _norm(iname)
        if ic and ic == joined:
            return _ok(t, "exact", qcls)

    # 3) вхождение токена — единственный кандидат. Пропускаем, если модель
    # прислала код, которого нет в справочнике: тогда имя обычно и есть сырьё/
    # валюта, и подстрока уводит в чужую бумагу («золото» ⊂ «Южуралзолото»).
    if not raw:
        cands = set()
        for t, iname in INSTRUMENT_MAP.items():
            itokens, ic = _norm(iname)
            if not ic:
                continue
            for a in itokens:
                if len(a) >= _MIN_TOKEN and a in joined:
                    cands.add(t)
            if len(_compact(itokens)) >= _MIN_TOKEN and _compact(itokens) in _compact(tokens):
                cands.add(t)
        if len(cands) == 1:
            return _ok(cands.pop(), "token", qcls)

    # 4) нечёткое совпадение, но только с высоким порогом
    best_t, best_ratio = "", 0.0
    for t, iname in INSTRUMENT_MAP.items():
        _, ic = _norm(iname)
        if not ic:
            continue
        ratio = difflib.SequenceMatcher(None, joined, ic).ratio()
        if ratio > best_ratio:
            best_t, best_ratio = t, ratio
    if best_ratio >= _MIN_RATIO:
        return _ok(best_t, "fuzzy", qcls)
    return ("", "unknown-code" if raw else "no-match")
