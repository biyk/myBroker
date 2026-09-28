import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import tickers

CASES = [
    ("ЮГК (БТС-Золото)", "", "UGLD"),      # ложного SMLT больше нет; добавлен в справочник
    ("HeadHunter", "", "HEAD"),
    ("НоваБев Групп", "", "BELU"),
    ("ГК Самолёт", "", "SMLT"),
    ("Интер РАО", "", "IRAO"),
    ("Сбербанк", "", "SBER"),
    ("Т-Технологии", "", "T"),
    ("Яндекс", "", "YDEX"),
    ("Gazprom", "", "GAZP"),
    ("ВУШ Холднг", "", "WUSH"),
    ("Нечто Совершенно Незнакомое", "", ""),
    ("", "IRAO", "IRAO"),
    ("", "HHRU", ""),                       # галлюцинация-тикер без подтверждения картой
    ("Хэдхантер", "", "HEAD"),
    # то, что реально выдала модель 2026-09-28 (выдуманные коды не должны сбивать резолв)
    ("X5 Group", "XR5G", "X5"),
    ("X5 Group", "", "X5"),
    ("ВИ.ру", "", "VSEH"),
    ("НоваБев Групп", "NOVB", "BELU"),
    ("ДОМ.РФ", "DOMR.MF", "DOMRF"),
    ("Черкизово", "GCHE", ""),                 # в справочнике нет Черкизово — пусть висит в unresolved
    ("iЦиан", "CIAN", "CNRU"),                 # старый код GDR → redirect на живой тикер MOEX
    ("", "CIAN", "CNRU"),
    ("iЦиан", "", "CNRU"),                      # в справочнике два кода с одним именем
    ("Банк Санкт-Петербург", "BSPB", "BSPB"),
    ("Банк Санкт-Петербург", "", "BSPB"),        # в карте имён только «БСП ао»
    ("БСП", "", "BSPB"),
    ("Brent", "Brent", ""),                     # не акция MOEX — пусть висит в unresolved
    ("Доллар", "", ""),
    # сырьё/валюта из выпуска теханализа: раньше «Золото» ($4650/унция) матчилось
    # подстрокой в «Южуралзолото» и уезжало в TARGET_UGLD.lua
    ("Золото", "GOLD", ""),
    ("Золото", "", ""),
    ("Серебро", "", ""),
    ("Brent", "", ""),
    ("Южуралзолото", "", "UGLD"),               # настоящая бумага обязана резолвиться
]

bad = 0
for name, ticker, expect in CASES:
    got, reason = tickers.resolve_verbose(name, ticker)
    ok = "✓" if got == expect else "✗"
    if got != expect:
        bad += 1
    print(f"  {ok} name={name!r:38} ticker={ticker!r:8} -> {got!r:8} "
          f"({reason:12}) ожидалось {expect!r}")
print("ОШИБОК:", bad)
