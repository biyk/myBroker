"""Регресс на текстовый слой PDF: решение «читать знаками или рендерить в зрение».

Проверяет и эвристику (_pdf_text_layer), и сам parse_attachment: PDF со слоем НЕ
должен ни разу дёрнуть LM Studio, PDF без слоя — обязан уйти в зрение.
llm.llm_chat подменён, поэтому тест ничего не шлёт на серверы и работает быстро.

Запуск: python tests/test_pdf_text_layer.py
"""
import io
import json
import os
import shutil
import sys
import tempfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import fitz  # noqa: E402

from lib import attachments, config, llm  # noqa: E402

TMP = tempfile.mkdtemp(prefix="pdflayer_")
config.ATTACHMENTS_DIR = os.path.join(TMP, "attachments")
os.makedirs(config.ATTACHMENTS_DIR, exist_ok=True)

calls = []
llm.llm_chat = lambda *a, **k: (calls.append(1), "[vision-разбор]" or "")[1]

fails = []


def check(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + (f"  -> {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def make_pdf(name, text=None, pages=1, encrypt=False):
    """PDF со слоем текста (text=str) или без него (text=None — пустые страницы).
    Шрифт по умолчанию (helv) не умеет кириллицу, поэтому синтетические тексты латиницей."""
    path = os.path.join(TMP, name)
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page()
        if text is not None:
            # textbox, а не textline: одна строка упирается в край страницы и PyMuPDF
            # её обрезает, из-за чего тест ругался бы на «нет слоя» вместо проверки порога
            page.insert_textbox(fitz.Rect(30, 40, page.rect.width - 30, page.rect.height - 40),
                                text.replace("{page}", str(i + 1)), fontsize=8)
    if encrypt:
        doc.save(path, encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    else:
        doc.save(path)
    doc.close()
    return path


# 1. Настоящий PDF из export/ — обязан читаться знаками
real = os.path.join(ROOT, "export", "X5_260923.pdf")
if not os.path.exists(real):
    real = next((os.path.join(dp, f) for dp, dn, fn in os.walk(os.path.join(ROOT, "export"))
                 for f in fn if f == "X5_260923.pdf"), None)
if not real:
    # 🔴 FIXTURE-ЗАВИСИМОСТЬ: экспорт живёт в `export/` и периодически чистится, поэтому
    # конкретного PDF там может не быть вовсе. Это НЕ поломка парсера: проверять на
    # синтетике «умеет ли PyMuPDF читать реальный слой» нельзя (он сам её и рисует),
    # поэтому отчёт — ЯВНЫЙ SKIP, а не FAIL и не молчание. Но если в export/ лежит ЛЮБОЙ
    # другой настоящий PDF, проверка слоя работает на нём (утверждения про содержимое X5 —
    # только на X5).
    any_pdf = next((os.path.join(dp, f) for dp, dn, fn in os.walk(os.path.join(ROOT, "export"))
                    for f in fn if f.lower().endswith(".pdf")), None)
    if any_pdf:
        print(f"  NOTE X5_260923.pdf нет, настоящий слой проверяется на {os.path.basename(any_pdf)}")
        real = any_pdf
if real:
    is_x5 = os.path.basename(real) == "X5_260923.pdf"
    text, why = attachments._pdf_text_layer(real)
    check("настоящий PDF из export/ читается текстовым слоем", bool(text), why)
    if is_x5:
        check("в слое есть целевая цена 2 510", "2 510" in text)
        check("в слое есть ISIN", "ISIN" in text)
    n_before = len(calls)
    desc = attachments.parse_attachment(real, "подпись")
    check("parse_attachment не тронул LM Studio", len(calls) == n_before)
    cache = os.path.join(config.ATTACHMENTS_DIR, os.path.basename(real) + ".json")
    kind = json.load(open(cache, encoding="utf-8")).get("kind") if os.path.exists(cache) else None
    check("в кэше kind=text-layer", kind == "text-layer", str(kind))
    check("в кэш лёг полный текст, без обрезки", len(desc) > 20000, f"{len(desc)} зн.")
else:
    print("  SKIP настоящий PDF из export/ (в export/ нет ни одного .pdf — положить туда "
          "любой брокерский PDF, чтобы проверка заговорила)")

# 2. PDF без текста (пустые страницы) -> только зрение
scan = make_pdf("scan.pdf", text=None, pages=3)
text, why = attachments._pdf_text_layer(scan)
check("пустой PDF отклонён как «слоя нет»", not text and "слоя нет" in why, why)
n_before = len(calls)
attachments.parse_attachment(scan, "")
check("пустой PDF ушёл в зрение", len(calls) > n_before, f"{len(calls) - n_before} вызовов LM")
kind = json.load(open(os.path.join(config.ATTACHMENTS_DIR, "scan.pdf.json"),
                      encoding="utf-8")).get("kind")
check("в кэше пустого PDF kind=vision", kind == "vision", str(kind))

# 3. Мусорный слой (много знаков, но ни одного буквенно-цифрового) -> тоже зрение
junk = make_pdf("junk.pdf", text=".,-:;?!()[]{}#*+=%$&_/\\<>|~^" * 12)
text, why = attachments._pdf_text_layer(junk)
check("кракозябры отсеяны как мусорный слой", not text and "мусорный" in why, why)

# 4. Тонкий слой: мало знаков на страницу -> зрение
thin = make_pdf("thin.pdf", text="few", pages=4)
text, why = attachments._pdf_text_layer(thin)
check("несколько знаков на 4 страницы — слой не принят", not text, why)

# 5. Нормальный короткий текст (1 страница, >200 знаков) -> принят
ok = make_pdf("ok.pdf", text=(
    "Sberbank raises the target price to 310 rubles for MOEX ticker SBER, stop 268, "
    "horizon 3 months. Rating BUY, dividend 36 rubles, upside 12 percent. Analyst note "
    "with ISIN RU000A0JP651 and free float 47 percent data included for the quarterly "
    "review published by the investment department."))
text, why = attachments._pdf_text_layer(ok)
check("короткий осмысленный слой принят", bool(text), why)

# 6. Шифрованный PDF -> причина «зашифрован», не падение
try:
    enc = make_pdf("enc.pdf", text=(
        "Secret report on GAZP with target 120 rubles and stop 98 for MOEX ticker GAZP, "
        "rating BUY, horizon 12 months, upside 25 percent, dividend 55 rubles per share."),
        encrypt=True)
    text, why = attachments._pdf_text_layer(enc)
    check("шифрованный PDF опознан и отклонён", not text and "зашифрован" in why, why)
except Exception as e:
    print(f"  SKIP шифрованный PDF (PyMuPDF не дал собрать): {type(e).__name__}: {e}")

shutil.rmtree(TMP, ignore_errors=True)
print("\n" + ("ВСЁ ЗЕЛЁНОЕ" if not fails else f"ПРОВАЛЕНО: {fails}"))
sys.exit(1 if fails else 0)
