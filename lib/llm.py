"""Низкий уровень работы с LLM-бэкендами.

Два сервера, у каждого своя роль:
  * LM Studio  (`llm_chat`)  — зрение (картинки и PDF без текстового слоя)
                             И фолбэк текста, если OmniRouter лёг;
  * OmniRouter (`omni_chat`) — текст: агент-извлекатель и судья (быстрее и не греет GPU);
  * `text_chat` — диспетчер: отдаёт текст на OmniRouter (OMNI_MODEL, attempts ударов),
    а если роутер лёг — молча падает на LM Studio, чтобы прогон не вставал.
🔴 ОДНА МОДЕЛЬ на каждом бэкенде. Ни LM-фолбэка по MODEL_FALLBACK, ни Omni-
цепочки с OMNI_MODEL_ALT: LM при свопе моделей грузит другой .gguf с диска
(винт кряхтит), а `auto/best-reasoning` хуже на тексте и ест таймауты.
Ретраи идут в ту же модель с паузами (сервер может быть «холодным»)."""
import json
import os
import re
import threading
import time

from contextlib import contextmanager

import requests

from . import config, metrics

# LM Studio и параллельные запросы к нему = риск краша сервера на большом вижен-
# payload. В 2-потоковом прогоне зрение обязано идти строго по очереди.
# 🔴 ОЧЕРЕДЬ НА ЛЮБОЙ ЗАПРОС К LM: через этот же лок идут и вижен, и текстовый
# фолбэк (llm_chat вызывается из text_chat при падении OmniRouter). Одна нить
# внутри LM в любой момент времени — свопов моделей и HTTP 500 от конкуренции нет.
_lm_lock = threading.Lock()
# Кто держит лок — обычные переменные под микро-локом, а НЕ threading.local.
# threading.local показывает Держателя только самой держательнице: ватчдогу и строке
# «ждёт _lm_lock (занят …)」 нужно имя ЧУЖОЙ нити, поэтому в 09.10 диагностика
# печатала ровно «занят ?» — в тот момент, когда была нужна по-настоящему.
_lm_owner = None                    # имя нити, держащей лок прямо сейчас
_lm_since = None                    # time.monotonic() момента взятия лока
_lm_waiters = 0                     # сколько нитей стоит в очереди за локом
_lm_meta_lock = threading.Lock()
# Какая модель LM Studio обслуживалась последней. Нужна только для диагностики:
# LM держит в RAM одну большую модель, и запрос ДРУГОЙ id заставляет сервер выгрузить
# 20+ ГБ и читать с диска новую (замер 13.10, logs/run_20261013_162933: текстовая нога
# гонки зовёт RACE_MODEL_LM=phi-3-mini, воркер-фолбэк зовёт MODEL_PRIMARY=qwen3.6, и
# между ними LM ответила HTTP 400 «Failed to load model … Engine protocol startup was
# aborted»). Молча этот разворот неотличим от поломки промпта.
_lm_last_model = None

# Хуки вокруг блокирующего ожидания _lm_lock: воркер-нить освобождает слот
# активного агента пока ждёт LM и забирает обратно после. Ставит stages.
_before_lm_wait = None
_after_lm_wait = None

# Сколько жить одному стриму в консоль: молча висящий 20 минут запрос неотличим от
# умершего, а одна строка в минуту говорит «модель генерит, X знаков принято».
_LM_HEARTBEAT_SEC = int(os.getenv("LM_HEARTBEAT_SEC", "60"))

# Минимум, за который ОДИН удар в LM Studio имеет смысл начинать: локальная модель
# отвечает десятками секунд, поэтому «остаток бюджета 3с» означает не попытку, а пустой
# промах. Нужен text_chat, чтобы он не гнал фолбэк на LM, когда время уже кончилось.
_LM_MIN_USEFUL_SEC = int(os.getenv("LM_MIN_USEFUL_SEC", "15"))

# ── АВТОМАТ OmniRouter (circuit breaker) ─────────────────────────────────────────
# Замер 09.10 (logs/run_20261009_161401.log): роутер НЕ отказывает по connect — он
# принимает соединение и молчит, поэтому каждый удар жует OMNI_READ_TIMEOUT=300с
# внутри `_read_status`. Нога гонки умножает это на RACE_OMNI_COMBOS × RACE_OMNI_ATTEMPTS,
# и сообщение висит 750с, а лок LM в это время свободен (`лок LM: - держит 0.0с`) —
# то есть узкое место не зрение, а ожидание мёртвого роутера. Автомат после
# OMNI_BREAK_AFTER подряд отказов перестаёт отправлять запросы на OMNI_BREAK_SEC:
# текст сразу идёт на LM Studio (тот же фолбэк, что и был, только без платы таймаутами).
_omni_meta_lock = threading.Lock()
_omni_fail_streak = 0
_omni_open_until = 0.0          # time.monotonic(), до которого роутер считается мёртвым
# Миг ИМЕННО этого открытия: нужно, чтобы отличить честный успех пробы оживления от ответа,
# который долетел от запроса, ушедшего ДО открытия автомата (такой успех не имеет права его
# закрывать, иначе качели «открылся — тут же захлопнулся» возвращаются).
# 🔴 ЧАСЫ — perf_counter, а НЕ monotonic: на этом Windows у monotonic шаг 15.6мс, и зонд
# 13.10 дал started == _omni_opened_at == 204518.609 — запрос и открытие попали в один тик,
# «просроченный» успех перестал быть просроченным и снова захлопнул автомат.
_omni_opened_at = 0.0
_omni_last_reason = ""
# Сколько раз подряд автомат открывался БЕЗ единого успешного ответа. По нему растёт
# окно (см. omni_break): замер 13.10 (logs/run_20261013_123750) — окно 300с короче, чем
# стоит обнаружить смерть роутера (OMNI_BREAK_AFTER × OMNI_READ_TIMEOUT), поэтому прогон
# качелями платил «600с боли — 300с тишины» и накрутил подряд 7-8 отказов.
_omni_break_level = 0

# Длина ПОСЛЕДНЕГО открытого окна, сек. Нужна `_omni_mid_probe_grant`, чтобы считать ритм
# зонда ПОЛОВИНОЙ окна: при фиксированном `OMNI_MID_PROBE_SEC=300` и базовом окне 300с зонд
# попадал ровно на МОМЕНТ его закрытия (замер 13.10, logs/run_20261013_160033:
# `omni_midwindow_probes` = 0 за весь прогон при двух открытых окнах и девяти отказах
# гейта), то есть польза была только у эскалированных окон.
_omni_break_window_sec = 0.0

# Сколько ответов подряд пришли УСПЕШНЫМИ, но МЕДЛЕННЫМИ (дольше OMNI_SLOW_SEC). Замер
# 13.10 (logs/run_20261013_134936): роутер не молчал, а ОТВЕЧАЛ по 72–190с на крошечном
# промпте; успех всегда звал omni_reset(), поэтому автомат не открывался НИ РАЗУ — в
# журнале «Omni жив (отказов подряд 0)», лок LM свободен, а два сообщения не закрываются
# шесть минут. Тихоходный роутер для нас равносилен мёртвому: LM-нога гонки даёт ответ
# за 24–53с. Поэтому медленный успех тоже считается в отказ.
_omni_slow_streak = 0

# Миг последнего дешёвого зонда ПОСРЕДИ открытого окна (см. `_omni_mid_probe_grant`).
# 0.0 = зонд ещё не брался, поэтому первое же обращение после открытия окна его получит.
_omni_mid_probe_at = 0.0

# Кем РЕАЛЬНО снят последний текстовый ответ этой нити: 'omni' или 'lm'. Нужен потому,
# что _backend_sig() строится из config и не знает про фолбэк: без этой отметки ответ
# локальной модели (а она на тексте галлюцинирует) оседал в кэше с подписью «omni» и
# переиспользовался при живом роутере — то есть перепрогон ничего не перепрогонял.
_text_used = threading.local()
# Накопленный по Нити признак: хоть один текстовый ответ этого сообщения снят локально.
# Нужен потому, что роутер может умереть посреди сообщения (агент ответил на Omni, а
# судья — уже на LM): по последнему вызову этого не увидеть.
_text_local = threading.local()


def _mark_used(backend):
    _text_used.val = backend
    if backend == "lm" and config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        _text_local.val = True


def reset_text_backends():
    """Нить берёт новое сообщение: сбрасываем накопленный признак деградации."""
    _text_local.val = False


