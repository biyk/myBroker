"""Проверка, что PDF-текст (без зрения) проходит через агента и судью нормально.

Берёт реальные сообщения из export/, у которых вложение — PDF с текстовым слоем,
и прогоняет их через agent.extract_signals + agent.judge_extraction БЕЗ коммита в
working.json. Ничего не трогает на LM Studio: только OmniRouter.

Запуск: python temp/test_pdf_agent.py [число_сообщений]
"""
import io
import json
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, attachments, config, sources, tickers, working  # noqa: E402

limit = int(sys.argv[1]) if len(sys.argv) > 1 else 3

msgs = sources.load_export_messages()
cands = []
for m in msgs:
    for att in m["attachments"]:
        cp = os.path.join(config.ATTACHMENTS_DIR, os.path.basename(att) + ".json")
        if att.lower().endswith(".pdf") and os.path.exists(cp):
            kind = json.load(open(cp, encoding="utf-8")).get("kind")
            if kind == "text-layer":
                cands.append((m, att))
            break

print(f"сообщений с PDF-текстом (kind=text-layer): {len(cands)}, беру {min(limit, len(cands))}\n")

for m, att in cands[:limit]:
    att_text = attachments.parse_attachment(att, m["text"][:500])   # из кэша, без LM
    t0 = time.perf_counter()
    try:
        ext = agent.extract_signals(m["id"], m["text"], att_text)
        ver, final, problems = agent.judge_extraction(m["text"], att_text, ext)
    except Exception as e:
        print(f"msg_id={m['id']} ✗ {type(e).__name__}: {e}\n")
        continue
    dt = time.perf_counter() - t0
    print("=" * 66)
    print(f"msg_id={m['id']} ({m['date']})  вложение={os.path.basename(att)} "
          f"({len(att_text)} зн.)  времени {dt:.0f}с  verified={ver}")
    print(f"  текст сообщения целиком:\n{m['text']}")
    for s in final.get("signals", []):
        t = tickers.resolve(s.get("name") or "", s.get("ticker") or "")
        print(f"    сигнал: {s.get('name')!r} ticker={s.get('ticker')!r} -> {t or 'НЕ РЕЗОЛВИТСЯ'}  "
              f"target={s.get('target')} pct={s.get('target_pct')} stop={s.get('stop')} "
              f"{s.get('direction')}/{s.get('horizon')}")
        print(f"      цитата: {s.get('quote')}")
    for b in final.get("bonds", []):
        print(f"    облигация: {b.get('name')!r} ISIN={b.get('isin')!r} {b.get('coupon_note')}")
    for p in problems:
        print(f"  [судья] {p}")
    print()

print(f"итого в working.json: сигналов={len(working.load()['signals'])} (мы ничего не коммитили)")
