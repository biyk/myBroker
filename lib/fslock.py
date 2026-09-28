"""Файловый лок на весь проект: один примитив для `working.json` и для `TARGETS/`.

Зачем вынесен из `lib/working.py`: запись в TARGETS (read → parse → write всего файла)
была не защищена ничем, а воровать `working.Locked` нельзя — он намертво привязан к
`config.LOCK_FILE`. Плюс в исходной версии было две дыры, которые здесь закрыты:

  * при любой неудаче чтения PID (`ValueError`, пустой файл, `PermissionError`) замок
    удалялся безусловно — второй процесс тем самым снимал лок с ЖИВОГО владельца;
  * вложенность (`add_levels` → `create_if_missing`, `add_levels` → `apply_price_rules`)
    упёрлась бы в собственный PID в файле и ждала себя до `LOCK_TIMEOUT`.

Схема: поток-локальный `RLock` по имени (держит вложенность и сериализует потоки одного
процесса) + файл-замок с PID внутри (`O_CREAT|O_EXCL`) для межпроцессной очерёдности.
Файл замка пишется атомарно (temp + `os.replace`), чтобы читающий никогда не увидел
пустой файл посреди записи.
"""
import os
import subprocess
import threading
import time

from . import config, metrics

# Кто держит замок, тот и считает вложенность: считаем по потоку, а не глобально,
# иначе второй поток принял бы чужой счётчик за свой и вошёл бы без файла-замка.
_LOCAL = threading.local()
_GUARDS = {}
_META = threading.Lock()
_PID_CACHE = {}          # pid -> (жив?, timestamp): tasklist стоит 200–400 мс, гонять
                         # его в цикле ожидания — значит кормить таймаут холостыми ходом
_PID_CACHE_TTL = 2.0


def _guard(name):
    """Поток-локальный страж конкретного имени: два потока одного процесса не должны
    биться за O_EXCL, это задача блоки, а не цикла опроса."""
    with _META:
        if name not in _GUARDS:
            _GUARDS[name] = threading.RLock()
        return _GUARDS[name]


def _depth(name):
    d = getattr(_LOCAL, "depth", None)
    if d is None:
        d = _LOCAL.depth = {}
    return d.setdefault(name, 0)


def _set_depth(name, v):
    d = getattr(_LOCAL, "depth", None)
    if d is None:
        d = _LOCAL.depth = {}
    d[name] = v


def lock_path(name):
    """По умолчанию temp/<name>.lock: в TARGETS/ и в корне репозитория лишние файлы
    не нужны — туда смотрит человек (QUIK) и git. Для working.json путь передаётся
    явно, чтобы не менять историческое расположение замка в корне."""
    return os.path.join(config.TEMP_DIR, f"{name}.lock")


def _pid_alive(pid):
    """Жив ли процесс-владелец замка. Только по этому признаку замок разрешено сносить."""
    now = time.time()
    hit = _PID_CACHE.get(pid)
    if hit and now - hit[1] < _PID_CACHE_TTL:
        return hit[0]
    alive = False
    if os.name == "nt":
        try:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                               capture_output=True, timeout=5)
            out = r.stdout.decode("cp1251", errors="replace")
            # Сравниваем ровно колонку PID. Подстрока «1234» может случайно встретиться
            # в объёме памяти чужого процесса, а локализованное «СВЕДЕНИЯ: нет запущенных
            # задач» не содержит «No tasks» — прошлая проверка на подстроку врала.
            for line in out.splitlines():
                parts = line.split('","')
                if len(parts) > 1 and parts[1].strip('"') == str(pid):
                    alive = True
                    break
        except Exception:
            alive = True           # не смогли спросить — НЕ удаляем чужой замок
    else:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    _PID_CACHE[pid] = (alive, now)
    return alive


def _read_pid(path):
    """PID из файла замка или None, если прочитать не удалось (пуст/занят/бит)."""
    try:
        with open(path, encoding="ascii", errors="replace") as f:
            txt = f.read().strip()
        return int(txt) if txt else None
    except Exception:
        return None