def any_local_fallback():
    """True, если с начала этого сообщения хоть один текст сняла локальная модель."""
    return bool(getattr(_text_local, "val", False))


def note_local_fallback():
    """Явная отметка деградации: ответ снят ЛОКАЛЬНОЙ моделью только потому, что
    роутер был мёртв (гонка, например, теряет омни-ногу вовсе и остаётся одна LM).
    Нужна потому, что `_mark_used` живёт в нити, сделавшей удар, а решение о коммите
    принимает нить воркера — между ними thread-local не перетекает."""
    if config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        _text_local.val = True


def last_text_backend():
    """'omni' / 'lm' / None (в этой нити ещё не было текстового вызова)."""
    return getattr(_text_used, "val", None)


def text_was_local_fallback():
    """True, если последний текстовый ответ этой нити снят ЛОКАЛЬНОЙ моделью, хотя по
    конфигу текст должен был идти на OmniRouter. Это деградация, а не равноценная замена:
    зрительная qwen3.6 на тексте галлюцинирует, поэтому вызывающий код обязан отличить
    такое (раздельный кэш, список на перепрогон)."""
    return (config.TEXT_BACKEND == "omni" and bool(config.OMNI_KEY)
            and last_text_backend() == "lm")


def omni_dead():
    """True, если автомат открыт: текстовый удар в роутер сейчас НЕ отправляется."""
    return omni_breaker_state()["open"]


def omni_breaker_state():
    """{open, seconds_left, fail_streak, slow_streak, reason} — для диагностики
    производства и тестов. slow_streak — подряд ответов, пришедших, но дольше
    OMNI_SLOW_SEC: роутер формально жив, и именно эта строка объясняет владельцу,
    почему при «Omni жив» ничего не едет."""
    with _omni_meta_lock:
        left = max(0.0, _omni_open_until - time.monotonic())
        return {"open": left > 0.0, "seconds_left": round(left, 1),
                "fail_streak": _omni_fail_streak, "slow_streak": _omni_slow_streak,
                "reason": _omni_last_reason}


def omni_break(reason, seconds=None, stale=False):
    """Открыть автомат. Делается сам после OMNI_BREAK_AFTER подряд отказов ИЛИ
    досрочно pre-flight пробой (pipeline.py), которая знает про мёртвый роутер ещё
    до первого сообщения. Без явного `seconds` окно ЭСКАЛИРУЕТСЯ (×2 на каждое
    повторное открытие, потолок OMNI_BREAK_MAX_SEC): замер 13.10 показал, что фикси-
    рованное окно короче цены обнаружения смерти, и прогон платил таймаутами снова и
    снова. Возвращает True, если открылся (до этого был закрыт).

    `stale=True` — отказ ДОЛЕТЕЛ от запроса, который ушёл ещё до прошлого открытия
    (замер 13.10, logs/run_20261013_160033): такие удары жили с полным
    `OMNI_READ_TIMEOUT=300` и прибывают через пять минут после того, как мы уже
    проверили роутер короткой пробой. Эскалация значит «ПРОВЕРКА роутера снова
    провалилась, значит платим вдвое больше», а здесь новой проверки не было —
    окно повторяется на том же уровне, а решает его судьбу дешёвый зонд."""
    global _omni_open_until, _omni_opened_at, _omni_fail_streak, _omni_last_reason
    global _omni_break_level, _omni_mid_probe_at, _omni_break_window_sec
    with _omni_meta_lock:
        now = time.monotonic()
        was_open = _omni_open_until > now
        # Не int(): тестовые и аварийные окна бывают короче секунды, а округление вниз
        # превращало «открыть на 0.2с» в «открыть на 0с» — автомат сразу закрыт, и гейт
        # никогда не срабатывает.
        if seconds is None:
            # Долетевший (просроченный) отказ НЕ поднимает ступень: повторить прошлое
            # окно, а не удвоить его.
            lvl = max(_omni_break_level - 1, 0) if stale else _omni_break_level
            secs = float(min(config.OMNI_BREAK_SEC * (2 ** lvl),
                             max(config.OMNI_BREAK_SEC, config.OMNI_BREAK_MAX_SEC)))
        else:
            secs = float(seconds)
        _omni_last_reason = reason or ""
        _omni_fail_streak = max(_omni_fail_streak, config.OMNI_BREAK_AFTER)
        if was_open:
            # 🔴 УЖЕ ОТКРЫТОЕ ОКНО НЕ ПРОДЛЕВАЕМ И НЕ ЭСКАЛИРУЕМ (замер 13.10,
            # logs/run_20261013_143641): пока автомат был закрыт, в роутер уже летело
            # несколько ударов (нога гонки, облигации, судья), и все они прибывают как
            # отказы СПУСТЯ рука об руку после открытия. Старая схема на каждом из них
            # брала `max(_omni_open_until, now + secs)` и поднимала уровень, поэтому
            # эскалация прыгала 300с → 600с → 1200с за пару минут БЕЗ новой проверки
            # роутера, и прогон сам себя загонял в потолок OMNI_BREAK_MAX_SEC. Эскалация
            # значит «КАЖДОЕ НОВОЕ открытие стоит вдвое дороже», а не «каждый долетевший
            # отказ».
            return False
        if seconds is None and not stale:
            _omni_break_level += 1
        # perf_counter (см. комментарий у переменной): monotonic с шагом 15.6мс делает
        # «запрос ушёл в тот же миг, что и открытие» неразличимым.
        _omni_opened_at = time.perf_counter()
        _omni_open_until = now + secs
        _omni_break_window_sec = secs
        # 🔴 ОТКРЫВАЯСЯ, МЫ ТОЛЬКО ЧТО УБЕДИЛИСЬ, ЧТО РОУТЕР МЁРТВ (N отказов подряд или
        # проба pre-flight) — значит второй удар в ту же секунду это та же проверка, за
        # которую платят `OMNI_PROBE_TIMEOUT`. Зонд разрешается через `OMNI_MID_PROBE_SEC`
        # от МИГА открытия, а не немедленно.
        _omni_mid_probe_at = now
    if not was_open:
        metrics.inc("omni_breaker_opens")
        if stale:
            metrics.inc("omni_breaker_stale_reopens")
        print(f"      [omni] 🔌 автомат ОТКРЫТ на {secs:g}с"
              + (" (долетевший отказ СТАРОГО запроса — БЕЗ эскалации, роутер с момента "
                 "прошлой проверки заново НЕ проверялся)" if stale else "")
              + f": {reason} — текст идёт минуя "
              f"OmniRouter, сразу на LM Studio. Починка: поднять роутер "
              f"{config.OMNI_BASE} / проверить OMNI_KEY; после починки перепрогнать "
              f"затронутые сообщения, потому что LM-модель на тексте даёт "
              f"правдоподобные галлюцинации (AGENTS.md)", flush=True)
    return not was_open


def omni_reset():
    """Закрыть автомат: роутер снова отвечает. Окно открывается, поэтому следующий
    запрос после OMNI_BREAK_SEC идёт по-настоящему — и закрывает автомат сам.
    С успехом обнуляется и эскалация окна: живому роутеру не положено платить
    пятнадцатиминутным простоем из-за вчерашней аварии."""
    global _omni_fail_streak, _omni_open_until, _omni_opened_at, _omni_break_level
    global _omni_slow_streak, _omni_mid_probe_at, _omni_break_window_sec
    with _omni_meta_lock:
        was = _omni_open_until > 0.0 or _omni_fail_streak > 0
        _omni_fail_streak = 0
        _omni_open_until = 0.0
        _omni_opened_at = 0.0
        _omni_break_level = 0
        _omni_slow_streak = 0
        _omni_mid_probe_at = 0.0
        _omni_break_window_sec = 0.0
    if was:
        print("      [omni] 🔌 автомат ЗАКРЫТ: OmniRouter ожил, текст снова на нём",
              flush=True)
    return was


def _omni_stale_success(started):
    """True, если ответ пришёл, но запрос УШЁЛ до открытия автомата.

    Такой успех ничего не говорит о ТЕКУЩЕМ состоянии роутера и не имеет права закрывать
    окно: иначе качели возвращаются — тихоход открыл автомат, а старый in-flight ответ
    (их во время прогона несколько: нога гонки, облигации, судья) тут же его захлопывает.
    Замер 13.10: через 34с после «автомат ОТКРЫТ на 300с» сердцебиение снова печатало
    «Omni жив (отказов подряд 0)» ровно потому, что долетел быстрый ответ прошлой ноги.
    `started` и `_omni_opened_at` — оба из perf_counter (у monotonic на этом Windows шаг
    15.6мс, и развить «кто раньше» он не может)."""
    with _omni_meta_lock:
        return _omni_open_until > time.monotonic() and started < _omni_opened_at


