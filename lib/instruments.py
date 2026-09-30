import os
import difflib


def load_broker_tickers(path="broker.txt"):
    r"""Имена бумаг из портфеля (нижним регистром) по tab-файлу брокера.

    Первая колонка — порядковый номер, поэтому «строка портфеля» = первый столбец состоит
    из цифр. Раньше заголовок отсекался проверкой `line.startswith("\tИнструмент")`, но выше
    по коду стоит line.strip(), который этот таб и съедает: проверка мёртвая, и из строки
    «\tИнструмент\tВид\t% активов» в множество попадало имя «вид». Счёт покрытия портфеля
    завышался на единицу, а in_portfolio(«ВИД») вернул бы True.
    """
    if not os.path.exists(path):
        return set()
    names = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split("\t")
            if len(parts) < 2 or not parts[0].strip().isdigit():
                continue
            names.add(parts[1].strip().lower())
    return names


def find_ticker(name):
    name_clean = name.strip().lower().replace(" ", "").replace("-", "").replace("_", "").replace(".", "")
    for ticker, iname in INSTRUMENT_MAP.items():
        iname_clean = iname.lower().replace(" ", "").replace("-", "").replace("_", "").replace(".", "")
        if iname_clean == name_clean:
            return ticker
    upper = name.strip().upper()
    if upper in INSTRUMENT_MAP:
        return upper
    best_ticker, best_ratio = None, 0.0
    for ticker, iname in INSTRUMENT_MAP.items():
        iname_clean = iname.lower().replace(" ", "").replace("-", "").replace("_", "")
        ratio = max(
            difflib.SequenceMatcher(None, name_clean, iname_clean).ratio(),
            difflib.SequenceMatcher(None, name_clean, iname_clean[:5]).ratio() if len(iname_clean) > 5 else 0
        )
        if ratio > best_ratio:
            best_ratio = ratio
            best_ticker = ticker
    if best_ratio >= 0.5:
        return best_ticker
    return None

INSTRUMENT_MAP = {
    "TATN":   "Татнфт 3ао",
    "TATNP":  "Татнфт 3ап",
    "SBER":   "Сбербанк",
    "SBERP":  "Сбербанк-п",
    "PHOR":   "ФосАгро ао",
    "ROSN":   "Роснефть",
    "T":      "Т-Техно ао",
    "MRKU":   "Россети Ур",
    "ARTG":   "iАРТГЕН ао",
    "MOEX":   "МосБиржа",
    "GMKN":   "ГМКНорНик",
    "PLZL":   "Полюс",
    "AKRN":   "Акрон",
    "IRAO":   "ИнтерРАОао",
    "YDEX":   "ЯНДЕКС",
    "CIAN":   "iЦиан",
    "CNRU":   "iЦиан",
    "SNGSP":  "Сургнфгз-п",
    "RUAL":   "РУСАЛ ао",
    "ELFV":   "ЭЛ5Энер ао",
    "LSNG":   "РСетиЛЭ",
    "LSNGP":  "РСетиЛЭ",
    "AGRO":   "Русагро",
    "MRKP":   "РСетиМР ао",
    "MSNG":   "+МосЭнерго",
    "HEAD":   "Хэдхантер",
    "TGKA":   "ТГК-1",
    "RTKM":   "Ростелеком",
    "RTKMP":  "Ростел -ап",
    "OZON":   "Озон",
    "RENI":   "Ренессанс",
    "ASTR":   "Группа Астра",
    "GEMC":   "Юнайтед Медикал Груп",
    "X5":     "ИКС 5",
    "MDMG":   "МД Медикал",
    "TRNFP":  "Транснефть-п",
    "BELU":   "НоваБев Групп",
    "ENPG":   "Эн+ Груп",
    "GAZP":   "Газпром",
    "AFKS":   "АФК Система",
    "HYDR":   "РусГидро",
    "LEAS":   "Европлан",
    "DELI":   "Делимобиль",
    "DATA":   "Аренадата",
    "ALRS":   "АЛРОСА",
    "AQUA":   "Инарктика",
    "POSI":   "Positive Technologies",
    "NVTK":   "НОВАТЭК",
    "CBOM":   "МКБ",
    "VTBR":   "Банк ВТБ",
    "VKCO":   "ВК",
    "MGNT":   "Магнит",
    "MTSS":   "МТС",
    "FIXR":   "Фикс Прайс",
    "MBNK":   "МТС Банк",
    "DOMRF":  "ДОМ.РФ",
    "SIBN":   "Газпром нефть",
    "SVCB":   "Совкомбанк",
    "BSPB":   "БСП ао",
    "VSEH":   "ВсеИнструменты.ру",
    "AFLT":   "Аэрофлот",
    "FLOT":   "Совкомфлот",
    "CHMF":   "Северсталь",
    "NLMK":   "НЛМК ао",
    "MAGN":   "ММК",
    "MTLR":   "Мечел ао",
    "MTLRP":  "Мечел-п",
    "RASP":   "Распадская",
    "FEES":   "Россети ФСК ЕЭС",
    "NMTP":   "НМТП ао",
    "GLRX":   "Глоракс ао",
    "LENT":   "Лента",
    "LSRG":   "Группа ЛСР",
    "WUSH":   "ВУШ Холднг",
    "PRMD":   "Промомед",
    "LKOH":   "Лукойл",
    "OZPH":   "Озон Фармацевтика",
    "PIKK":   "ПИК ао",
    "APRI":   "АПРИ",
    "SMLT":   "ГК Самолёт",
    "UGLD":   "Южуралзолото ГК",
}

def in_portfolio(ticker, broker_names=None):
    if broker_names is None:
        broker_names = load_broker_tickers()
    name = INSTRUMENT_MAP.get(ticker.upper())
    if not name:
        return False
    return name.lower() in broker_names
