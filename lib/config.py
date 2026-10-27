"""Центральная конфигурация пайплайна. Все пути — абсолютные от корня проекта.
Любое значение можно переопределить в .env (LM_URL, LM_MODEL, ...)."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(ROOT, ".env")


def load_env():
    if not os.path.exists(ENV_PATH):
        return
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

# --- LM Studio (одна модель; и зрение, и фолбэк текста идут на неё) ---
# 🔴 Фолбэк-цепочки по разным моделям больше нет: LM при свопе моделей читает
# 20+ ГБ .gguf с диска и грузит винт. Владелец оптимизировал qwen3.6-35b-a3b —
# она и есть единственная. При ошибке — те же попытки, та же модель.
LM_URL = os.getenv("LM_URL", "http://192.168.1.105:1234/v1/chat/completions")
LM_MODELS_URL = os.getenv("LM_MODELS_URL", "http://192.168.1.105:1234/v1/models")
MODEL_PRIMARY = os.getenv("LM_MODEL", "qwen/qwen3.6-35b-a3b")
LM_ATTEMPTS = int(os.getenv("LM_ATTEMPTS", "3"))   # попыток с ОДНОЙ моделью
LM_CONNECT_TIMEOUT = 15
LM_READ_TIMEOUT = 600
MAX_LM_ATTEMPTS = LM_ATTEMPTS   # совместимость со старыми ссылками
# Пауза между попытками LM растёт (×номер попытки) и удлинняется, когда ответ похож
# на «сервер грузит модель» (HTTP 400 terminated / «Failed to load model» / 500):
# тяжёлую 35B-модель LM Studio поднимает с диска 20–40 с, а flat-5с заставляем все
# ретраи прилетать в тот же полуготовый сервер → теряем вложение (замер 05.10,
# run 20261005: 6 vision-attach упали именно так).
LM_RETRY_PAUSE = int(os.getenv("LM_RETRY_PAUSE", "5"))
LM_RELOAD_PAUSE = int(os.getenv("LM_RELOAD_PAUSE", "20"))
# ЖЁСТКИЙ общий бюджет одного запроса в LM Studio. `requests` timeout считает ПАУЗЫ
# между байтами, а не время ответа: 09.10 одно фото «думало» 2519.2с, и всё это время
# `_lm_lock` был занят — остальные вложения и текстовые ноги гонки стояли в очереди.
# Теперь вызов обрывается на LM_TOTAL_BUDGET и превращается в обычную ошибку с ретраем.
LM_TOTAL_BUDGET = int(os.getenv("LM_TOTAL_BUDGET", "900"))
# Сколько ждать свободный `_lm_lock`. В очереди висеть бесконечно нельзя: прогон
# должен умереть с внятной причиной, а не молчать.
LM_QUEUE_TIMEOUT = int(os.getenv("LM_QUEUE_TIMEOUT", "1800"))
# 🔴 СКОЛЬКО ЖДАТЬ ПОДЪЁМА МОДЕЛИ В RAM (замер 26.10): LM Studio иногда ВЫГРУЖАЕТ
# модель из памяти (простой/нехватка RAM), а стрим-запрос (`stream: true`) на
# незагруженную модель НЕ всегда триггерит just-in-time загрузку — каждая попытка
# ловит HTTP 400 «No models loaded», и прогон стоит без единого сигнала (замер
# 26.10, logs/run_20261026_124308: десятки подряд «No models loaded», модель так и
# не поднялась сама). Лечим явно: `ensure_lm_loaded()` поднимает модель НЕ-стрим
# warm-up'ом (он гарантированно запускает JIT) и ждёт загрузки столько секунд. Холодную
# 35B LM Studio читает с диска 20–40с, поэтому потолок щедрый.
LM_LOAD_TIMEOUT = int(os.getenv("LM_LOAD_TIMEOUT", "240"))

# --- OmniRouter (текстовые модели: агент-извлекатель и судья) ---
# 🔴 ОДНА МОДЕЛЬ: при падении Omni после N попыток текст уходит сразу в LM Studio.
# OMNI_MODEL_ALT (`auto/best-reasoning`) убрана: она хуже по качеству на текстовых
# промптах (см. AGENTS.md: 50-90с, 503 в 2 из 3, пропущенные таргеты) и жрёт
# таймауты по-детски. `text_chat` делает ровно attempts ударов в OMNI_MODEL,
# после чего — llm_chat на LM Studio.
OMNI_BASE = os.getenv("OMNI_URL", "http://192.168.1.103:20128/v1")
OMNI_KEY = os.getenv("OMNI_KEY", "")
OMNI_MODEL = os.getenv("OMNI_MODEL", "auto/tools")
OMNI_CONNECT_TIMEOUT = 15
OMNI_READ_TIMEOUT = 300
# 🔴 ПРОБА КОРОТКИМ ТАЙМАУТОМ (замер 13.10, logs/run_20261013_123750): роутер отвечал на
# GET /models (pre-flight сказал «OK»), а POST /chat/completions молчал все 300с на каждый
# удар. Значит проверять надо НЕ список моделей, а сам completion, и проверять/пробовать
# оживление надо дешёвой попыткой: 25с вместо 300с, иначе одна проба дороже всего окна.
OMNI_PROBE_TIMEOUT = int(os.getenv("OMNI_PROBE_TIMEOUT", "25"))
# 🔴 АВТОМАТ OmniRouter (замер 09.10: роутер ПРИНИМАЕТ соединение и молчит —
# requests сидит в `_read_status` все OMNI_READ_TIMEOUT=300с, нога гонки умножает это на
# RACE_OMNI_COMBOS × RACE_OMNI_ATTEMPTS, а сообщение висит 750с при СВОБОДНОМ локе LM).
# После OMNI_BREAK_AFTER подряд отказов роутер считается мёртвым ещё на OMNI_BREAK_SEC:
# запросы не отправляются вовсе, текст сразу идёт на LM Studio. Это не «полечить» роутер,
# а перестать платить таймаутами за мертвеца. Открыть автомат досрочно может pre-flight
# пинг (pipeline.py), который про мёртвый роутер знает ещё до первого сообщения.
OMNI_BREAK_AFTER = int(os.getenv("OMNI_BREAK_AFTER", "2"))
OMNI_BREAK_SEC = int(os.getenv("OMNI_BREAK_SEC", "300"))
# 🔴 ЭСКАЛАЦИЯ ОКНА (замер 13.10): окно 300с короче, чем стоит обнаружить смерть
# (OMNI_BREAK_AFTER × OMNI_READ_TIMEOUT), поэтому прогон качелями гонял
# «платим 600с — отдыхаем 300с» и накрутил подряд 7-8 отказов. Каждое следующее
# открытие без успешного ответа удваивает окно, потолок — OMNI_BREAK_MAX_SEC;
# успешный ответ (omni_reset) обнуляет эскалацию.
OMNI_BREAK_MAX_SEC = int(os.getenv("OMNI_BREAK_MAX_SEC", "1800"))
# 🔴 ПРОБА ПОСРЕДИ ОТКРЫТОГО ОКНА (замер 13.10, logs/run_20261013_150150): роутер встал в
# 15:02, а уже в 15:19 был жив (честная проба ответила за 3.4с) — но прогон сидел на LM с
# эскалированным окном 1200с и не имел права стукнуться до 15:41, потому что живой запрос из
# открытого окна не отправляется вовсе. Одно окно = ОДНА попытка не дороже
# OMNI_PROBE_TIMEOUT, поэтому раз в OMNI_MID_PROBE_SEC разрешаем дешёвый зонд: ответит —
# автомат закроется сразу (успех, начатый после открытия, не просрочен), нет — окно живёт
# дальше и ничего не потеряно, кроме секунд зонда.
OMNI_MID_PROBE_SEC = int(os.getenv("OMNI_MID_PROBE_SEC", "300"))

# 🔴 МЕДЛЕННЫЙ — ЭТО ТОЖЕ ОТКАЗ (замер 13.10, logs/run_20261013_134936): роутер может НЕ
# молчать, а ОТВЕЧАТЬ — но по 72–190с на крошечном промпте (здоровый auto/tools: 2–6с,
# см. A/B 28.09). Успешный ответ раньше всегда звал omni_reset(), поэтому автомат НЕ
# открывался никогда: в журнале «Omni жив (отказов подряд 0)», лок LM свободен, а два
# сообщения не закрываются и 6 минут. Теперь ответ дольше OMNI_SLOW_SEC считается
# МЕДЛЕННЫМ: подряд OMNI_BREAK_AFTER таких — то же самое открытие автомата (текст на LM).
# Пока медленных подряд >0, читальный таймаут удара урезан до OMNI_SLOW_TIMEOUT_SEC — мы
# не платим 300с за роутер, про которого уже знаем, что он тихоход. ⚠️ Если владелец
# вернёт судью на reasoning-модель (auto/best-reasoning, 50–90с на вызов) — поднять
# OMNI_SLOW_SEC хотя бы до 120, иначе здоровый reasoning будет ловить ложные срабатывания.
OMNI_SLOW_SEC = int(os.getenv("OMNI_SLOW_SEC", "60"))
OMNI_SLOW_TIMEOUT_SEC = int(os.getenv("OMNI_SLOW_TIMEOUT_SEC", "60"))
# У auto/tools размышления дают 30с вместо 2с, повторяющиеся петли без JSON и
# выдуманные тикеры (GCHE вместо Черкизово). Отключены — ответ чище и быстрее.
OMNI_DISABLE_THINKING = os.getenv("OMNI_DISABLE_THINKING", "1") == "1"
# Размышление отключено у агента-извлекателя И (с 2026-09-28) у судьи по умолчанию: решение
# владельца — скорость важнее умности («пусть не умный, но быстрый, модель получше найду
# потом»). Судьёй остаётся та же проверка по оригиналу, и его ответ по-прежнему финальный;
# thinking включается обратно одной строкой в .env (JUDGE_DISABLE_THINKING=0).
# Ранее стояло auto/best-reasoning, потому что thinking у auto/tools даёт петли и выдуманные
# тикеры — но вместе с ним судья ел 50–90 с на сообщение и часто падал в 503.
OMNI_JUDGE_MODEL = os.getenv("OMNI_JUDGE_MODEL", "auto/tools")
# False = судья думает (как было раньше), True = дефолтный быстрый режим
JUDGE_DISABLE_THINKING = os.getenv("JUDGE_DISABLE_THINKING", "1") == "1"
# бюджет токенов судьи: с выключенным reasoning достаточно дефолтных 2000
JUDGE_MAX_TOKENS = int(os.getenv("JUDGE_MAX_TOKENS", "2000"))
# Потолок попыток судьи: у него таймаут 300с, а с MAX_LM_ATTEMPTS=5 одно сообщение
# могло жеваться ~25 минут, если роутер лежит
JUDGE_MAX_ATTEMPTS = int(os.getenv("JUDGE_MAX_ATTEMPTS", "2"))
# 🔴 НАСТЕННЫЙ БЮДЖЕТ СУДЬИ (замер 13.10, logs/run_20261013_162933): сообщение
# 2912 простояло в фазе «судья» 668с и не собиралось заканчиваться. JUDGE_MAX_ATTEMPTS от
# wall-clock НЕ защищает: одна попытка = удары в OmniRouter по OMNI_READ_TIMEOUT + фолбэк
# на LM Studio с его собственным LM_TOTAL_BUDGET, то есть ОДИН вердикт теоретически стоит
# почти час и всё это время держит рабочий слот (при MAX_AGENTS=2 это половина производства).
# Теперь, как только бюджет исчерпан, попытки прекращаются, а вердикт снимается штатным
# путём отказа судьи (verified=false, в TARGETS такое не уходит). Метрика
# judge_budget_exhausted отличает «бэкенд молчит» от «данные плохие».
# 0 = бюджет выключен (ждём сколько надо).
# 🔴 ПО УМОЛЧАНИЮ 0 (решение владельца 22.10): бюджет придуман под МОЛЧАЩИЙ OmniRouter
# (OMNI_READ_TIMEOUT=300с на удар), а текст теперь целиком на LM Studio, где тот же удар
# стоит 5-25с. Ограничивать по времени единственный источник рассуждений — значит самим
# себя лишать сигнала (судья без бюджета = вердикт есть всегда, пока LM отвечает).
# Отключённые фазы НЕ остаются без присмотра: на процесс-уровне по-прежнему стоят
# LM_TOTAL_BUDGET (обрыв одного удара) и LM_QUEUE_TIMEOUT (очередь за глобальным локом).
# Вернуть число в .env — вся механика и метрики на месте.
JUDGE_BUDGET_SEC = int(os.getenv("JUDGE_BUDGET_SEC", "0"))
# 🔴 ТОЙ ЖЕ ПРИРОДЫ БЮДЖЕТ У СТАРОГО JSON-АГЕНТА (lib/agent.extract_signals): у него
# MAX_LM_ATTEMPTS тоже только потолок попыток, а laya/гонка ограничены RACE_TIMEOUT.
# Сообщение, упавшее в эту ветку при мёртвом роутере, теоретически стоит
# попытки × (OMNI_READ_TIMEOUT × удары + LM_TOTAL_BUDGET). 0 = выключен (22.10 — см. выше).
AGENT_BUDGET_SEC = int(os.getenv("AGENT_BUDGET_SEC", "0"))
# 🔴 И ОБЛИГАЦИОННАЯ ВЕТКА (lib/agent.extract_bonds): один `text_chat` без потолка попыток
# и без бюджета. При открытом автомате он мгновенно падает на LM Studio и берёт там весь
# LM_TOTAL_BUDGET=900с на список названий, который нужнее всего фоткам (тот же глобальный
# `_lm_lock`). Обрывок не страшен: ISIN по regex уже собраны, теряются только названия.
# 0 = выключен (22.10): защита от «бонды встали в лок перед фото» теперь не временем,
# а тем, что LM-текст без размышления сам по себе секунды.
BONDS_BUDGET_SEC = int(os.getenv("BONDS_BUDGET_SEC", "0"))
# 🔴 ПОТОЛОК ТОКЕНОВ bond-ветки (замер 14.10, temp/probe_bond_tokens.py): на LM Studio
# qwen3.6 тратит ВСЮ генерацию на reasoning_content и никогда не доходит до чистого
# content, поэтому ответ (строки «Облигация: …») живёт внутри размышления. На 500 токенах
# для длинного текста (msg 2907 = 1915 зн.) модель обрывалась ДО того, как допишет
# настоящую облигацию; на 1000 — дописала (44.5с). 800 — компромисс надёжности и скорости
# (держимся в BONDS_BUDGET_SEC). Парсер читает reasoning и фильтрует эхо шаблона (см. agent).
BONDS_MAX_TOKENS = int(os.getenv("BONDS_MAX_TOKENS", "800"))
# 🔴 И ВЕТКА ДРОБЛЕНИЯ МНОГОБУМАЖНОГО СООБЩЕНИЯ (stages._extract_judge_commit):
# каждый кусок — это ОТДЕЛЬНЫЕ гонка+судья+коммит. Живой роутер стоит 3-6с на кусок,
# а при открытом автомате каждый кусок ждёт свою очередь на `_lm_lock` по
# 100-250с (замер 13.10, logs/run_20261013_170545: msg 2913 на 3+ куска шёл 540с+
# и не собирался заканчиваться, при этом второй рабочий слот простаивал). Потолка у
# цикла не было вовсе: сколько кусков, во столько раз и умножается.
# Остаток кусков паркуется составным id и попадает в список перепрогона, а НЕ теряется.
# 🔴 ПО УМОЛЧАНИЮ 0 = выключен (решение владельца 22.10): припаркованный кусок — это
# НЕДОЧИТАННОЕ СООБЩЕНИЕ, то есть потерянный сигнал ради скорости прогона. За 65
# сохранённых прогонов гейт оборвал работу ровно ОДИН раз (и то в битом LM-прогоне 21.10,
# где нога молчала по минуте), а на `reasoning=none` кусок стоит секунды. Кап вернулся
# числом в .env, код и метрики (`message_budget_parks`) целы.
MESSAGE_BUDGET_SEC = int(os.getenv("MESSAGE_BUDGET_SEC", "0"))
# Минимум, ради которого ещё имеет смысл ЗАЧИНАТЬ кусок: фаза на локальной модели
# стоит десятки секунд, поэтому «осталось 5с» — это не попытка уложиться, а гарантированный
# перебор в 100-250с. 0 = гейт выключен.
SEGMENT_MIN_USEFUL_SEC = int(os.getenv("SEGMENT_MIN_USEFUL_SEC", "60"))
# §3.1 индикатор риска судьи: доля живых вызовов, в которых он перетёр агента
# (judge_corrections_applied / judge_calls). Быстрый auto/tools чинит редко; если правок
# становится больше порога — судья чаще спорит, чем подтверждает, и это сигнал, что пора
# искать модель получше (решение владельца «потом найду модель получше»). Порог в .env.
JUDGE_CORRECTION_ALERT = float(os.getenv("JUDGE_CORRECTION_ALERT", "0.10"))
# omni = агент/судья на OmniRouter, картинки — LM Studio;  lm = всё на LM Studio
TEXT_BACKEND = os.getenv("TEXT_BACKEND", "omni" if OMNI_KEY else "lm")
# 🔴 РЕЖИМ РАЗМЫШЛЕНИЯ LM Studio ДЛЯ ТЕКСТОВЫХ ВЫЗОВОВ (замер 21.10,
# temp/probe_nothink.py + run_20261021_163553): на текстовом промпте qwen3.6 сжигает ВСЮ
# генерацию на reasoning_content и обрывается по потолку токенов ДО заполненных строк —
# даже при RACE_MAX_TOKENS=900 (втрое выше исторических 350) finish=length, content=0 зн.,
# race_no_answer, а сигналы уходили в TARGETS с target=null (терялись цены 560/940).
# Параметр `thinking` (как у OmniRouter) LM Studio игнорирует, а `reasoning_effort`
# понимает: "none" на том же промпте даёт 5.7с / 67 токенов / finish=stop и ровно 5 строк
# формата с target=560. Побочный эффект важен: текст перестаёт занимать `_lm_lock` на
# 40-90с и перестаёт толкать зрение в очередь.
# Пустая строка (или "keep") = параметр НЕ слать вовсе — старое поведение с thinking.
# Применяется ТОЛЬКО к строковому (текстовому) контенту: мультимодальный список, то есть
# зрение, размышление не теряет (см. llm.llm_chat).
LM_REASONING_EFFORT = os.getenv("LM_REASONING_EFFORT", "none").strip()
if LM_REASONING_EFFORT.lower() in ("keep", "default"):
    LM_REASONING_EFFORT = ""

# --- Гонка извлечения (кто первый валидно ответит текстом — тот и чемпион) ---
# Бенчмарк 30.09: qwen3.6 не умеет JSON (8/10 ошибок «нет/незакрытый JSON»), но
# быстрая; qwen3.8 — лажа (LM ReadTimeout почти везде); Omni живой но иногда
# ложится на 300с. Вывод: гоним qwen3.6-vs-Omni параллельно, ответ — ТЕКСТом по
# фиксированному формату (не JSON), парсит parse_race_answer. Кто первый дал
# валидный по формату ответ — тот и победил, вторая нить отменяется.
# Конкурент №1 (LM) для ТЕКСТОВОЙ ноги гонки. 🔴 ПО УМОЛЧАНИЮ = MODEL_PRIMARY, то
# есть на LM Studio ОДНА модель (замер 13.10, logs/run_20261013_162933 и
# run_20261013_170545): раньше нога звала отдельную phi-3-mini, а зрение/фолбэк судьи —
# qwen3.6 (20+ ГБ); LM Studio при каждом переключении выгружает одну модель и читает
# другую с диска, и удар прилетал в HTTP 400/500 «Failed to load model …
# peer_keepalive_timeout» → паузы ретрая 20/40с → потерянные сообщения. Это прямо
# нарушало правило AGENTS.md «LM STUDIO: ОДНА МОДЕЛЬ».
# Историческая причина phi-3 (замер 30.09): qwen3.6 на тексте давала CoT-рамблинг, который
# обрезался по RACE_MAX_TOKENS раньше формата. Та причина устарела: стрим в llm._lm_request
# копит content и reasoning_content РАЗДЕЛЬНО и наружу отдаёт content, поэтому мысль модели
# больше не смешивается с ответом. Если всё же захочется отдельную лёгкую модель для гонки —
# верните через RACE_MODEL_LM в .env, но знайте: вторая модель на одном LM = разворот модели
# на каждом ударе и те самые 500.
RACE_MODEL_LM = os.getenv("RACE_MODEL_LM", MODEL_PRIMARY)  # конкурент №1 (LM), по умолчанию та же одна модель
# Конкурент №2 (Omni) — СВОЙ комбо, не общий OMNI_MODEL: замер 30.09 показал, что роутер
# больше НЕ принимает 'auto/tools' (HTTP 400 Unknown built-in auto combo). Валидный и
# надёжный на тексте — 'auto/fast' (список комбо: GET /models → auto/fast, auto/chat, …).
# Даёт чистый текстовый формат без CoT-рамблинга (в отличие от LM qwen3.6).
RACE_MODEL_OMNI = os.getenv("RACE_MODEL_OMNI", "auto/fast")
# Устойчивость гонки к транзитному 503 роутера (замер 30.09: 'Maximum combo retry
# limit reached' на всём auto/* пуле). Одна нога перебирает НЕСКОЛЬКО комбо и по
# N попыток на каждое — каждый новый HTTP-удар заново роллит пул провайдеров, ловя
# окно, когда.capacity освободилась. Через запятые, по приоритету.
RACE_OMNI_COMBOS = [c.strip() for c in os.getenv(
    "RACE_OMNI_COMBOS", "auto/fast,auto/chat,auto/reasoning").split(",") if c.strip()]
RACE_OMNI_ATTEMPTS = int(os.getenv("RACE_OMNI_ATTEMPTS", "2"))   # попыток на каждый комбо
RACE_MAX_TOKENS = int(os.getenv("RACE_MAX_TOKENS", "350"))          # жёсткий потолок — меньше болтовни
RACE_TIMEOUT = int(os.getenv("RACE_TIMEOUT", "240"))                # общий бюджет гонки на 1 сообщение, сек
# Принудительный выбор бэкенда в обход гонки: "" = гонка, "omni"/"lm" = только он
RACE_BACKEND = os.getenv("RACE_BACKEND", "")

# --- Laya: мгновенный decision-слой (не генерирует текст, а отвечает на типизированные
# вопросы noul/choice за один forward-pass ~30-500мс). Живёт в своём .venv-laya (torch+
# transformers), общаемся через постоянный worker-процесс stdin/stdout JSON-линиями
# (lib/laya.py), чтобы не пачкать глобальный Python и не гонять HTTP-сервер.
LAYA_ENABLED = os.getenv("LAYA_ENABLED", "1") == "1"
LAYA_PYTHON = os.getenv("LAYA_PYTHON", os.path.join(ROOT, ".venv-laya", "Scripts", "python.exe"))
LAYA_WORKER = os.path.join(ROOT, "lib", "laya_worker.py")
LAYA_MODEL = os.getenv("LAYA_MODEL", "multilingual")   # русский текст → laya-multilingual
LAYA_TIMEOUT = int(os.getenv("LAYA_TIMEOUT", "20"))    # ждём ответ worker'а, сек
LAYA_MIN_CONFIDENCE = float(os.getenv("LAYA_MIN_CONFIDENCE", "0.0"))  # 0 = gating выключен (чекпойнты over-confident as shipped)

# --- пайплайн ---
MAX_AGENTS = int(os.getenv("MAX_AGENTS", "2"))   # одновременно РАБОТАЮЩИХ агентов;
# нитей в пуле втрое больше — LM-вейтеры (через _lm_lock) отдают свой слот на время
# очереди и забирают его обратно; зрение и текстовый фолбэк на LM всегда строго по
# очереди. Слот имеют право держать ТОЛЬКО нити пула агентов (см. stages).
# --- зависание становится видимым (замер 09.10: три часа тишины без единого сокета) ---
SLOT_WAIT_POLL = int(os.getenv("SLOT_WAIT_POLL", "10"))    # с какой частотой смотреть слот
SLOT_WARN_SEC = int(os.getenv("SLOT_WARN_SEC", "60"))      # столько ждём слот -> предупредить
SLOT_STARVE_SEC = int(os.getenv("SLOT_STARVE_SEC", "900")) # столько ждём -> работаем без слота, зависнуть не дадим
# Когда автомат открыт, ВЕСЬ текст идёт через один `_lm_lock`: слот держит нить, которая
# ждёт зрение, а ожидающая нить стоит за слотом (замер 13.10: 660-840с ожидания при двух
# рабочих слотах). В этом состоянии превышать MAX_AGENTS безопасно — LM сериализуется
# локом, а не слотами, — поэтому бюджет ожидания укорачивается.
SLOT_STARVE_SEC_DEGRADED = int(os.getenv("SLOT_STARVE_SEC_DEGRADED", "120"))
STALL_DUMP_SEC = int(os.getenv("STALL_DUMP_SEC", "240"))   # тишина в журнале -> дамп стеков
WATCHDOG_SEC = int(os.getenv("WATCHDOG_SEC", "30"))        # период проверки ватчдогом
PRICE_PAUSE = 5         # пауза между запросами цен, бан MOEX недопустим
PRICE_CACHE_KEEP_DAYS = 1   # TTL кэша цен = 1 день, всё старше — мусор
EXPORT_DIR = os.path.join(ROOT, "export")
ATTACHMENTS_DIR = os.path.join(ROOT, "attachments")
PRICE_CACHE_DIR = os.path.join(ROOT, "price_cache")
TARGETS_DIR = os.path.join(ROOT, "TARGETS")
TEMP_DIR = os.path.join(ROOT, "temp")
WORKING_FILE = os.path.join(ROOT, "working.json")
LOCK_FILE = os.path.join(ROOT, "working.json.lock")
LOCK_TIMEOUT = 120
AGENT_RAW_DIR = os.path.join(TEMP_DIR, "agent_raw")
METRICS_FILE = os.path.join(TEMP_DIR, "metrics.json")
# история прогонов в metrics.json: 20 затирало слишком быстро, и сравнивать прогоны
# ДО и ПОСЛЕ правки промпта было не на чём
METRICS_HISTORY = int(os.getenv("METRICS_HISTORY", "200"))

# --- ЛОГИ ---
# Каждый прогон пишет ТРИ вещи в logs/ (gitignore, локально):
#   <stem>.log    — весь stdout/stderr дословно (tee), включая трейсбеки;
#   <stem>.jsonl  — структурированные события: решение Laya, СЫРЫЕ ответы обеих ног
#                   гонки без обрезки, вердикты судьи, defer/repair/падения, таргеты;
#   <stem>.run    — служебный маркер (argv/контекст), чтобы replay показывал состав запуска.
# Ретроспектива «что работает, что нет» — `python -m lib.replay`.
# LOG_DIR можно перенести (LOG_DIR в .env или в окружении); относительный — от корня.
LOG_DIR = (os.getenv("LOG_DIR", "").strip() or os.path.join(ROOT, "logs"))
if not os.path.isabs(LOG_DIR):
    LOG_DIR = os.path.join(ROOT, LOG_DIR)
LOG_ENABLED = os.getenv("LOG_ENABLED", "1") == "1"
LOG_KEEP_RUNS = int(os.getenv("LOG_KEEP_RUNS", "60"))   # сколько прогонов хранить (тройки .log/.jsonl/.run)
LOG_VERBOSE = os.getenv("LOG_VERBOSE", "1") == "1"      # доп. подробности в консоль+лог
LOG_RAW = os.getenv("LOG_RAW", "1") == "1"              # писать полные сырые ответы моделей
LOG_LIVE_PRINT = os.getenv("LOG_LIVE_PRINT", "1") == "1"  # дублировать события в консоль (1 = человек видит live)

TG_API = "https://api.telegram.org"
