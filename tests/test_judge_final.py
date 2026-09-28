"""Проверка «судья быстрый, и его ответ финальный».

Две части:
  A (офлайн, детерминированно): перехватываем payload'ы lib/llm — и у агента, и у судьи
     должен стоять thinking=disabled (дефолт судьи: auto/tools, базовые настройки),
     и запрос судьи должен идти с его бюджетом токенов/моделью. Плюс: судья, который
     вернул corrected при verified=true, обязан перетереть ответ агента.
  B (живая сеть): гоняем судью по REAL сообщению с PDF и смотрим вердикт и задержку.
     Thinking выключен, поэтому задержка должна быть единицы секунд. Если вердикты
     начнут плыть — возвращаем OMNI_JUDGE_MODEL=auto/best-reasoning и
     JUDGE_DISABLE_THINKING=0 (это две env-переменные, код править не нужно).

Запуск: python temp/test_judge_final.py [A|B]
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

from lib import agent, config, llm, sources  # noqa: E402

which = (sys.argv[1] if len(sys.argv) > 1 else "A").upper()
config.AGENT_RAW_DIR = os.path.join(config.TEMP_DIR, "agent_raw_test_judge")
os.makedirs(config.AGENT_RAW_DIR, exist_ok=True)

AGENT_OUT = {"signals": [{"name": "Интер РАО", "ticker": "IRAO", "target": 2.86,
                          "target_pct": 23.2, "direction": "long", "stop": None,
                          "horizon": "12 месяцев", "dividend": None, "quote": "2,86 руб."}],
             "bonds": []}

if which == "A":
    # свой кэш чистим на старте: иначе повторный запуск получает hit из прошлого раза,
    # запрос к серверу не уходит, и перехваченных payload'ов нет (IndexError)
    for stale in os.listdir(config.AGENT_RAW_DIR):
        if stale.endswith(".json"):
            os.remove(os.path.join(config.AGENT_RAW_DIR, stale))
    seen = []

    class Resp:
        status_code = 200

        def __init__(self, text):
            self._t = text
            self.text = text

        def json(self):
            return {"choices": [{"message": {"content": self._t}}], "usage": {}}

    def make_post(answer):
        """Заглушка requests.post: помнит отправленный payload, отдаёт заготовленный ответ."""
        def post(url, **kw):
            seen.append(kw.get("json"))
            return Resp(answer)
        return post

    # 1) агент: thinking должен быть отключён
    llm.requests.post = make_post(json.dumps(AGENT_OUT))
    agent.extract_signals(999999, "Интер РАО, таргет 2,86 руб., потенциал 23,2%")
    a_payload = seen[-1]
    print("A1 агент thinking в payload:", a_payload.get("thinking"), "(ожидаем {'type': 'disabled'})")

    # 2) судья принимает без правок: thinking тоже отключён (быстрый дефолт), бюджет — JUDGE_MAX_TOKENS
    llm.requests.post = make_post('{"verified": true, "problems": [], "corrected": {}}')
    t0 = time.perf_counter()
    verified, final, problems = agent.judge_extraction(
        "Интер РАО, таргет 2,86 руб. [тест2]", "", AGENT_OUT)
    j_payload = seen[-1]
    print(f"A2 судья: verified={verified} final==агент? {final == AGENT_OUT} problems={problems}")
    print("   thinking в payload судьи:", j_payload.get("thinking"),
          "(ожидаем {'type': 'disabled'} при JUDGE_DISABLE_THINKING=1)",
          "| max_tokens=", j_payload.get("max_tokens"), "| model=", j_payload.get("model"))

    # 3) судья молча правит (verified=true + непустой corrected) — итог за судьёй
    fixed = {"verified": True, "problems": [],
             "corrected": {"signals": [dict(AGENT_OUT["signals"][0], target=2.9)], "bonds": []}}
    llm.requests.post = make_post(json.dumps(fixed, ensure_ascii=False))
    verified, final, problems = agent.judge_extraction(
        "Интер РАО, таргет 2,86 руб. [тест3]", "", AGENT_OUT)
    print("A3 verified=true с правкой -> target =", final["signals"][0]["target"],
          "(ожидаем 2.9: ответ судьи важнее ответа агента)")

    # 4) судья не согласен и даёт свой полный список — его списки и идут в working.json
    disagree = {"verified": False, "problems": ["пропущена облигация"],
                "corrected": {"signals": [], "bonds": [{"name": "ОФЗ 26230", "isin": "RU000A100EF5",
                                                       "coupon_note": "купон 5 182,65"}]}}
    llm.requests.post = make_post(json.dumps(disagree, ensure_ascii=False))
    verified, final, problems = agent.judge_extraction(
        "текст [тест4]", "", AGENT_OUT)
    print("A4 возврат судьи: verified(флаг коммита) =", verified, "проблемы =", problems,
          "final =", json.dumps(final, ensure_ascii=False))
    sys.exit(0)

# --- B: живой OmniRouter на реальном сообщении ---
msgs = {m["id"]: m for m in sources.load_export_messages()}
msg = msgs[1091309]                      # IRAO: PDF теперь читается текстовым слоем
from lib import attachments  # noqa: E402

att = attachments.parse_attachment(msg["attachments"][0], msg["text"][:500])
extraction = agent.extract_signals(msg["id"], msg["text"], att)
print("агент:", json.dumps(extraction, ensure_ascii=False)[:400])
t0 = time.perf_counter()
verified, final, problems = agent.judge_extraction(msg["text"], att, extraction)
dt = time.perf_counter() - t0
print(f"\nсудья за {dt:.1f}с: verified={verified}")
print("  problems:", problems)
print("  финал:", json.dumps(final, ensure_ascii=False)[:600])
print("  сигналов у агента:", len(extraction.get("signals") or []),
      "у судьи:", len(final.get("signals") or []))
print("метрик judge_corrections_applied =",
      json.load(open(config.METRICS_FILE, encoding="utf-8")).get("last", {})
      .get("counters", {}).get("judge_corrections_applied"))
