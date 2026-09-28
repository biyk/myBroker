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

# --- LM Studio (только распознавание картинок/PDF) ---
LM_URL = os.getenv("LM_URL", "http://192.168.1.105:1234/v1/chat/completions")
LM_MODELS_URL = os.getenv("LM_MODELS_URL", "http://192.168.1.105:1234/v1/models")
MODEL_PRIMARY = os.getenv("LM_MODEL", "qwen/qwen3.6-35b-a3b")
MODEL_FALLBACK = os.getenv("LM_MODEL_FALLBACK", "qwen3.5-9b-uncensored-hauhaucs-aggressive")
LM_CONNECT_TIMEOUT = 15
LM_READ_TIMEOUT = 600
MAX_LM_ATTEMPTS = 5

# --- OmniRouter (текстовые модели: агент-извлекатель и судья) ---
OMNI_BASE = os.getenv("OMNI_URL", "http://192.168.1.103:20128/v1")
OMNI_KEY = os.getenv("OMNI_KEY", "")
OMNI_MODEL = os.getenv("OMNI_MODEL", "auto/tools")
OMNI_MODEL_ALT = os.getenv("OMNI_MODEL_ALT", "auto/best-reasoning")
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

# --- пайплайн ---
MAX_AGENTS = int(os.getenv("MAX_AGENTS", "2"))   # потоков-агентов; зрение всегда строго последовательное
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

TG_API = "https://api.telegram.org"
