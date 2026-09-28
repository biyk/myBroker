"""Регрессия: имя файла кэша не должно содержать слешей из id модели (auto/tools)."""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import agent, config  # noqa: E402

fails = []
for backend, model in (("omni", "auto/tools"), ("omni", "auto/best-reasoning"), ("lm", "qwen/qwen3.6-35b-a3b")):
    config.TEXT_BACKEND, config.OMNI_KEY, config.OMNI_MODEL, config.MODEL_PRIMARY = backend, "k", model, model
    raw = agent._raw_cache_path(1091311, "текст", "вложение")
    jd = agent._judge_cache_path("текст", "вложение", {"signals": [], "bonds": []})
    for p in (raw, jd):
        rel = os.path.relpath(p, config.AGENT_RAW_DIR)
        print(f"  {backend:4} {model:26} -> {rel}")
        if os.sep in rel or "/" in rel or rel == ".":
            fails.append(f"{model}: в имени файла есть разделитель -> {rel}")
        if not rel.endswith(".json"):
            fails.append(f"{model}: не .json -> {rel}")

# разная модель = разный файл кэша (старые ответы не должны подменять новые)
config.TEXT_BACKEND, config.OMNI_KEY = "omni", "k"
config.OMNI_MODEL = "auto/tools"
a = agent._raw_cache_path(1, "t", "")
config.OMNI_MODEL = "auto/best-reasoning"
b = agent._raw_cache_path(1, "t", "")
if a == b:
    fails.append("смена модели не меняет путь кэша — тест покажет старый ответ")

print("\nРЕЗУЛЬТАТ:", "ОК" if not fails else "РАСХОЖДЕНИЯ:")
for f in fails:
    print("  -", f)
sys.exit(1 if fails else 0)
