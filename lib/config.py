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
# §3.1 индикатор риска судьи: доля живых вызовов, в которых он перетёр агента
# (judge_corrections_applied / judge_calls). Быстрый auto/tools чинит редко; если правок
# становится больше порога — судья чаще спорит, чем подтверждает, и это сигнал, что пора
# искать модель получше (решение владельца «потом найду модель получше»). Порог в .env.
JUDGE_CORRECTION_ALERT = float(os.getenv("JUDGE_CORRECTION_ALERT", "0.10"))
# omni = агент/судья на OmniRouter, картинки — LM Studio;  lm = всё на LM Studio
TEXT_BACKEND = os.getenv("TEXT_BACKEND", "omni" if OMNI_KEY else "lm")

# --- Гонка извлечения (кто первый валидно ответит текстом — тот и чемпион) ---
# Бенчмарк 30.09: qwen3.6 не умеет JSON (8/10 ошибок «нет/незакрытый JSON»), но
# быстрая; qwen3.8 — лажа (LM ReadTimeout почти везде); Omni живой но иногда
# ложится на 300с. Вывод: гоним qwen3.6-vs-Omni параллельно, ответ — ТЕКСТом по
# фиксированному формату (не JSON), парсит parse_race_answer. Кто первый дал
# валидный по формату ответ — тот и победил, вторая нить отменяется.
# Конкурент №1 (LM) для ТЕКСТОВОЙ ноги гонки — СВОЯ модель, НЕ MODEL_PRIMARY
# (qwen3.6 заточена под зрение и reasoning-by-default: CoT-рамблинг обрезается до
# 5-строчного ответа → парсер не видит формата). Замер 30.09: non-CoT phi-3-mini на
# боевом промпте даёт чистые 5 строк, 5/5 валидных, без CoT. Зрение по-прежнему на
# MODEL_PRIMARY — этот id трогает только текстовую ногу гонки.
RACE_MODEL_LM = os.getenv("RACE_MODEL_LM", "phi-3-mini-3.8b-instructiontuned-alpaca")  # конкурент №1 (LM, non-CoT)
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
# нитей в пуле вдвое больше — LM-вейтеры (через _lm_lock) освобождают слот и не
# считаются активными; зрение и текстовый фолбэк на LM всегда строго по очереди.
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