def _omni_stale_evidence(started):
    """True, если ОТВЕТ/ОТКАЗ долетел от запроса, ушедшего до последнего открытия.

    В отличие от `_omni_stale_success`, окну НЕ обязательно быть открытым: замер 13.10
    (logs/run_20261013_160033) удар с полным `OMNI_READ_TIMEOUT=300` простучал в молчавший
    роутер с t≈330 и вернулся в тот миг, когда базовое окно уже истекло. Старая схема
    приняла это за НОВУЮ проверку и открыла окно вдвое больше (600с), хотя роутер с момента
    короткой пробой не проверялся ни разу. Просроченный отказ имеет право ПРОДЛИТЬ
    нездоровье роутера на то же окно, но не имеет права эскалировать."""
    with _omni_meta_lock:
        return bool(_omni_opened_at) and started < _omni_opened_at


def _omni_mid_probe_grant():
    """Разрешить ОДИН дешёвый зонд посреди открытого окна автомата.

    🔴 Зачем (замер 13.10, logs/run_20261013_150150): роутер лёг в 15:02, ожил к 15:19
    (`python temp/check_backends.py` дал честную пробу за 3.4с), но прогон этого НЕ видел:
    при открытом окне запрос не отправляется вовсе, а окно после эскалации было 1200с — то
    есть первая встреча с живым роутером состоялась бы в 15:41, двадцать минут всего текста
    через один `_lm_lock`. Дешёвый зонд стоит `OMNI_PROBE_TIMEOUT` и в
    `OMNI_MID_PROBE_SEC` раз короче окна, поэтому заплатить за него секунды выгоднее,
    чем гадать.

    Возвращает True не чаще одного раза на ритм: `OMNI_MID_PROBE_SEC`, но НЕ ДОЛЬШЕ
    половины текущего окна (иначе базовое окно 300с закрывалось, ни разу не проверившись,
    а следующий дорогой удар доставался прогону целиком). Метка ставится под тем же
    `_omni_meta_lock`, поэтому очередь из N нитей не превращается в N зондов. Ответивший
    зонд закрывает автомат сам — он начат ПОСЛЕ `_omni_opened_at`, значит не просрочен."""
    global _omni_mid_probe_at
    with _omni_meta_lock:
        now = time.monotonic()
        cadence = max(int(config.OMNI_MID_PROBE_SEC), 1)
        if _omni_break_window_sec > 0:
            # пол — цена самого зонда с запасом: гонять его чаще, чем он стоит, смысла нет
            cadence = min(cadence, max(2 * config.OMNI_PROBE_TIMEOUT,
                                       int(_omni_break_window_sec // 2)))
        if _omni_mid_probe_at and now - _omni_mid_probe_at < cadence:
            return False
        _omni_mid_probe_at = now
        return True


def _omni_failed(last_err, started=None):
    """Один исчерпанный вызов (все попытки мертвы): считаем подряд, при
    OMNI_BREAK_AFTER — открываем автомат. Причина сохраняется, чтобы её печатал
    и ватчдог, и text_chat.

    `started` — миг отправки того самого удара (perf_counter). Если он ушёл до
    последнего открытия автомата, отказ СТАРЫЙ: окно повторяется, но не эскалируется
    (см. `_omni_stale_evidence`)."""
    global _omni_last_reason, _omni_fail_streak
    with _omni_meta_lock:
        _omni_fail_streak += 1
        _omni_last_reason = last_err or ""
        streak = _omni_fail_streak
    stale = bool(started) and _omni_stale_evidence(started)
    if streak >= config.OMNI_BREAK_AFTER:
        omni_break(f"подряд {streak} отказов, последний: {last_err}", stale=stale)


def _omni_latency(dt, stale=False):
    """Учёт СКОРОСТИ успешного ответа. Возвращает True, если ответ медленный
    (дольше OMNI_SLOW_SEC).

    Замер 13.10: ответы приходили за 72–190с, автомат не открывался никогда, потому
    что любой успех звал omni_reset(). Теперь медленный успех копит свою серию, и после
    OMNI_BREAK_AFTER подряд текст так же уходит на LM Studio — с пометкой, что роутер НЕ
    мёртвый, а МЕДЛЕННЫЙ (чинить надо скорость, а не доступность). Быстрый ответ серию
    обнуляет: один выбросившийся вызов — не повод сливать весь прогон."""
    global _omni_slow_streak
    slow = dt > config.OMNI_SLOW_SEC
    with _omni_meta_lock:
        if slow:
            _omni_slow_streak += 1
            streak = _omni_slow_streak
        else:
            _omni_slow_streak = 0
            streak = 0
    if slow:
        metrics.inc("omni_slow_responses")
        print(f"      [omni] 🐢 медленный ответ: {dt:.1f}с (порог "
              f"{config.OMNI_SLOW_SEC}с), медленных подряд {streak} — роутер жив, но "
              "тихоход; дальше удар читается короче", flush=True)
        if streak >= config.OMNI_BREAK_AFTER:
            omni_break(f"роутер МЕДЛЕННЫЙ: подряд {streak} ответов дольше "
                       f"{config.OMNI_SLOW_SEC}с (последний {dt:.1f}с) — это не отказ, "
                       "а тихоход; локальная LM-нога отвечает быстрее", stale=stale)
    return slow


def set_lm_wait_hooks(before, after):
    """before() вызывается перед блокирующим _lm_lock.acquire(), after() — после
    освобождения лока. Нужны, чтобы waiting на LM не съедал слот MAX_AGENTS.
    При try-lock успехе (LM свободен) хуки НЕ дёргаются — fast-path без churn."""
    global _before_lm_wait, _after_lm_wait
    _before_lm_wait = before
    _after_lm_wait = after


def _lm_set_owner(name):
    global _lm_owner, _lm_since
    with _lm_meta_lock:
        _lm_owner = name
        _lm_since = time.monotonic()


def _lm_clear_owner():
    global _lm_owner, _lm_since
    with _lm_meta_lock:
        _lm_owner = None
        _lm_since = None


def lm_lock_state():
    """{locked, holder, held_sec, waiters} — чем отчитываются ватчдог и diagnostics
    производства. «Кто держит и сколько уже» отвечает на 90% вопросов про зависание."""
    with _lm_meta_lock:
        holder, since, waiters = _lm_owner, _lm_since, _lm_waiters
    held = (time.monotonic() - since) if (holder and since) else 0.0
    return {"locked": bool(holder), "holder": holder or "-",
            "held_sec": round(held, 1), "waiters": waiters}


def _lm_lock_acquire(timeout=None):
    """Взять лок LM с ПРОСРОЧКОЙ. В очереди к молчаливо висящему серверу нельзя
    стоять вечно: лучше умереть с внятной причиной, чем не писать ни строки три часа
    (замер 09.10: attach_thread.join() = 2859.5с, тишина в журнале до самого конца)."""
    global _lm_waiters
    timeout = config.LM_QUEUE_TIMEOUT if timeout is None else timeout
    with _lm_meta_lock:
        _lm_waiters += 1
    try:
        if timeout and timeout > 0:
            return _lm_lock.acquire(timeout=timeout)
        return _lm_lock.acquire()
    finally:
        with _lm_meta_lock:
            _lm_waiters -= 1


def _choice_message(data):
    msg = (data.get("choices") or [{}])[0].get("message", {})
    return msg.get("content") or msg.get("reasoning_content") or ""


def llm_chat(content, max_tokens=2000, temperature=0.1, model=None, budget=None,
             reasoning_effort=None):
    """POST /v1/chat/completions на LM Studio. По умолчанию ОДНА модель
    (MODEL_PRIMARY — вижен). `model` — явный id для текстовой ноги гонки
    (RACE_MODEL_LM, напр. non-CoT phi-3): зрение не трогает, сериализация та же.
    content — str или list (мультимодально: текст + image_url).
    Вызовы сериализуются глобальным локом: параллельного удара по LM нет, но ЛОК
    берётся на ОДНУ ПОПЫТКУ — пауза между попытками проходит с выпущенным локом
    (см. `_lm_slot`). `budget` — НАСТЕННЫЙ бюджет вызова в секундах: если он короче
    LM_TOTAL_BUDGET, это «столько времени осталось у вызывающей фазы» (судья, гонка),
    и держать лок дольше этого срока смысла нет.
    `reasoning_effort=None` — решает по типу контента (замер 21.10): строковый промпт
    (текст) получает config.LM_REASONING_EFFORT, потому что с thinking qwen3.6 не доживает
    до заполненных строк формата и обрывается по токенам; мультимодальный список (зрение)
    остаётся как было — размышление картинкам не вредит, а рычаг нужен общий."""
    if reasoning_effort is None:
        reasoning_effort = config.LM_REASONING_EFFORT if isinstance(content, str) else ""
    return _llm_chat_locked(content, max_tokens=max_tokens, temperature=temperature,
                            model=model, budget=budget, reasoning_effort=reasoning_effort)


class LMQueueTimeout(TimeoutError):
    """Очередь за `_lm_lock` не дождалась освобождения за LM_QUEUE_TIMEOUT.
    Это НЕ «ещё одна неудачная попытка модели»: повторный заход только удлинит
    ожидание чужого лока, поэтому наружу он поднимается сразу, а не после ретрая."""


@contextmanager
def _lm_slot(thread_name):
    """Один заход в глобальный лок LM Studio (быстро: лок свободен — работаем не
    отпуская слот активного агента; медленно: отдаём слот, ждём лок не дольше
    LM_QUEUE_TIMEOUT, потом забираем слот обратно).

    🔴 ЛОК БЕРЁТСЯ НА ОДНУ ПОПЫТКУ, А НЕ НА ВСЮ СЕРИЮ РЕТРАЯ (замер 13.10,
    logs/run_20261013_170545): `_llm_chat_locked` спал паузы ретрая (20с, затем 40с),
    НЕ выпуская лок, и сердцебиение показывало «лок LM: agent1 держит 32.4с → 62.4с →
    92.4с» при попытках по 1.4с — то есть вся очередь зрения и чужие текстовые ноги
    стояли за нитью, которая просто спала. Теперь на время паузы лок свободен, а
    сериализация самого HTTP-удара не меняется: параллельного запроса в LM нет."""
    if _lm_lock.acquire(blocking=False):
        _lm_set_owner(thread_name)
        t_hold = time.perf_counter()
        try:
            yield
        finally:
            dt = time.perf_counter() - t_hold
            _lm_clear_owner()
            _lm_lock.release()
            print(f"      [llm] ← {thread_name} освободил лок (держал {dt:.1f}с)", flush=True)
        return
    # Лок занят — отдаём рабочий слот и встаём в очередь (с просрочкой, а не вечно).
    st = lm_lock_state()
    print(f"      [llm] {thread_name} ждёт _lm_lock (занят: {st['holder']}, держит "
          f"{st['held_sec']:.1f}с, передо мной в очереди {st['waiters']}) ...", flush=True)
    if _before_lm_wait is not None:
        _before_lm_wait()
    try:
        t_wait = time.perf_counter()
        if not _lm_lock_acquire():
            st = lm_lock_state()
            metrics.inc("lm_queue_timeouts")
            raise LMQueueTimeout(
                f"LM_QUEUE_TIMEOUT={config.LM_QUEUE_TIMEOUT}с: лок LM Studio не освободился "
                f"(держит {st['holder']} уже {st['held_sec']:.1f}с, в очереди {st['waiters']}). "
                "Лечится: LM_TOTAL_BUDGET/LM_READ_TIMEOUT (держатель не должен сидеть в локе "
                "вечно) либо перезапуск LM Studio — см. AGENTS.md, раздел про LM")
        dt_wait = time.perf_counter() - t_wait
        print(f"      [llm] {thread_name} получил лок после ожидания {dt_wait:.1f}с", flush=True)
        _lm_set_owner(thread_name)
        # 🔴 ВРЕМЯ УДЕРЖАНИЯ ЛОКА ОТСЧИТЫВАЕМ ОТ МОМЕНТА ВЗЯТИЯ, А НЕ ОТ ВХОДА В ФУНКЦИЮ
        # (замер 13.10, logs/run_20261013_174114): раньше `dt_hold = now - t_wait`, а
        # `t_wait` ставился ДО блокирующего acquire, поэтому строка «освободил лок (держал
        # 48.1с)» на деле складывала чужое удержание+наше ожидание (31.7с) с нашим ударом
        # (16.3с). Оператор по этой цифре решает, кто СИДИТ в локе, — завышать её за счёт
        # очереди значит прятать настоящего виновника за спиной ожидальщика.
        t_hold = time.perf_counter()
        try:
            yield
        finally:
            dt_hold = time.perf_counter() - t_hold
            _lm_clear_owner()
            _lm_lock.release()
            print(f"      [llm] ← {thread_name} освободил лок (держал {dt_hold:.1f}с, ждал в очереди {dt_wait:.1f}с)", flush=True)
    finally:
        if _after_lm_wait is not None:
            _after_lm_wait()


def _lm_pause(last_err, attempt):
    """Пауза перед повторным ударом в LM. Растёт с номером попытки; на ошибках вида
    «сервер грузит модель» (load/abort/startup/terminated/500) берёт более длинный
    LM_RELOAD_PAUSE: тяжёлую 35B LM Studio поднимает с диска 20–40 с, короткая пауза
    возвращает запрос в полуготовый сервер и попытка сгорает впустую. Сюда же
    относится «просрочка бюджета» и `Read timed out` — сервер явно перегружен."""
    reloadish = bool(re.search(
        r"load|abort|startup|terminated|internal server|protocol|connection|50[0234]"
        r"|tim?ed out|timeout|бюджет|overload",
        (last_err or ""), re.I))
    step = config.LM_RELOAD_PAUSE if reloadish else config.LM_RETRY_PAUSE
    return min(step * (attempt + 1), 90)


def _lm_request(payload, deadline=None, thread_name=""):
    """Один удар в LM Studio, чтение ПОТОКОМ.

    🔴 Именно потоком: `timeout` у requests сторожит только ПАУЗУ МЕЖДУ БАЙТАМИ, а не
    время ответа, поэтому модель, которая «думает» 40 минут, для него абсолютно
    легальна, а `_lm_lock` всё это время занят (замер 09.10: photo_6 держал лок
    2519.2с, и все остальные вложения стояли в очереди за ним). `deadline`
    (time.monotonic) — общий бюджет ответа: за него рвём соединение и поднимаем
    обычную ошибку, которую ловит ретрай.

    Возвращает (текст, usage). Сервер без поддержки stream отдаёт обычный JSON —
    распознаём по Content-Type и парсим целиком, поведение старое."""
    body = dict(payload)
    body["stream"] = True
    t_start = time.perf_counter()
    read_to = float(config.LM_READ_TIMEOUT)
    if deadline is not None:
        read_to = max(5.0, min(read_to, deadline - time.monotonic()))
    with requests.post(config.LM_URL, json=body,
                       timeout=(config.LM_CONNECT_TIMEOUT, read_to),
                       stream=True) as r:
        if r.status_code != 200:
            # тело ответа говорит полезнее кода: ООМ/перезагрузка модели/битый payload
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "event-stream" not in ctype:
            data = json.loads(r.content.decode("utf-8", "replace") or "{}")
            return _choice_message(data), (data.get("usage") or {})
        parts = []
        think = []
        usage = {}
        last_beat = t_start
        for raw in r.iter_lines():
            now = time.perf_counter()
            if deadline is not None and now > deadline:
                metrics.inc("lm_budget_timeouts")
                raise TimeoutError(
                    f"LM_TOTAL_BUDGET={config.LM_TOTAL_BUDGET}с: ответ оборван на "
                    f"{now - t_start:.0f}с, принято {sum(len(p) for p in parts) + sum(len(p) for p in think)} зн. "
                    f"(модель {body.get('model')} думает дольше бюджета — см. AGENTS.md)")
            if now - last_beat >= _LM_HEARTBEAT_SEC:
                last_beat = now
                print(f"      [llm] ♥ {thread_name} LM строчит: "
                      f"{sum(len(p) for p in parts) + sum(len(p) for p in think)} зн. "
                      f"за {now - t_start:.0f}с ...",
                      flush=True)
            if not raw:
                continue
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            chunk_txt = line[5:].strip()
            if chunk_txt == "[DONE]":
                break
            try:
                chunk = json.loads(chunk_txt)
            except ValueError:
                continue
            if chunk.get("usage"):
                usage = chunk["usage"]
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            # 🔴 content и reasoning_content копятся РАЗДЕЛЬНО: ответ = content, а
            # размышление — только если content пустой вовсе. Иначе стрим склеивал бы
            # «ход мыслей» с ответом, чего старый не-стрим (_choice_message) не делал
            # (проверено живым прогоном temp/probe_lm_stream.py на qwen3.6).
            piece = delta.get("content") or choice.get("text") or ""
            if piece:
                parts.append(piece)
                continue
            piece = delta.get("reasoning_content") or ""
            if piece:
                think.append(piece)
        return "".join(parts) or "".join(think), usage


def _llm_chat_locked(content, max_tokens, temperature, model=None, budget=None,
                     reasoning_effort=None):
    """Серия попыток LM Studio. Имя сохранено (в него смотрят тесты и журнал), но
    лок больше НЕ держится на всю серию: `_lm_slot` берётся на каждую попытку, а
    пауза ретрая спит с выпущенным локом."""
    global _lm_last_model
    last_err = None
    metrics.inc("lm_calls_attempted")
    total = max(1, config.LM_ATTEMPTS)
    thread_name = threading.current_thread().name
    t_call = time.perf_counter()
    # 🔴 ОБЩИЙ БЮДЖЕТ НА ВСЁ _llm_chat_locked (все попытки вместе), а не на попытку:
    # лок LM глобальный, и три по 900с подряд = 45 минут простоя всего зрения.
    # Явный `budget` (судья, гонка) всегда КОРОЧЕ: брать на локальную модель больше, чем
    # осталось у вызывающей фазы, значит держать лок после того, как ответ уже не нужен.
    if budget is None:
        budget = config.LM_TOTAL_BUDGET
    else:
        budget = float(budget)
        if config.LM_TOTAL_BUDGET:
            budget = min(budget, float(config.LM_TOTAL_BUDGET))
    # 🔴 ЧЕЙ это бюджет — строка обязана говорить это сама (замер 13.10, тот же прогон):
    # оператор по одной строке решает, что лечить — зрение (LM_TOTAL_BUDGET) или короткую
    # фазу (судья/гонка, чей настенный бюджет оборвал удары). Раньше разные места обрыва
    # формулировали причину по-своему, и ветка с паузой печатала просто
    # «пауза 0с больше остатка бюджета -1с» — ни имени бюджета, ни его владельца.
    whence = (f"LM_TOTAL_BUDGET={budget:g}с"
              if float(budget) == float(config.LM_TOTAL_BUDGET or 0)
              else f"бюджет вызывающей фазы {budget:g}с "
                   f"(LM_TOTAL_BUDGET={config.LM_TOTAL_BUDGET}с)")
    # Одна модель, N попыток с растущей паузой (LM Studio перегружает модель после
    # большого vision-payload — ранний ретрай приходит в тот же 500).
    for attempt in range(total):
        model = model or config.MODEL_PRIMARY
        # 🔴 СМЕНА МОДЕЛИ НА LM STUDIO НЕ ИМЕЕТ ПРАВА БЫТЬ НЕМЫМ (замер 13.10,
        # logs/run_20261013_162933): текстовая нога гонки зовёт RACE_MODEL_LM (phi-3-mini),
        # а фолбэк судьи — MODEL_PRIMARY (qwen3.6, 20+ ГБ). LM Studio при этом выгружает
        # одну модель и читает другую с диска, и первая попытка после разворота ответила
        # HTTP 400 «Failed to load model … Engine protocol startup was aborted». Без строки
        # это выглядит как поломка промпта, а не как цена второй модели на одном сервере.
        with _lm_meta_lock:
            prev_model = _lm_last_model
            switched = bool(prev_model) and prev_model != model
            _lm_last_model = model
        if switched:
            metrics.inc("lm_model_switches")
            print(f"      [llm] ⚠ LM Studio меняет модель: {prev_model} → {model}: сервер "
                  "выгружает одну модель и читает с диска другую, поэтому первая попытка "
                  "может ответить HTTP 400/500 — это не плохой промпт (AGENTS.md)", flush=True)
        deadline = None
        left = 0.0
        if budget and budget > 0:
            left = budget - (time.perf_counter() - t_call)
            if left <= 0:
                last_err = (f"исчерпан общий бюджет {whence} "
                            f"(попыток потрачено {attempt}/{total})")
                print(f"      [llm] ✗ {thread_name} {last_err}", flush=True)
                break
            deadline = time.monotonic() + left
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        # 🔴 TEXT = без размышления (см. config.LM_REASONING_EFFORT): без этой строки
        # текстовый удар на qwen3.6 уходит в reasoning_content и обрывается по токенам
        # до формата; с ней — 5.7с вместо 46с и чистый content.
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
            metrics.inc("lm_reasoning_effort_set")
        t_req = time.perf_counter()
        hint = f" (бюджет вызова осталось {left:.0f}с)" if deadline else ""
        if reasoning_effort:
            hint += f", reasoning={reasoning_effort}"
        print(f"      [llm] → {thread_name} попытка {attempt+1}/{total} ({model}) ...{hint}", flush=True)
        t_hit = t_req
        try:
            # 🔴 ЛОК НА ОДНУ ПОПЫТКУ: ниже `time.sleep(pause)` происходит уже СВОБОДНЫМ
            # локом — раньше паузы 20/40с горели внутри лока и блокировали зрение
            # (замер 13.10: «лок LM: agent1 держит 92.4с» при попытках по 1.4с).
            with _lm_slot(thread_name):
                t_hit = time.perf_counter()
                out, usage = _lm_request(payload, deadline, thread_name)
            dt = time.perf_counter() - t_hit
            metrics.inc("lm_seconds", round(dt))
            if out.strip():
                metrics.inc("lm_calls_ok")
                print(f"      [llm] ✓ {thread_name} попытка {attempt+1} за {dt:.1f}с: {len(out)} зн."
                      + (f" (токены {usage.get('prompt_tokens')}/{usage.get('completion_tokens')})"
                         if usage else ""), flush=True)
                return out
            last_err = "empty response"
            print(f"      [llm] ✗ {thread_name} попытка {attempt+1} за {dt:.1f}с: пустой ответ", flush=True)
        except LMQueueTimeout:
            # очередь за локом — это НЕ «ещё одна попытка модели»; наружу сразу
            raise
        except Exception as e:
            dt = time.perf_counter() - t_hit
            last_err = f"{type(e).__name__}: {e}"
            print(f"      [llm] ✗ {thread_name} попытка {attempt+1} за {dt:.1f}с: {last_err}", flush=True)
            # 🔴 САМОЛЕЧЕНИЕ «No models loaded» (замер 26.10, logs/run_20261026_124308):
            # LM Studio выгрузил модель из RAM, а потоковый удар на незагруженную модель
            # НЕ поднял её — все попытки ловили тот же HTTP 400, и прогон встал без единого
            # сигнала. Перед следующим ударом явно поднимаем модель не-стрим warm-up'ом
            # (`ensure_lm_loaded`), а не снова бьёмся потоком в пустую RAM. Лок сейчас
            # свободен (`_lm_slot` выпущен вместе с исключением), поэтому warm-up встанет
            # в общую очередь корректно.
            if "no models loaded" in (last_err or "").lower() and attempt + 1 < total:
                ensure_lm_loaded(model, thread_name=thread_name)
        metrics.inc("lm_errors")
        # после большого вижен-payload LM Studio часто перезагружает модель: секунды,
        # а не доли — без паузы все попытки приходят в один и тот же 500. После
        # последней попытки не спим — сразу выходим из цикла и поднимаем исключение.
        if attempt + 1 < total:
            pause = _lm_pause(last_err, attempt)
            if budget and budget > 0:
                left = budget - (time.perf_counter() - t_call)
                if left <= pause:
                    # спать дольше, чем осталось по бюджету, смысла нет: следующая
                    # попытка всё равно не успеет начаться
                    metrics.inc("lm_budget_timeouts")
                    last_err = (f"{last_err}; пауза {pause:.0f}с, а по {whence} "
                                f"осталось {left:.0f}с")
                    print(f"      [llm] ✗ {thread_name} {last_err}", flush=True)
                    break
            print(f"      [llm] {thread_name} пауза {pause:.0f}с перед попыткой {attempt+2}", flush=True)
            time.sleep(pause)
    raise RuntimeError(f"LM Studio недоступен: {last_err}")


def omni_chat(content, model=None, max_tokens=2000, temperature=0.1, attempts=None,
              disable_thinking=None, budget_sec=None):
    """POST /chat/completions на OmniRouter. content — str (текстовые задачи).
    🔴 ОДНА МОДЕЛЬ (OMNI_MODEL), попыток `attempts`, пауза между ними растёт:
    холодный роутер может думать минуту-две. После исчерпания попыток — raise,
    а `text_chat` перехватит и упадёт на LM Studio. OMNI_MODEL_ALT (
    `auto/best-reasoning`) убрана из цепочки: хуже на тексте, ест таймауты.

    `budget_sec` — настенный бюджет этого вызова в секундах (его задаёт тот, кто зовёт:
    судья, гонка). Замер 13.10 (logs/run_20261013_162933): сообщение 2912 простояло в фазе
    «судья» 668с, потому что потолок ПОПЫТОК время не ограничивает: одна попытка =
    OMNI_READ_TIMEOUT, а их несколько, и каждая дописывает сверху. Если бюджет кончился,
    удар НЕ отправляется, а таймаут оставшихся ударов урезается до остатка."""
    if not config.OMNI_KEY:
        raise RuntimeError("OMNI_KEY не задан (см. .env)")
    br = omni_breaker_state()
    mid_probe = False
    if br["open"]:
        # 🔴 ЗОНД ПОСРЕДИ ОТКРЫТОГО ОКНА (см. `_omni_mid_probe_grant`): молчащий роутер
        # мог подняться, а прогон об этом не узнает до конца окна — с эскалацией это
        # двадцать минут всего текста через один `_lm_lock`. Один удар на
        # `OMNI_PROBE_TIMEOUT` (fail_streak > 0, поэтому проба уже идёт одним ударом и
        # коротко) стоит секунд, а не минут.
        if _omni_mid_probe_grant():
            mid_probe = True
            metrics.inc("omni_midwindow_probes")
            print(f"      [omni] 🩺 зонд посреди открытого окна (ещё "
                  f"{br['seconds_left']:.0f}с): один удар на "
                  f"{config.OMNI_PROBE_TIMEOUT}с — ответит, автомат закрывается сейчас, "
                  "а не когда истечёт окно", flush=True)
        else:
            # Автомат открыт: не отправляем запрос вовсе. Прошлая схема («всё равно
            # стукнуться, авось повезло») и есть причина 750с на сообщение при свободном
            # LM: каждая попытка выжидает OMNI_READ_TIMEOUT в молчании.
            metrics.inc("omni_breaker_skips")
            raise RuntimeError(
                f"OmniRouter: автомат открыт ещё на {br['seconds_left']:.0f}с "
                f"(подряд {br['fail_streak']} отказов; причина: {br['reason']}) — запрос "
                "НЕ отправлялся, чтобы не платить OMNI_READ_TIMEOUT за мёртвый роутер; "
                "текст идёт на LM Studio")
    primary = model or config.OMNI_MODEL
    total = attempts or max(3, config.MAX_LM_ATTEMPTS)
    with _omni_meta_lock:
        probation = _omni_fail_streak > 0
        slow_streak = _omni_slow_streak
    # 🔴 ПРОБА ОЖИВЛЕНИЯ ДЕШЕВАЯ (замер 13.10): окно автомата истекло, и первый же запрос
    # после него — попытка оживления. Гнать её с полным OMNI_READ_TIMEOUT значит платить
    # 300с за роутер, который уже несколько раз подряд смолчал: проба идёт с
    # OMNI_PROBE_TIMEOUT и ровно ОДНИМ ударом (сетка комбо × попытки — не для неё).
    read_to = config.OMNI_PROBE_TIMEOUT if probation else config.OMNI_READ_TIMEOUT
    if not probation and slow_streak > 0:
        # 🔴 МЕДЛЕННЫЙ РОУТЕР НЕ ИМЕЕТ ПРАВА НА ПОЛНЫЙ ТАЙМАУТ (замер 13.10): про него уже
        # известно, что он тихоход, значит платить OMNI_READ_TIMEOUT=300с за ответ, который
        # и так не успевает выиграть гонку (LM-нога давала 24–53с), — тот же грабёж, что и
        # с мёртвым роутером. Дальше удар читается не дольше порога медленности.
        read_to = min(read_to, max(config.OMNI_SLOW_TIMEOUT_SEC,
                                   config.OMNI_PROBE_TIMEOUT))
    if probation:
        total = 1
    if disable_thinking is None:
        disable_thinking = config.OMNI_DISABLE_THINKING
    url = config.OMNI_BASE.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {config.OMNI_KEY}", "Content-Type": "application/json"}
    last_err = None
    # Миг отправки — по нему `_omni_stale_success` отличает честный успех пробы оживления
    # от ответа, который долетел от запроса, ушедшего до открытия автомата. perf_counter, а
    # не monotonic: у последнего на этом Windows шаг 15.6мс (замер 13.10: открытие и старт
    # запроса дали ОДИНАКОВОЕ значение, и просроченный успех перестал быть просроченным).
    started = time.perf_counter()
    metrics.inc("omni_calls_attempted")
    struck = 0                      # сколько ударов РЕАЛЬНО ушло в роутер
    for i in range(total):
        if budget_sec:
            # Осталось меньше нуля — значит время фазы вышло, а не роутер молчит:
            # новый удар это уже не проверка роутера, а просто трата времени прогона.
            left = budget_sec - (time.perf_counter() - started)
            if left <= 0:
                metrics.inc("omni_budget_aborts")
                last_err = (f"{last_err or 'нет ответа'}; бюджет вызова {budget_sec:g}с "
                            f"исчерпан (ударов сделано {struck}/{total})")
                print(f"      [omni] ⏳ {last_err}", flush=True)
                break
            # читальный таймаут этого удара не может быть больше остатка бюджета
            read_to = min(read_to, max(5.0, left))
        use_model = primary
        payload = {
            "model": use_model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        # reasoning-моделям thinking нужен, остальным — тормозит и пачкает ответ
        if disable_thinking and "reasoning" not in use_model:
            payload["thinking"] = {"type": "disabled"}
        t0 = time.perf_counter()
        try:
            struck += 1
            r = requests.post(url, headers=headers, json=payload,
                              timeout=(config.OMNI_CONNECT_TIMEOUT, read_to))
            if r.status_code != 200:
                # тело ответа роутера и есть настоящая причина (503/квота/нет апстрима)
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:500]}")
            data = r.json()
            out = _choice_message(data)
            dt = time.perf_counter() - t0
            if out.strip():
                metrics.inc("omni_calls_ok")
                metrics.inc("omni_seconds", round(dt))
                metrics.inc("omni_cold_calls", 1 if dt > 60 else 0)
                usage = data.get("usage") or {}
                metrics.inc("omni_prompt_tokens", usage.get("prompt_tokens") or 0)
                metrics.inc("omni_completion_tokens", usage.get("completion_tokens") or 0)
                # 🔴 СКОРОСТЬ — ЧАСТЬ ЗДОРОВЬЯ (замер 13.10): раньше сюда приезжал любой
                # непустой ответ, включая тот, который роутер думал 190с, и omni_reset()
                # обнулял счётчик — автомат при тихоходе не открывался никогда. Медленный
                # успех серию НЕ сбрасывает и может открыть автомат сам.
                if not _omni_latency(dt, stale=_omni_stale_evidence(started)):
                    if _omni_stale_success(started):
                        # Ответ снят роутером, который был жив в момент отправки, — окном
                        # он не проверялся. Автомат остаётся открытым до конца окна.
                        metrics.inc("omni_stale_success_kept_open")
                        print(f"      [omni] ответ {dt:.1f}с долетел, но запрос ушёл ДО "
                              "открытия автомата — автомат НЕ закрываем, окно дослуживает "
                              "(иначе старый in-flight ответ захлопнул бы его мгновенно)",
                              flush=True)
                    else:
                        if mid_probe:
                            metrics.inc("omni_midwindow_probe_ok")
                            print("      [omni] 🩺 зонд ответил: роутер жив, автомат "
                                  "закрываем не дожидаясь конца окна", flush=True)
                        omni_reset()
                return out
            last_err = "empty response"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        metrics.inc("omni_errors")
        if i + 1 < total:
            pause = min(3 * (i + 1), 20)
            if budget_sec:
                # спать дольше, чем осталось по бюджету, бессмысленно: попытка не успеет
                # начаться, а время фазы будет съедено
                left = budget_sec - (time.perf_counter() - started)
                if left <= pause:
                    metrics.inc("omni_budget_aborts")
                    last_err = (f"{last_err}; пауза {pause:.0f}с, а по бюджету вызова "
                                f"{budget_sec:g}с осталось {left:.0f}с (ударов сделано "
                                f"{struck}/{total})")
                    print(f"      [omni] ⏳ {last_err}", flush=True)
                    break
            time.sleep(pause)
    if struck:
        _omni_failed(last_err, started=started)
    else:
        # Ни одного удара не ушло (бюджет кончился до попытки) — значит роутер сейчас
        # НИКТО не проверял, и открывать за это автомат нельзя: он откроется по причине,
        # которой не было. Счётчик есть, streak остаётся прежним.
        metrics.inc("omni_budget_aborts_before_call")
    raise RuntimeError(f"OmniRouter недоступен: {last_err}")


def text_chat(content, max_tokens=2000, temperature=0.1, model=None, attempts=2,
              disable_thinking=None, budget_sec=None):
    """Текстовая задача (агент/судья): сначала OmniRouter, при отказе — LM Studio.
    attempts — число попыток внутри роутера; валидность JSON перепроверяет вызывающий код.
    disable_thinking=None — как решит config.OMNI_DISABLE_THINKING; для судьи свой флаг config.JUDGE_DISABLE_THINKING (по умолчанию 1: быстрый режим, thinking отключён). У LM Studio свой рычаг (config.LM_REASONING_EFFORT) и он применяется внутри llm_chat автоматически к ТЕКСТОВЫМ (str) промптам.
    `budget_sec` — настенный бюджет ВСЕГО вызова (роутер + фолбэк на LM): попытки внутри
    укладываются в него, а если времени не осталось, фолбэк на локальную модель НЕ
    начинается вовсе — удар в LM стоит десятки секунд, и с остатком в 3с он гарантированно
    в никуда (замер 13.10: судья без бюджета жевал 668с)."""
    t_call = time.perf_counter()

    def _left():
        """Сколько секунд осталось по бюджету (None = бюджет не задавали)."""
        if not budget_sec:
            return None
        return budget_sec - (time.perf_counter() - t_call)

    if config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        left = _left()
        if left is not None and left <= 0:
            metrics.inc("text_budget_exhausted")
            raise RuntimeError(
                f"бюджет текстового вызова {budget_sec:g}с исчерпан ещё до OmniRouter — "
                "запрос не отправлялся")
        try:
            out = omni_chat(content, model=model, max_tokens=max_tokens,
                            temperature=temperature, attempts=attempts,
                            disable_thinking=disable_thinking, budget_sec=left)
            _mark_used("omni")
            return out
        except Exception as e:
            metrics.inc("omni_fallback_to_lm")
            left = _left()
            if left is not None and left < _LM_MIN_USEFUL_SEC:
                # Отметку о локальной модели НЕ ставим: локальная модель ничего не
                # ответила, врать в кэше и в журнале деградации незачем
                metrics.inc("text_budget_exhausted")
                raise RuntimeError(
                    f"бюджет текстового вызова {budget_sec:g}с исчерпан (OmniRouter не "
                    f"ответил: {e}); фолбэк на LM Studio отменён — остаток {left:.0f}с, "
                    f"а один удар в локальную модель стоит не меньше "
                    f"{_LM_MIN_USEFUL_SEC}с") from e
            # Ответ снят ЛОКАЛЬНОЙ моделью. Это не равноценная замена: зрительная
            # qwen3.6 на текстовом промпте выдаёт правдоподобные галлюцинации, и
            # вызывающий код обязан различить это (кэш, судья, перепрогон).
            _mark_used("lm")
            print(f"[omni] текст не прошёл ({e}), пробую LM Studio", flush=True)
    else:
        _mark_used("lm")
    return llm_chat(content, max_tokens=max_tokens, temperature=temperature,
                    budget=_left())


def extract_json(text):
    """Достаёт первый сбалансированный {...} из ответа модели (срезает ```json обёртки)."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start = text.find("{")
    if start == -1:
        raise ValueError("в ответе нет JSON")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:i + 1])
    raise ValueError("незакрытый JSON")


def _lm_base():
    """Корень сервера LM Studio (`http://host:port`) из LM_URL, отрезая путь
    `/v1/chat/completions`. Нужен для служебных эндпоинтов состояния/загрузки."""
    m = re.match(r"(https?://[^/]+)", config.LM_URL or "")
    return m.group(1) if m else (config.LM_URL or "").rstrip("/")


def lm_model_state(model=None):
    """Состояние модели в RAM через `GET /api/v0/models`: 'loaded' / 'not-loaded' /
    None (эндпоинт недоступен или модель не найдена).

    🔴 Именно состояние, а НЕ список из `/v1/models`: `ping()` считает ДОСТУПНЫЕ
    (скачанные) модели и возвращал 4 даже когда в RAM не было НИ ОДНОЙ — предпроверка
    печатала «OK, моделей=4», а каждый боевой запрос ловил «No models loaded»
    (замер 26.10). `/api/v0/models` отдаёт честный `state` каждой модели."""
    model = model or config.MODEL_PRIMARY
    try:
        r = requests.get(_lm_base() + "/api/v0/models", timeout=8)
        data = (r.json() or {}).get("data", [])
    except Exception:
        return None
    want = str(model).split("/")[-1].lower()
    for m in data:
        if str(m.get("id", "")).split("/")[-1].lower() == want:
            return m.get("state")
    return None


def ensure_lm_loaded(model=None, timeout=None, thread_name=""):
    """Гарантировать, что модель LM Studio ЗАГРУЖЕНА в RAM; при необходимости поднять
    её. Возвращает True, если модель загружена (или False — не удалось).

    🔴 Почему это вообще нужно (замер 26.10, logs/run_20261026_124308): LM Studio
    выгрузил модель из памяти, а каждый запрос парсера идёт `stream: true`. На
    незагруженную модель потоковый путь НЕ всегда запускает just-in-time загрузку:
    сервер отвечал HTTP 400 «No models loaded» и НЕ поднимал модель — десятки подряд
    отказов, прогон встал без единого сигнала.

    🔴 Стратегия — ДВЕ СТЕПЕНИ, от явного к запасному (запрос 27.10 «сам шлём
    запрос на загрузку»):
      1. Явный `POST /api/v1/models/load {"model": "<id>"}` — эндпоинт LM Studio,
         который именно грузит модель (виден в баннере «Supported endpoints» в
         server-logs). Требует ГОЛЫЙ id без publisher-префикса: `qwen/qwen3.6-35b-a3b`
         даёт 404 «not found in downloaded models», `qwen3.6-35b-a3b` — принимается
         (замер 26.10, temp/probe_lm_load_api*.py). Тело ответа — НЕ индикатор: при
         успехе эндпоинт молчит надолго (загрузка идёт внутри запроса), а на уже
         загруженную модель отвечает 500 — вердикт всегда берём из состояния RAM
         (`GET /api/v0/models → state`), не из кода ответа.
      2. Если явная загрузка не помогла (эндпоинта нет в этой версии / 404 / отказ) —
         проверенный живой запас (temp/probe_modelname.py): НЕ-стрим completion
         (`stream: false`), который сам триггерит JIT-загрузку.

    Оба удара идут ПОД ГЛОБАЛЬНЫМ `_lm_lock`: параллельного удара в LM нет (иначе 500),
    а опрос состояния — лёгкие GET, их можно снимать и с выпущенным локом."""
    model = model or config.MODEL_PRIMARY
    timeout = float(timeout or config.LM_LOAD_TIMEOUT)
    name = thread_name or threading.current_thread().name
    st = lm_model_state(model)
    if st == "loaded":
        return True
    metrics.inc("lm_ensure_loaded_calls")
    deadline = time.monotonic() + timeout
    # Эндпоинты load'а живут на ГОЛОМО id без publisher-префикса (qwen/... -> 404)
    bare = str(model).split("/")[-1]
    load_url = _lm_base() + "/api/v1/models/load"
    warm_payload = {
        "model": model,
        "messages": [{"role": "user", "content": "warmup"}],
        "max_tokens": 1,
        "temperature": 0.0,
        "stream": False,
    }
    if config.LM_REASONING_EFFORT:
        warm_payload["reasoning_effort"] = config.LM_REASONING_EFFORT
    # Берём лок ОДИН раз на обе степени: и load-запрос, и warm-up — настоящая работа
    # для сервера, параллельно с чужим ударом в LM их быть не должно.
    if _lm_lock_acquire(timeout=min(timeout, config.LM_QUEUE_TIMEOUT or timeout)):
        _lm_set_owner(name + "/load")
        try:
            # ── Степень 1: ЯВНЫЙ запрос на загрузку модели ──────────────────────
            print(f"      [llm] 🔧 {name}: модель '{model}' не в RAM (state={st}) — "
                  f"шлю запрос на загрузку: POST {load_url} (ждём до {timeout:.0f}с)",
                  flush=True)
            for cand in ([bare, model] if bare != model else [bare]):
                try:
                    r = requests.post(load_url, json={"model": cand},
                                      timeout=(config.LM_CONNECT_TIMEOUT,
                                               max(5.0, deadline - time.monotonic())))
                    metrics.inc("lm_load_api_ok" if r.status_code == 200 else "lm_load_api_http_err")
                    print(f"      [llm] 🔧 {name}: load('{cand}') -> HTTP {r.status_code}: "
                          f"{(r.text or '')[:160]}", flush=True)
                except Exception as e:
                    # Таймаут здесь ОЖИДАЕМ и НЕ означает отказа: сервер поднимает
                    # тяжёлую модель внутри этого же запроса 20–40с+. Вердикт — по
                    # состоянию RAM (короткий poll сразу после).
                    metrics.inc("lm_load_api_errors")
                    print(f"      [llm] 🔧 {name}: load('{cand}') не дождался ответа "
                          f"({type(e).__name__}) — проверяю RAM", flush=True)
                for _ in range(3):
                    # дешёвый опрос: загрузка могла стартовать асинхронно
                    if lm_model_state(model) == "loaded":
                        break
                    time.sleep(1)
                if lm_model_state(model) == "loaded":
                    metrics.inc("lm_ensure_loaded_ok")
                    metrics.inc("lm_load_api_loaded")
                    print(f"      [llm] ✓ {name}: модель '{model}' загружена явным "
                          "load-запросом", flush=True)
                    return True
                if time.monotonic() >= deadline:
                    break
            # ── Степень 2: запас — НЕ-стрим warm-up (проверен, триггерит JIT) ───
            left = deadline - time.monotonic()
            if left > 5:
                metrics.inc("lm_load_warmup_fallbacks")
                print(f"      [llm] 🔧 {name}: явная загрузка не подняла модель — "
                      f"пробую не-стрим warm-up (осталось {left:.0f}с)", flush=True)
                try:
                    r = requests.post(config.LM_URL, json=warm_payload,
                                      timeout=(config.LM_CONNECT_TIMEOUT, left))
                    if r.status_code == 200:
                        metrics.inc("lm_warmup_ok")
                    else:
                        metrics.inc("lm_warmup_http_err")
                        print(f"      [llm] 🔧 {name}: warm-up HTTP {r.status_code}: "
                              f"{(r.text or '')[:160]}", flush=True)
                except Exception as e:
                    # таймаут warm-up'а — ожидаем (см. степень 1), решать будет RAM
                    print(f"      [llm] 🔧 {name}: warm-up не дождался ответа "
                          f"({type(e).__name__}) — проверяю RAM", flush=True)
        finally:
            _lm_clear_owner()
            _lm_lock.release()
    # Эндпоинт состояния недоступен (старый LM Studio): верим явной загрузке —
    # 200 от load API или от warm-up и есть признак поднятой модели
    if lm_model_state(model) is None:
        metrics.inc("lm_ensure_loaded_ok")
        return True
    # Дожимаем: сервер поднимает модель и ПОСЛЕ обрыва transport (загрузка-то стартовала)
    while time.monotonic() < deadline:
        if lm_model_state(model) == "loaded":
            metrics.inc("lm_ensure_loaded_ok")
            print(f"      [llm] ✓ {name}: модель '{model}' загружена в RAM", flush=True)
            return True
        time.sleep(2)
    metrics.inc("lm_ensure_loaded_fail")
    print(f"      [llm] ✗ {name}: модель '{model}' НЕ поднялась за {timeout:.0f}с "
          f"(state={lm_model_state(model)}) — вероятно, не хватает RAM или сервер "
          "завис; перезапуск LM Studio (AGENTS.md)", flush=True)
    return False


def ping():
    """Число доступных моделей LM Studio или None, если сервер недоступен."""
    try:
        r = requests.get(config.LM_MODELS_URL, timeout=5)
        return len(r.json().get("data", []))
    except Exception:
        return None


def ping_omni():
    """True, если OmniRouter отвечает и ключ принимается (моделей там тысячи — считаем признак).
    🔴 ЭТО ВСЕГО ЛИШЬ СПИСОК МОДЕЛЕЙ: замер 13.10 дал ping_omni()==True при полностью
    молчащем /chat/completions. Для решения «гонять ли текст на роутер» пригодна только
    probe_omni_completion(), а здесь — лишь проверка ключа/доступности."""
    if not config.OMNI_KEY:
        return False
    try:
        r = requests.get(config.OMNI_BASE.rstrip("/") + "/models",
                         headers={"Authorization": f"Bearer {config.OMNI_KEY}"}, timeout=20)
        return r.ok
    except Exception:
        return False


def probe_omni_completion(text=None, timeout=None, model=None):
    """Дешёвая проба ИМЕННО completion'а: -> (ok: bool, причина: str).

    🔴 Зачем она нужна вместо ping_omni (замер 13.10, logs/run_20261013_123750):
    GET /models отвечал, pre-flight напечатал «OmniRouter ... OK» и автомат НЕ открыл,
    а POST /chat/completions на каждое сообщение молчал по OMNI_READ_TIMEOUT=300с —
    итог: 28 минут прогона, 1 коммит из 10 сообщений, 8 подряд отказов роутера.
    То есть «список моделей жив» не означает «текст будет работать». Проба короткая
    (OMNI_PROBE_TIMEOUT) и на минимальном ответе, поэтому честный вердикт стоит
    десятки секунд, а не пять минут. Ничего не бросает: проба не имеет права ронять
    предпроверку."""
    if not config.OMNI_KEY:
        return False, "OMNI_KEY не задан (см. .env)"
    read_to = int(timeout or config.OMNI_PROBE_TIMEOUT)
    payload = {
        "model": model or config.OMNI_MODEL,
        "messages": [{"role": "user", "content": text or "Скажи ровно: ОК"}],
        "max_tokens": 8,
        "temperature": 0.0,
    }
    if config.OMNI_DISABLE_THINKING and "reasoning" not in payload["model"]:
        payload["thinking"] = {"type": "disabled"}
    url = config.OMNI_BASE.rstrip("/") + "/chat/completions"
    t0 = time.perf_counter()
    try:
        r = requests.post(url, headers={"Authorization": f"Bearer {config.OMNI_KEY}",
                                       "Content-Type": "application/json"},
                          json=payload, timeout=(config.OMNI_CONNECT_TIMEOUT, read_to))
    except Exception as e:
        dt = time.perf_counter() - t0
        reason = f"{type(e).__name__}: {e}"
        metrics.inc("omni_probe_failures")
        metrics.inc("omni_probe_seconds", round(dt))
        return False, reason
    if not r.ok:
        metrics.inc("omni_probe_failures")
        return False, f"HTTP {r.status_code}: {(r.text or '')[:300]}"
    try:
        out = _choice_message(r.json())
    except Exception as e:
        metrics.inc("omni_probe_failures")
        return False, f"ответ не разбирается: {type(e).__name__}: {e}"
    dt = time.perf_counter() - t0
    metrics.inc("omni_probe_seconds", round(dt))
    if not out.strip():
        metrics.inc("omni_probe_failures")
        return False, "пустой ответ completion'а"
    # 🔴 МЕДЛЕННЫЙ ПРОБНИК — ТОЖЕ НЕГОДЯЩИЙСЯ (замер 13.10): 8 токенов за полминуты
    # означают, что настоящему промпту (сотни токенов) будет цена в OMNI_READ_TIMEOUT.
    # Открытие автомата по одному медленному пробнику делает вызывающий код
    # (pre-flight в pipeline.py), потому что пробник на запуске один и серия из
    # OMNI_BREAK_AFTER медленных ответов ещё не накоплена.
    if dt > config.OMNI_SLOW_SEC:
        metrics.inc("omni_probe_failures")
        metrics.inc("omni_slow_responses")
        return False, (f"ответ за {dt:.1f}с — МЕДЛЕННЫЙ (порог "
                       f"{config.OMNI_SLOW_SEC}с): генерация жива, но тихоходна")
    metrics.inc("omni_probe_ok")
    return True, f"ответ за {dt:.1f}с"
