# -*- coding: utf-8 -*-
"""Регресс автомата OmniRouter: мёртвый роутер не имеет права жевать таймауты молча.

Зачем. Замер 09.10 (logs/run_20261009_161401.log): предпроверка сказала «OmniRouter
НЕДОСТУПЕН», а производство всё равно гоняло в него каждый текстовый запрос. Роутер
НЕ отказывает по connect — он принимает соединение и молчит, поэтому удар сидит в
`_read_status` все OMNI_READ_TIMEOUT=300с, нога гонки умножает это на комбинации
(RACE_OMNI_COMBOS × RACE_OMNI_ATTEMPTS), и сообщение висит 750с, а лок LM всё это
время СВОБОДЕН («лок LM: - держит 0.0с»). Узкое место — не зрение, а ожидание мертвеца.

Автомат (circuit breaker) после OMNI_BREAK_AFTER подряд отказов перестаёт отправлять
запросы на OMNI_BREAK_SEC: текст сразу идёт на LM Studio — тот же фолбэк, что был,
только без платы таймаутами.

🔴 ВТОРОЙ ЗАМЕР (13.10, logs/run_20261013_123750) показал дыру побольше: предпроверка
мерила GET /models, роутер на него отвечал, автомат НЕ открылся, а каждый POST
/chat/completions молчал все OMNI_READ_TIMEOUT — 28 минут прогона, 1 коммит из 10
сообщений, 8 подряд отказов. Отсюда дополнительные проверки: проба именно completion'а,
эскалация окна (фиксированные 300с короче цены обнаружения смерти — автомат захлопывался
и снова платил), дешёвая проба оживления, раздельный кэш «ответ снят локальной моделью»
и невывод омни-ноги гонки при мёртвом роутере.

Тест офлайновый: `requests.post` и `llm_chat` подменены, сети нет.
    python tests/test_omni_breaker.py

🔴 ТРЕТИЙ ЗАМЕР (13.10, logs/run_20261013_150150): роутер ожил через 17 минут после
падения, а прогон этого не заметил — из открытого окна запрос не отправляется вовсе,
но окно после эскалации 1200с. Отсюда кейс 18: ОДИН дешёвый зонд на OMNI_MID_PROBE_SEC
посреди открытого окна (ответил — автомат закрывается сразу, не ответил — окно живёт
ровно столько же, сколько жило, без продления и без эскалации).

🔴 ЧЕТВЁРТЫЙ ЗАМЕР (13.10, живой smoke logs/run_20261013_160033) — три дыры, которые
офлайн-проверки не видели:
* кейсы 19–20: долетевший отказ запроса, ушедшего ДО открытия, вернулся ровно в миг
  истечения базового окна и был принят за НОВУЮ проверку — 300с → 600с без единого
  свежего удара в роутер. Просроченное свидетельство продлевает, но не эскалирует;
* кейс 21: ритм зонда = OMNI_MID_PROBE_SEC (300с) совпадал с длиной базового окна
  (300с), а метка ставится в миг открытия — зонд приходился ровно на конец окна,
  `omni_midwindow_probes` = 0 за весь прогон. Ритм привязан к ПОЛОВИНЕ окна;
* кейс 11 (нижняя половина): `report_degraded_messages()` падала с
  `NameError: name 'json' is not defined` (в lib/stages.py не было модульного
  `import json`), а её собственный `except Exception` превращал падение в одну
  строчку предупреждения — журнал перепрогона `temp/degraded_msg_ids.json` НЕ
  создавался НИ РАЗУ за всю жизнь функции.
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import config, llm, metrics          # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


class _DeadPost:
    """requests.post, который «висит» (здесь — сразу кидает, время не принципиально)."""

    def __init__(self, error="Read timed out"):
        self.calls = 0
        self.error = error

    def __call__(self, url, headers=None, json=None, timeout=None, **kw):
        self.calls += 1
        raise OSError(self.error)


class _LivePost:
    """requests.post, отвечающий валидным JSON (роутер ожил)."""

    def __init__(self):
        self.calls = 0
        self.timeouts = []

    def __call__(self, url, headers=None, json=None, timeout=None, **kw):
        self.calls += 1
        self.timeouts.append(timeout)
        import json as _jsonmod        # параметр json затирает модуль в этой области
        body = _jsonmod.dumps({"choices": [{"message": {"content": "ожил"}}],
                               "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        class R:
            status_code = 200
            ok = True                     # probe_omni_completion смотрит на r.ok, как requests.Response
            headers = {"Content-Type": "application/json"}
            text = body

            @staticmethod
            def json():
                return _jsonmod.loads(body)
        return R()


class _TimeoutSpyPost:
    """Молчаливый роутер: бросает, ЗАПОМИНАЯ таймаут каждого удара.
    Нужен, чтобы проверить пробу оживления: она обязана читать OMNI_PROBE_TIMEOUT, а не
    полное OMNI_READ_TIMEOUT, и делать ОДИН удар, а не сетку попыток."""

    def __init__(self, error="Read timed out"):
        self.calls = 0
        self.timeouts = []
        self.error = error

    def __call__(self, url, headers=None, json=None, timeout=None, **kw):
        self.calls += 1
        self.timeouts.append(timeout)
        raise OSError(self.error)


class _MidflightBreakPost:
    """Живой ответ, НО посередине запроса другой поток открывает автомат — ровно то,
    что происходит в бою: пока нога гонки висела в тихоходе, соседний вызов успел
    накопить отказы. Ответ долетает уже ПРОСРОЧЕННЫМ и не имеет права захлопнуть окно."""

    def __init__(self, on_call):
        self.on_call = on_call
        self.calls = 0

    def __call__(self, url, headers=None, json=None, timeout=None, **kw):
        self.calls += 1
        self.on_call()
        return _LivePost()(url, headers=headers, json=json, timeout=timeout)


def reset_breaker():
    llm._omni_fail_streak = 0
    llm._omni_open_until = 0.0
    llm._omni_last_reason = ""
    llm._omni_opened_at = 0.0        # миг открытия — иначе старый успех считается просроченным
    llm._omni_break_level = 0        # эскалация окна тоже сбрасывается, иначе кейсы накапливают окно
    llm._omni_slow_streak = 0        # серия медленных ответов — тоже состояние автомата
    # Зонд посреди открытого окна (кейс 18) считаем ИЗРАСХОДАННЫМ: иначе кейсы 2–3,
    # проверяющие «при открытом автомате в роутер не стучатся», падали бы по одной
    # легальной причине — им разрешён один дешёвый зонд на OMNI_MID_PROBE_SEC.
    # Кейс 18 обнуляет метку сам, чтобы проверить зонд по настоящему.
    llm._omni_mid_probe_at = time.monotonic()
    llm._omni_break_window_sec = 0.0   # длина последнего окна — из неё считается ритм зонда
    llm.reset_text_backends()
    llm._text_used.val = None        # «кем снят последний ответ» — не должно течь из кейса в кейс


def patch_post(factory):
    real = llm.requests.post
    llm.requests.post = factory
    return real


def main():
    print("=== test_omni_breaker: автомат OmniRouter ===")
    if not config.OMNI_KEY:
        config.OMNI_KEY = "test-key"          # без ключа omni_chat не доходит до сети
    old = (config.OMNI_BREAK_AFTER, config.OMNI_BREAK_SEC, config.TEXT_BACKEND,
           config.OMNI_MID_PROBE_SEC)
    config.OMNI_BREAK_AFTER = 2
    config.OMNI_BREAK_SEC = 300
    config.OMNI_MID_PROBE_SEC = 300   # ритм зонда: в тесте он не должен зависеть от .env
    # Важно: кейс 3 бессилен, если в .env стоит TEXT_BACKEND=lm — там текст и так не идёт на
    # роутер, и проверка «минуя роутер» стала бы ложной. Гоняем именно диспетчер omni.
    config.TEXT_BACKEND = "omni"

    try:
        # ── 1. отказы открывают автомат
        reset_breaker()
        dead = _DeadPost()
        real = patch_post(dead)
        try:
            for _ in range(config.OMNI_BREAK_AFTER):
                try:
                    llm.omni_chat("тест", attempts=1)
                except Exception:
                    pass
            st = llm.omni_breaker_state()
            check("после OMNI_BREAK_AFTER отказов автомат открыт", st["open"] is True, str(st))
            check("причина отказа сохранена (её печатает ватчдог)",
                  "Read timed out" in st["reason"], st["reason"])

            # ── 2. с открытым автоматом запрос НЕ отправляется и не ждёт таймаут
            calls_before = dead.calls
            t0 = time.perf_counter()
            err = None
            try:
                llm.omni_chat("тест", attempts=2)
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
            dt = time.perf_counter() - t0
            # 🔴 Нулевых ударов здесь ровно потому, что зонд уже израсходован
            # (reset_breaker), а не потому, что их вообще не бывает: один дешёвый зонд
            # на окно — законное исключение, он проверен кейсом 18.
            check("запрос в мёртвый роутер не отправляется", dead.calls == calls_before,
                  f"{dead.calls - calls_before} новых ударов")
            check("отказ мгновенный (не 300с на попытку)", dt < 0.5, f"{dt:.3f}с")
            check("в ошибке названы и окно, и причина",
                  err is not None and "автомат открыт" in err and "Read timed out" in err,
                  str(err))
        finally:
            patch_post(real)

        # ── 3. text_chat с открытым автоматом идёт прямо в LM (без плат за роутер)
        reset_breaker()
        llm.omni_break("проверка теста", seconds=300)
        seen = {"lm_calls": 0}
        real_llm_chat = llm.llm_chat

        def fake_llm_chat(content, **kw):
            seen["lm_calls"] += 1
            return "LM-ответ"
        llm.llm_chat = fake_llm_chat
        real_post = llm.requests.post

        def exploding_post(*a, **kw):
            raise AssertionError("text_chat должен НЕ стучаться в мёртвый роутер")
        llm.requests.post = exploding_post
        try:
            out = llm.text_chat("тест", attempts=2)
            check("текст ушёл на LM Studio, минуя роутер",
                  out == "LM-ответ" and seen["lm_calls"] == 1, f"{out!r} {seen}")
        finally:
            llm.llm_chat = real_llm_chat
            llm.requests.post = real_post

        # ── 4. окно истекло → живой запрос закрывает автомат
        reset_breaker()
        llm.omni_break("проверка теста", seconds=0.2)
        check("пока окно открыто — автомат активен", llm.omni_breaker_state()["open"] is True)
        time.sleep(0.25)
        check("окно истекло — автомат сам выпускает пробный запрос",
              llm.omni_breaker_state()["open"] is False)
        live = _LivePost()
        real = patch_post(live)
        try:
            out = llm.omni_chat("тест", attempts=1)
            st = llm.omni_breaker_state()
            check("оживший роутер закрыл автомат",
                  out == "ожил" and st["fail_streak"] == 0 and not st["open"], str(st))
        finally:
            patch_post(real)

        # ── 5. диагностика производства видит состояние роутера
        from lib import stages
        reset_breaker()
        d = stages.work_diagnostics()
        check("work_diagnostics отдаёт состояние Omni", "omni" in d, str(sorted(d)))
        check("в живом состоянии строка не паникует", "Omni жив" in stages._diag_line(d),
              stages._diag_line(d))
        llm.omni_break("упрёлый роутер", seconds=123)
        d = stages.work_diagnostics()
        line = stages._diag_line(d)
        check("мёртвый роутер виден одной строкой в join/ватчдоге",
              "Omni мёртв" in line and "123" in line and "упрёлый роутер" in line, line)
        reset_breaker()

        # ── 6. ЭСКАЛАЦИЯ ОКНА: повторное открытие стоит вдвое дороже прошлого
        windows = []
        for _ in range(4):
            llm._omni_open_until = 0.0      # окно «истекло», следующее открытие — с чистого листа
            llm.omni_break("тест эскалации")
            windows.append(round(llm.omni_breaker_state()["seconds_left"]))
        check("окно автомата эскалируется ×2 (иначе прогон платит таймаутами снова)",
              windows[0] < windows[1] < windows[2], str(windows))
        cap = max(config.OMNI_BREAK_SEC, config.OMNI_BREAK_MAX_SEC)
        check("эскалация имеет потолок (прогон не встаёт насовсем)",
              max(windows) <= cap, f"{windows} против потолка {cap}")
        llm.omni_reset()
        check("оживший роутер сбрасывает эскалацию окна", llm._omni_break_level == 0,
              str(llm._omni_break_level))
        reset_breaker()

        # ── 7. ПРОБА ОЖИВЛЕНИЯ ДЕШЁВАЯ: окно истекло, первый удар — на коротком таймауте
        llm._omni_fail_streak = 3          # «было N отказов, окно только что истекло»
        spy = _TimeoutSpyPost()
        real = patch_post(spy)
        try:
            try:
                llm.omni_chat("тест", attempts=3)
            except Exception:
                pass
            check("проба оживления читает OMNI_PROBE_TIMEOUT, а не OMNI_READ_TIMEOUT",
                  bool(spy.timeouts) and all(t[1] == config.OMNI_PROBE_TIMEOUT for t in spy.timeouts),
                  str(spy.timeouts))
            check("проба оживления — ОДИН удар, а не сетка попыток × комбо",
                  spy.calls == 1, f"{spy.calls} ударов")
        finally:
            patch_post(real)
        reset_breaker()

        # ── 7b. контрольный залп: без пробы оживления работают полные окно и попытки
        spy2 = _TimeoutSpyPost()
        real = patch_post(spy2)
        try:
            try:
                llm.omni_chat("тест", attempts=2)
            except Exception:
                pass
            check("в живом режиме таймаут reads полный",
                  bool(spy2.timeouts) and all(t[1] == config.OMNI_READ_TIMEOUT for t in spy2.timeouts),
                  str(spy2.timeouts))
            check("в живом режиме используются все попытки", spy2.calls == 2, f"{spy2.calls}")
        finally:
            patch_post(real)
        reset_breaker()

        # ── 8. PRE-FLIGHT МЕРИТ ИМЕННО completion (замер 13.10: /models отвечал, генерация молчала)
        spy3 = _TimeoutSpyPost()
        real = patch_post(spy3)
        try:
            ok, why = llm.probe_omni_completion()
            check("проба даёт (ok, причина) и не бросает на мёртвом роутере",
                  ok is False and bool(why), f"{ok!r} {why!r}")
            check("проба короткая (не OMNI_READ_TIMEOUT)",
                  bool(spy3.timeouts) and spy3.timeouts[0][1] == config.OMNI_PROBE_TIMEOUT,
                  str(spy3.timeouts))
            patch_post(_LivePost())
            ok, why = llm.probe_omni_completion()
            check("живая генерация видена пробе как успех", ok is True and bool(why), f"{ok!r} {why!r}")
        finally:
            patch_post(real)
        reset_breaker()

        # ── 9. КЭШ РАЗЛИЧАЕТ РЕАЛЬНО ОТВЕТИВШИЙ БЭКЕНД (галлюцинации не притворяются Omni)
        from lib import agent
        sig_clean, sig_bad = agent._backend_sig(), agent._backend_sig(degraded=True)
        check("подпись кэша деградации отличается от чистой и заметна на глаз",
              sig_clean != sig_bad and "lmfb" in sig_bad, f"{sig_clean} / {sig_bad}")
        p_clean = os.path.basename(agent._raw_cache_path(1, "текст", "", degraded=False))
        p_bad = os.path.basename(agent._raw_cache_path(1, "текст", "", degraded=True))
        check("файл LM-фолбэка никогда не читается живым прогоном",
              p_clean != p_bad, f"{p_clean} / {p_bad}")
        check("судья изолирует деградированный вердикт так же",
              agent._judge_sig() != agent._judge_sig(degraded=True),
              f"{agent._judge_sig()} / {agent._judge_sig(degraded=True)}")
        llm.omni_break("тест: роутер мёртв", seconds=300)
        check("при открытом автомате деградация предсказывается до вызова",
              agent._text_degraded() is True, str(llm.omni_breaker_state()))
        reset_breaker()
        llm.reset_text_backends()
        llm._text_used.val = None
        llm._mark_used("lm")
        check("LM-фолбэк виден постфактум и помечает сообщение",
              agent._answer_degraded() is True and llm.any_local_fallback() is True,
              str(llm.last_text_backend()))
        llm._mark_used("omni")
        check("живой Omni-ответ деградацией не считается",
              agent._answer_degraded() is False, str(llm.last_text_backend()))
        llm.reset_text_backends()
        check("начали новое сообщение — накопленный признак пуст",
              llm.any_local_fallback() is False, str(llm.any_local_fallback()))
        reset_breaker()

        # ── 10. ГОНКА НЕ ПОДНИМАЕТ ОМНИ-НОГУ, КОГДА АВТОМАТ ОТКРЫТ
        old_race_backend = getattr(config, "RACE_BACKEND", "auto")
        config.RACE_BACKEND = "auto"
        seen_legs = []
        leg_threads = {}
        real_race = agent._race_call
        real_parse = agent.parse_race_answer
        # формат не важен: пусть «валидным» считается любой ответ, чтобы победителем
        # стала ровно та нога, которую реально поднял extract_one
        agent.parse_race_answer = lambda raw: {"signals": [], "bonds": []}

        def spy_race(backend, content):
            seen_legs.append(backend)
            leg_threads[backend] = threading.current_thread().name
            time.sleep(0.05)         # чтобы вторая нога успела стартовать до break по победителю
            return "заглушка"
        agent._race_call = spy_race
        try:
            llm.omni_break("тест: роутер мёртв", seconds=300)
            parsed, won = agent.extract_one("привет")
            check("омни-нога не поднимается при открытом автомате",
                  parsed is not None and seen_legs == ["lm"], str(seen_legs))
            # 🔴 ОДНА НОГА НЕ ИМЕЕТ ПРАВА БЫТЬ ГОНКОЙ (замер 13.10,
            # logs/run_20261013_150150): она сидит в очереди на глобальный `_lm_lock`, а
            # RACE_TIMEOUT считается ОТ СТАРТА гонки — msg=2908 так протаймаутился
            # (race_no_answer), а вызывающий ВТОРОЙ раз поставил ту же работу в ту же
            # очередь (запасной JSON-агент ждал 474.9с). Одинокая нога вызывается в нити
            # воркера, без общего бюджета гонки.
            check("одна нога вызывается в этой же нити — без нити гонки и без её бюджета",
                  leg_threads.get("lm") == threading.current_thread().name, str(leg_threads))
            check("ответ одной LM помечается как деградация (сообщение на перепрогон)",
                  llm.any_local_fallback() is True, str(llm.any_local_fallback()))
            seen_legs.clear()
            leg_threads.clear()
            reset_breaker()
            agent.extract_one("привет")
            time.sleep(0.2)          # обе ниты стартуют сразу, но даём им долететь до записи
            check("при живом роутере гонка по-прежнему двухногая",
                  "omni" in seen_legs and "lm" in seen_legs, str(seen_legs))
            check("при живом роутере ноги сидят в отдельных нитях race_* (гонка не свернута)",
                  str(leg_threads.get("lm", "")).startswith("race_"), str(leg_threads))
        finally:
            agent._race_call = real_race
            agent.parse_race_answer = real_parse
            config.RACE_BACKEND = old_race_backend
            reset_breaker()

        # ── 11. ЖУРНАЛ ДЕГРАДАЦИИ: что перепрогонять после починки роутера
        stages._degraded_msgs.clear()
        stages._mark_degraded_message(111, "laya_race")
        stages._mark_degraded_message(222, "json_agent")
        check("деградированные сообщения собраны по ИМЕНАМ",
              stages.degraded_msg_ids() == {111: "laya_race", 222: "json_agent"},
              str(stages.degraded_msg_ids()))
        # 🔴 ЗАПИСЬ ЖУРНАЛА — ОТДЕЛЬНАЯ ПРОВЕРКА (замер 13.10, logs/run_20261013_160033):
        # проверка выше заканчивалась словарём в памяти и не видела, что сам файл не
        # пишется. `report_degraded_messages()` падала с `NameError: name 'json' is not
        # defined` (в lib/stages.py не было модульного `import json`), её собственный
        # `except Exception` проглатывал это в строчку `[деградация] не записал ...`, и
        # список перепрогона НЕ СОЗДАВАЛСЯ НИ РАЗУ — то есть совет владельца «перепрогнать
        # после починки роутера» был невыполним.
        deg_path = os.path.join(config.TEMP_DIR, f"test_degraded_ids_{os.getpid()}.json")
        if os.path.exists(deg_path):
            os.remove(deg_path)
        real_deg = stages.DEGRADED_FILE
        stages.DEGRADED_FILE = deg_path
        try:
            stages.report_degraded_messages()
            check("журнал деградации реально записан на диск (не только в памяти)",
                  os.path.exists(deg_path), deg_path)
            got = {}
            if os.path.exists(deg_path):
                with open(deg_path, encoding="utf-8") as f:
                    got = json.load(f)
            check("в журнале лежат именно те msg_id и ветки, что помечены",
                  got.get("msg_ids") == [111, 222]
                  and got.get("why") == {"111": "laya_race", "222": "json_agent"},
                  json.dumps(got, ensure_ascii=False))
            check("журнал сам подсказывает команду перепрогона",
                  "pipeline.py --produce-only --ids 111,222" in (got.get("hint") or ""),
                  str(got.get("hint")))
        finally:
            stages.DEGRADED_FILE = real_deg
            if os.path.exists(deg_path):
                os.remove(deg_path)
        stages._degraded_msgs.clear()

        # ── 12. МЕДЛЕННЫЙ (НО ЖИВОЙ) РОУТЕР — ТОЖЕ ОТКАЗ (замер 13.10)
        # Раньше любой непустой ответ звал omni_reset(): автомат при тихоходе не
        # открывался НИ РАЗУ, а в журнале стояло «Omni жив (отказов подряд 0)» при
        # нуле коммитов. Порог — config.OMNI_SLOW_SEC.
        reset_breaker()
        slow1 = llm._omni_latency(config.OMNI_SLOW_SEC + 1)
        check("ответ дольше порога считается медленным", slow1 is True,
              f"порог {config.OMNI_SLOW_SEC}с")
        check("один медленный ответ автомат НЕ открывает", llm.omni_dead() is False,
              str(llm.omni_breaker_state()))
        check("медленный успех не обнулил серию",
              llm.omni_breaker_state()["slow_streak"] == 1,
              str(llm.omni_breaker_state()["slow_streak"]))
        llm._omni_latency(config.OMNI_SLOW_SEC + 1)
        st = llm.omni_breaker_state()
        check("после OMNI_BREAK_AFTER медленных подряд автомат открыт",
              st["open"] is True and "МЕДЛЕННЫЙ" in (st["reason"] or ""), str(st))
        reset_breaker()
        llm._omni_latency(config.OMNI_SLOW_SEC + 1)
        llm._omni_latency(0.1)
        check("быстрый ответ сбрасывает серию медленных",
              llm.omni_breaker_state()["slow_streak"] == 0,
              str(llm.omni_breaker_state()["slow_streak"]))
        check("сброс серии не открыл автомат", llm.omni_dead() is False,
              str(llm.omni_breaker_state()))
        reset_breaker()

        # ── 13. МЕДЛЕННЫЙ РОУТЕР НЕ ИМЕЕТ ПРАВА НА ПОЛНЫЙ ТАЙМАУТ
        timeouts2 = []

        class _TimeoutCaptor:
            ok = True
            status_code = 200

            def __init__(self, *a, **kw):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "OK"}}]}

        def captor_post(url, headers=None, json=None, timeout=None, stream=None,
                        **kw):
            timeouts2.append(timeout)
            return _TimeoutCaptor()
        real_post2 = llm.requests.post
        llm.requests.post = captor_post
        try:
            cap = min(config.OMNI_READ_TIMEOUT,
                      max(config.OMNI_SLOW_TIMEOUT_SEC, config.OMNI_PROBE_TIMEOUT))
            llm.omni_chat("тест", attempts=1)
            check("здоровый роутер читается полный OMNI_READ_TIMEOUT",
                  timeouts2 and timeouts2[-1][1] == config.OMNI_READ_TIMEOUT,
                  str(timeouts2[-1] if timeouts2 else None))
            llm._omni_slow_streak = 1        # серия есть, автомат ещё закрыт
            llm.omni_chat("тест", attempts=1)
            check("при серии медленных удар читается не дольше порога",
                  timeouts2[-1][1] == cap, f"{timeouts2[-1][1]} != {cap}")
            llm._omni_slow_streak = 0
            llm._omni_fail_streak = 1        # probation: проба ещё дешевле
            llm.omni_chat("тест", attempts=3)
            check("проба оживления остаётся короткой",
                  timeouts2[-1][1] == config.OMNI_PROBE_TIMEOUT,
                  str(timeouts2[-1][1]))
        finally:
            llm.requests.post = real_post2
            reset_breaker()

        # ── 14. PRE-FLIGHT ВИДИТ НЕ ТОЛЬКО МЁРТВЫЙ, НО И ТИХОХОДНЫЙ РОУТЕР
        # 🔴 ОБЯЗАТЕЛЬНО ПОД ЗАГЛУШКОЙ: без неё probe_omni_completion стучится в живой
        # роутер и вернёт ReadTimeout (молчание) вместо вердикта «МЕДЛЕННЫЙ» — проверка
        # начала бы зависеть от того, как сегодня себя ведёт сеть (замер 13.10: роутер
        # то отвечает за 1.8с, то молчит 507с).
        old_slow = config.OMNI_SLOW_SEC
        config.OMNI_SLOW_SEC = 0            # любой ответ = медленный
        real_post3 = patch_post(_LivePost())
        try:
            ok, reason = llm.probe_omni_completion()
            check("медленный пробник — не OK", ok is False, str((ok, reason)))
            check("причина говорит про МЕДЛЕННЫЙ, а не про молчание",
                  "МЕДЛЕННЫЙ" in (reason or ""), str(reason))
        finally:
            patch_post(real_post3)
            config.OMNI_SLOW_SEC = old_slow
            reset_breaker()

        # ── 15. «OMNI ЖИВ» БОЛЬШЕ НЕ ВРЁТ: медленные подряд видны в сердцебиении
        llm._omni_slow_streak = 2
        line = stages._diag_line(stages.work_diagnostics())
        check("медленных подряд видно одной строкой join-сердцебиения",
              "медленных подряд 2" in line, line)
        reset_breaker()

        # ── 16. ДОЛЕТЕВШИЕ ОТКАЗЫ НЕ ПРОДЛЕВАЮТ И НЕ ЭСКАЛИРУЮТ ОТКРЫТОЕ ОКНО
        # Замер 13.10 (logs/run_20261013_143641): пока автомат был закрыт, в роутер уже
        # летело несколько ударов (нога гонки, облигации, судья), и все они вернулись
        # отказами СПУСТЯ рука об руку после открытия. Старая схема на каждом из них
        # продлевала окно и поднимала уровень — 300с → 600с за минуту БЕЗ новой проверки
        # роутера, то есть прогон сам себя загонял в потолок OMNI_BREAK_MAX_SEC.
        reset_breaker()
        llm.omni_break("первое открытие", seconds=300)
        left1 = llm.omni_breaker_state()["seconds_left"]
        lvl1 = llm._omni_break_level
        again = llm.omni_break("долетевший отказ запроса, ушедшего до открытия", seconds=300)
        st = llm.omni_breaker_state()
        check("при открытом автомате повторное открытие ничего не меняет",
              again is False and abs(st["seconds_left"] - left1) < 3.0,
              f"{left1} → {st['seconds_left']}")
        check("эскалация не растёт от долетевших отказов",
              llm._omni_break_level == lvl1, f"{lvl1} → {llm._omni_break_level}")
        check("но причина последнего отказа всё равно видна",
              "долетевший отказ" in (st["reason"] or ""), str(st["reason"]))
        reset_breaker()

        # ── 17. ДОЛЕТЕВШИЙ ОТВЕТ НЕ ХЛОПНЕТ АВТОМАТ
        # Без этой проверки качели возвращались: автомат открывался, а через десятки
        # секунд in-flight ответ захлопывал его, и журнал снова печатал «Omni жив».
        opened = {"did": False}

        def open_midflight():
            if not opened["did"]:
                opened["did"] = True
                llm.omni_break("отказ соседнего потока, пока этот запрос в полёте",
                               seconds=300)

        real4 = patch_post(_MidflightBreakPost(open_midflight))
        try:
            out = llm.omni_chat("тест", attempts=1)
            st = llm.omni_breaker_state()
            check("долетевший ответ использован по назначению", out == "ожил", str(out))
            check("но захлопнуть автомат он не мог — окно дослуживает",
                  st["open"] is True, str(st))
            check("просроченный успех виден в метриках (omni_stale_success_kept_open)",
                  opened["did"] is True, str(opened))
            # тот же успех, но НАЧАТЫЙ ПОСЛЕ открытия — это честная проба оживления
            # (часы те же, что и внутри llm: perf_counter, monotonic тут ни при чём)
            fresh = time.perf_counter() + 1.0
            check("успех, начатый после открытия, автомат закрывает",
                  llm._omni_stale_success(fresh) is False, str(fresh))
        finally:
            patch_post(real4)
            reset_breaker()

        # ── 18. ЗОНД ПОСРЕДИ ОТКРЫТОГО ОКНА: роутер ожил — узнаём сразу, а не в конце окна
        # Замер 13.10 (logs/run_20261013_150150): роутер лёг в 15:02 и ожил к 15:19
        # (`python temp/check_backends.py` дал честную пробу за 3.4с), но прогон этого НЕ
        # видел: из открытого окна запрос не отправляется вовсе, а окно после эскалации
        # было 1200с — двадцать минут всего текста через один `_lm_lock`.
        reset_breaker()
        llm.omni_break("окно открыто", seconds=300)
        left18 = llm.omni_breaker_state()["seconds_left"]
        lvl18 = llm._omni_break_level
        dead18 = _TimeoutSpyPost()
        real = patch_post(dead18)
        try:
            llm._omni_mid_probe_at = 0.0          # зонд ещё не брался
            try:
                llm.omni_chat("тест", attempts=3)
            except Exception:
                pass
            st = llm.omni_breaker_state()
            check("зонд посреди окна отправляется — ровно ОДИН удар",
                  dead18.calls == 1, f"{dead18.calls} ударов")
            check("зонд читается OMNI_PROBE_TIMEOUT, а не полным OMNI_READ_TIMEOUT",
                  bool(dead18.timeouts)
                  and dead18.timeouts[0][1] == config.OMNI_PROBE_TIMEOUT,
                  str(dead18.timeouts))
            check("не ответивший зонд окно НЕ продлевает и НЕ эскалирует",
                  abs(st["seconds_left"] - left18) < 3.0
                  and llm._omni_break_level == lvl18,
                  f"{left18} → {st['seconds_left']}, уровень {lvl18} → "
                  f"{llm._omni_break_level}")
            n18 = dead18.calls
            for _ in range(2):                     # соседние нити не умножают зонд
                try:
                    llm.omni_chat("тест", attempts=3)
                except Exception:
                    pass
            check("второго зонда в то же окно нет (ритм OMNI_MID_PROBE_SEC)",
                  dead18.calls == n18, f"+{dead18.calls - n18} ударов")
        finally:
            patch_post(real)
        live18 = _LivePost()
        real = patch_post(live18)
        try:
            llm._omni_mid_probe_at = 0.0
            out = llm.omni_chat("тест", attempts=3)
            st = llm.omni_breaker_state()
            check("ответивший зонд закрыл автомат, не дожидаясь конца окна",
                  out == "ожил" and st["open"] is False and st["fail_streak"] == 0,
                  f"{out!r} {st}")
            # успех зонда НЕ просроченный: он начат после `_omni_opened_at`, поэтому
            # автомат захлопнулся сам, а не по истечении окна
            check("после успешного зонда метка окна очищена", llm._omni_opened_at == 0.0,
                  str(llm._omni_opened_at))
            check("ритм зонда обнулён вместе с автоматом",
                  llm._omni_mid_probe_at == 0.0, str(llm._omni_mid_probe_at))
        finally:
            patch_post(real)
            reset_breaker()

        # ── 19. ДОЛЕТЕВШИЙ ОТКАЗ ПРОДЛЕВАЕТ ОКНО, НО НЕ ЭСКАЛИРУЕТ
        # Замер 13.10 (живой smoke, logs/run_20261013_160033): pre-flight сказал «жив»
        # (3.0с), потом роутер ответил 2 раза из 7 и автомат открылся на базовые 300с, а
        # ровно в миг его истечения вернулся удар, ушедший ДО открытия и сидевший в
        # молчавшем роутере все OMNI_READ_TIMEOUT=300с. Старая схема приняла его за НОВУЮ
        # проверку: «автомат ОТКРЫТ на 600с: подряд 5 отказов … (read timeout=300)» —
        # эскалация без единой свежей проверки роутера, ровно то, за что владелец ловил
        # качели. Просроченное свидетельство имеет право продлить нездоровье, но не
        # имеет права удорожать окно — его судьбу решает дешёвый зонд.
        reset_breaker()
        llm.omni_break("первое открытие: короткая проба не прошла")   # seconds=None → ×2 за глаза
        lvl19 = llm._omni_break_level
        win19 = llm.omni_breaker_state()["seconds_left"]
        opened19 = llm._omni_opened_at
        llm._omni_open_until = time.monotonic() - 0.01      # окно истекло само, успеха не было
        check("окно истекло — автомат выпущен (но роутер никто заново не проверял)",
              llm.omni_dead() is False, str(llm.omni_breaker_state()))
        stale0 = metrics.get("omni_breaker_stale_reopens")
        llm._omni_failed("ReadTimeout (read timeout=300)", started=opened19 - 1.0)
        st = llm.omni_breaker_state()
        check("долетевший отказ снова открыл автомат (роутер всё ещё нездоров)",
              st["open"] is True, str(st))
        check("окно ПОВТОРИЛОСЬ, а не удвоилось",
              abs(st["seconds_left"] - win19) < 5.0, f"{win19} → {st['seconds_left']}")
        check("ступень эскалации не тронута (новой проверки роутера не было)",
              llm._omni_break_level == lvl19, f"{lvl19} → {llm._omni_break_level}")
        check("просроченное открытие видно в метрике omni_breaker_stale_reopens",
              metrics.get("omni_breaker_stale_reopens") == stale0 + 1,
              f"{stale0} → {metrics.get('omni_breaker_stale_reopens')}")
        check("_omni_stale_evidence не требует открытого окна (окно уже истекло)",
              llm._omni_stale_evidence(opened19 - 1.0) is True
              and llm._omni_stale_evidence(opened19 + 1.0) is False,
              str((llm._omni_stale_evidence(opened19 - 1.0),
                   llm._omni_stale_evidence(opened19 + 1.0))))
        reset_breaker()

        # ── 20. СВЕЖИЙ ОТКАЗ ЭСКАЛИРУЕТСЯ ПО-ПРЕЖНЕМУ (смысл автомата не сломан)
        # Если бы просрочкой называлось всё подряд, окно никогда не росло бы, а фиксированные
        # 300с короче цены обнаружения смерти — именно вторая замерная дыра (13.10).
        reset_breaker()
        llm.omni_break("первое открытие")
        lvl20 = llm._omni_break_level
        win20 = llm.omni_breaker_state()["seconds_left"]
        llm._omni_open_until = time.monotonic() - 0.01
        stale20 = metrics.get("omni_breaker_stale_reopens")
        llm._omni_failed("ReadTimeout от запроса, ушедшего ПОСЛЕ проверки",
                         started=time.perf_counter())
        st = llm.omni_breaker_state()
        check("свежее открытие удваивает окно", st["open"] is True
              and st["seconds_left"] > win20 * 1.5,
              f"{win20} → {st['seconds_left']}")
        check("свежее открытие поднимает ступень эскалации",
              llm._omni_break_level == lvl20 + 1, f"{lvl20} → {llm._omni_break_level}")
        check("свежее открытие НЕ считается просроченным",
              metrics.get("omni_breaker_stale_reopens") == stale20,
              f"{stale20} → {metrics.get('omni_breaker_stale_reopens')}")
        reset_breaker()

        # ── 21. РИТМ ЗОНДА = ПОЛОВИНА ОКНА, ИНАЧЕ ЗОНД ПОПАДАЕТ В КОНЕЦ ОКНА
        # Замер 13.10 (живой smoke, logs/run_20261013_160033): при OMNI_MID_PROBE_SEC=300 и
        # базовом окне 300с метка `_omni_mid_probe_at` ставится В МОМЕНТ открытия, поэтому
        # первый законный зонд приходился ровно на миг его истечения —
        # `omni_midwindow_probes` = 0 за весь прогон при ДВУХ открытых окнах и девяти
        # отказах гейта, то есть польза была только у эскалированных окон.
        reset_breaker()
        old_probe_to = config.OMNI_PROBE_TIMEOUT
        config.OMNI_PROBE_TIMEOUT = 25        # ритм считается от цены зонда, фиксируем её
        try:
            llm.omni_break("окно 300с", seconds=300)
            cad = min(config.OMNI_MID_PROBE_SEC,
                      max(2 * config.OMNI_PROBE_TIMEOUT, int(300 // 2)))
            check("длина открытого окна запомнена (из неё считается ритм зонда)",
                  llm._omni_break_window_sec == 300, str(llm._omni_break_window_sec))
            check("ритм зонда привязан к окну и короче OMNI_MID_PROBE_SEC",
                  cad < config.OMNI_MID_PROBE_SEC,
                  f"{cad}с против {config.OMNI_MID_PROBE_SEC}с")
            check("сразу после открытия зонда нет (мы только что убедились, что роутер мёртв)",
                  llm._omni_mid_probe_grant() is False)
            llm._omni_mid_probe_at = time.monotonic() - (cad - 1)
            check(f"на {cad - 1}с ещё рано", llm._omni_mid_probe_grant() is False)
            llm._omni_mid_probe_at = time.monotonic() - (cad + 1)
            check(f"на {cad + 1}с зонд разрешён (половина базового окна)",
                  llm._omni_mid_probe_grant() is True)
            # длинное (эскалированное) окно: ритм НЕ чаще OMNI_MID_PROBE_SEC — окно//2=600
            # больше, и зонды не должны размножаться
            llm._omni_open_until = time.monotonic() - 0.01
            llm.omni_break("окно 1200с", seconds=1200)
            llm._omni_mid_probe_at = time.monotonic() - (config.OMNI_MID_PROBE_SEC - 1)
            check("в длинном окне ритм остаётся OMNI_MID_PROBE_SEC (окно//2 не множит зонды)",
                  llm._omni_mid_probe_grant() is False)
            llm._omni_mid_probe_at = time.monotonic() - (config.OMNI_MID_PROBE_SEC + 1)
            check("на OMNI_MID_PROBE_SEC зонд проходит и в длинном окне",
                  llm._omni_mid_probe_grant() is True)
        finally:
            config.OMNI_PROBE_TIMEOUT = old_probe_to
            reset_breaker()

        # ── 22. «OMNI ЖИВ» НЕ ПЕЧАТАЕТСЯ, КОГДА РОУТЕР ПОСЛЕ ОКНА ЕЩЁ НЕ ПРОВЕРЕН
        # Замер 13.10 (живой smoke, logs/run_20261013_162933): в 16:53 сердцебиение сказало
        # «Omni жив (отказов подряд 7), медленных подряд 1», а через десять секунд тот же
        # удар открыл окно на 1200с. По этой строке владелец решает, трогать ли роутер, —
        # значит «жив» обязан звучать только после НАСТОЯЩЕГО успеха, а «автомат выпущен»
        # это лишь «следующий удар попробует проверить роутер».
        reset_breaker()
        line = stages._diag_line(stages.work_diagnostics())
        check("после сброса (успех был) — честное «Omni жив»", "Omni жив" in line, line)
        llm.omni_break("окно 300с", seconds=300)
        llm._omni_open_until = time.monotonic() - 0.01      # окно истекло, успеха не было
        line = stages._diag_line(stages.work_diagnostics())
        check("истёкшее окно без успеха — НЕ «жив», а «под проверкой»",
              "Omni жив" not in line and "под проверкой" in line, line)
        check("строка называет счётчик отказов и причину (видно, что лечить)",
              "отказов подряд" in line and "окно 300с" in line, line)
        reset_breaker()
        llm.omni_break("окно 300с", seconds=300)
        line = stages._diag_line(stages.work_diagnostics())
        check("открытое окно — как и раньше, «Omni мёртв»", "Omni мёртв" in line, line)
        reset_breaker()
    finally:
        (config.OMNI_BREAK_AFTER, config.OMNI_BREAK_SEC, config.TEXT_BACKEND,
         config.OMNI_MID_PROBE_SEC) = old
        reset_breaker()

    print()
    if FAILS:
        print(f"ПРОВАЛЕНО: {len(FAILS)} — {', '.join(FAILS)}")
        print("Смотри lib/llm.py: omni_breaker_state/omni_break/omni_reset/_omni_failed "
              "_omni_latency/_omni_stale_success/_omni_stale_evidence/_omni_mid_probe_grant "
              "и гейт в начале omni_chat; журнал деградации — lib/stages.py "
              "report_degraded_messages (там же `import json`).")
        return 1
    print("ВСЁ ЗЕЛЕНО")
    return 0


if __name__ == "__main__":
    sys.exit(main())