def _atomic_write(path, text):
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="ascii") as f:
        f.write(text)
    os.replace(tmp, path)


def _safe_remove(path):
    try:
        os.remove(path)
        return True
    except OSError:
        return False


class FileLock:
    """with FileLock("targets"): ... — взаимное исключение процессов и потоков.

    `timeout` — сколько ждём чужой замок; по истечении `LockTimeout` (не тихий отказ:
    вызывающий обязан узнать, что данные НЕ записаны).
    """

    def __init__(self, name, timeout=None, path=None):
        self.name = name
        self.timeout = config.LOCK_TIMEOUT if timeout is None else timeout
        self.path = path or lock_path(name)
        self.acquired = False

    # --- захват ---------------------------------------------------------------
    def __enter__(self):
        g = _guard(self.name)
        # таймаут и на потоковом страже тоже: иначе «свой» поток-писатель держит
        # замок сколько угодно долго, а мы висим на нём без права на LockTimeout
        if not g.acquire(blocking=True, timeout=self.timeout):
            metrics.inc("lock_thread_timeouts")
            raise LockTimeout(
                f"{self.name}: поток этого же процесса держит замок дольше "
                f"{self.timeout}s; запись НЕ выполнена")
        inner = _depth(self.name)
        _set_depth(self.name, inner + 1)
        if inner == 0:
            try:
                self._acquire_file()
                self.acquired = True
            except BaseException:
                _set_depth(self.name, inner)
                g.release()
                raise
        return self

    def _acquire_file(self):
        deadline = time.time() + self.timeout
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._handle_busy():
                    metrics.inc("lock_waits")
                    if time.time() > deadline:
                        raise LockTimeout(
                            f"{os.path.basename(self.path)} залочен дольше {self.timeout}s "
                            f"(владелец PID {_read_pid(self.path)}); запись НЕ выполнена")
                    time.sleep(0.05)
                # _handle_busy снёс мёртвый/заброшенный замок: файла больше нет, но своим
                # он ещё не стал — обязан вернуться в O_EXCL, иначе мы «владели» замком,
                # которого на диске нет, а освободив его, снесли бы чужой.
                continue
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            metrics.inc("lock_acquires")
            return

    def _handle_busy(self):
        """True — надо ждать, False — замок наш (снесён мёртвый/заброшенный и пересоздан)."""
        pid = _read_pid(self.path)
        if pid == os.getpid():
            # Наш же процесс, но счётчик вложенности обнулился (убитый поток, прошлое
            # чтение файла руками). Свой PID — это не чужой владелец.
            metrics.inc("lock_own_pid_reclaimed")
            _safe_remove(self.path)
            return False
        if pid is not None:
            if _pid_alive(pid):
                return True                 # живой владелец: ждём, НЕ трогаем файл
            metrics.inc("lock_stale_cleaned")
            _safe_remove(self.path)
            return False
        # PID не прочитан: файл пуст или его дописывают прямо сейчас. Раньше здесь
        # стоял безусловный os.remove() — этим и воровали чужой замок.
        try:
            age = time.time() - os.path.getmtime(self.path)
        except OSError:
            age = max(self.timeout, 60) + 1   # файл успел исчезнуть — считаем заброшенным
        if age > max(self.timeout, 60):
            metrics.inc("lock_abandoned_reclaimed")
            _safe_remove(self.path)
            return False
        metrics.inc("lock_unreadable_wait")
        return True

    # --- отдача ---------------------------------------------------------------
    def __exit__(self, *exc):
        inner = _depth(self.name)
        _set_depth(self.name, inner - 1)
        try:
            if inner <= 1 and self.acquired:
                self.acquired = False
                _safe_remove(self.path)
        finally:
            _guard(self.name).release()
        return False


class LockTimeout(TimeoutError):
    """Замок не дождались. Данные НЕ записаны — это не «ничего страшного»."""


def held(name):
    """Для диагностики/тестов: держим ли мы этот замок в текущем потоке."""
    return _depth(name) > 0
