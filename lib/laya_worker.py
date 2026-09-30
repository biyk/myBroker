# -*- coding: utf-8 -*-
"""Laya worker: постоянный процесс, читающий JSON-запросы из stdin и пишущий
ответы в stdout (по одному JSON на строку). Запускается ТОЛЬКО интерпретатором
.venv-laya (где стоят torch+transformers+laya) модулем lib/laya.py.

Протокол (stdout — только JSON-линии,_stderr_ — человекочитаемые логи):
  вход : {"id":1,"state":"...","questions":{...},"model":"multilingual",
          "max_len":8192,"min_confidence":0.0}
  выход: {"id":1,"ok":true,"answers":{...},"routing":{...}}
  ошибк: {"id":1,"ok":false,"error":"TypeError: ..."}
  ready: {"ready":true,"laya":"0.3.x","device":"cpu"}  — сразу после загрузки

Laya НЕ генерирует текст: answers несут типизированные решения
  noul   -> answers[q]["noul"]    вероятность P(true) 0..1
  choice -> answers[q]["choice"]  метка + probabilities/confidence
  score  -> answers[q]["score"]
"""
import json
import os
import sys
import time


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


def main():
    os.environ.setdefault("LAYA_DEVICE", "cpu")   # на этой машине CUDA нет; при появлении — через env
    device = os.environ.get("LAYA_DEVICE", "cpu")
    # sys.path[0] при `python lib/laya_worker.py` = каталог lib/, где лежит НАШ
    # клиент lib/laya.py. `from laya import Router` тогда импортировал бы клиента
    # (and его относительный `from . import config` падал бы «attempted relative
    # import»). Вырезаем каталог скрипта из sys.path, чтобы `laya` = пакет из site-packages.
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != _here]
    try:
        from laya import Router
    except Exception as e:
        _log("FATAL: import laya не удался:", type(e).__name__, e)
        print(json.dumps({"fatal": f"import laya: {e}"}), flush=True)
        return 2

    t0 = time.time()
    _log(f"loading Router device={device} ...")
    try:
        # preload=True: держим english+multilingual в памяти — языкRussian уйдёт в
        # multilingual, переключение языка тогда стоит только детекции (<1 мс).
        router = Router(preload=True, device=device, default="multilingual")
    except Exception as e:
        _log("FATAL: Router не собрался:", type(e).__name__, e)
        print(json.dumps({"fatal": f"Router: {e}"}), flush=True)
        return 2
    _log(f"Router ready за {time.time() - t0:.1f}s")
    print(json.dumps({"ready": True, "device": device,
                      "preload": True}), flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            print(json.dumps({"ok": False, "error": f"bad json: {e}"}), flush=True)
            continue
        rid = req.get("id")
        try:
            state = req.get("state", "")
            questions = req.get("questions", {})
            kw = {}
            if req.get("model"):
                kw["model"] = req["model"]
            if req.get("max_len"):
                kw["max_len"] = int(req["max_len"])
            if req.get("min_confidence"):
                kw["min_confidence"] = float(req["min_confidence"])
            t1 = time.time()
            res = router.predict(state, questions, **kw)
            out = {"id": rid, "ok": True,
                   "answers": res.get("answers", {}),
                   "routing": res.get("routing", {}),
                   "ms": round((time.time() - t1) * 1000)}
        except Exception as e:
            out = {"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"}
        print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
