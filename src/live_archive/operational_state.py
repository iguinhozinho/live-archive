from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from live_archive.config import LOG_DIR, ensure_directories
from live_archive.logger import get_logger

log = get_logger("operational_state")
STATE_FILE = LOG_DIR / "operational_state.json"
_thread_lock = threading.RLock()


@contextlib.contextmanager
def state_lock(timeout: float = 10.0):
    """
    Cross-platform inter-process and inter-thread file lock covering
    the entire read-modify-write cycle of operational state.
    Supports Windows (msvcrt.locking) and Unix (fcntl.flock) with retry and timeout.
    """
    with _thread_lock:
        lock_file = STATE_FILE.with_name(STATE_FILE.name + ".lock")
        try:
            lock_file.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

        fd = None
        try:
            fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o666)
        except Exception as exc:
            log.warning("Nao foi possivel abrir arquivo de lock (%s): %s", lock_file, exc)
            yield
            return

        start_time = time.monotonic()
        locked = False

        # Garante pelo menos 1 byte no arquivo para msvcrt.locking no Windows
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
        except Exception:
            pass

        while not locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
            except (OSError, IOError):
                if time.monotonic() - start_time >= timeout:
                    log.warning(
                        "Timeout (%.1fs) aguardando lock inter-processo de %s",
                        timeout,
                        STATE_FILE,
                    )
                    break
                time.sleep(0.02)
            except Exception as exc:
                log.warning("Erro ao adquirir lock de estado: %s", exc)
                break

        try:
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass


def _read_state() -> dict[str, Any]:
    ensure_directories()
    try:
        if not STATE_FILE.exists():
            return {}
        payload = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def _write_state(payload: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".operational_state.", dir=STATE_FILE.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        Path(temporary_name).replace(STATE_FILE)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def update_runtime_state(**fields: Any) -> dict[str, Any]:
    """Atualiza o painel operacional atomicamente com lock inter-processos."""
    with state_lock():
        payload = _read_state()
        payload.update(fields)
        payload["updated_at"] = time.time()
        _write_state(payload)
        return payload


def read_runtime_state() -> dict[str, Any]:
    """Le o painel operacional de forma segura."""
    with state_lock(timeout=2.0):
        return _read_state()


def transition_alert(name: str, value: str | bool, *, initial: str | bool | None = None) -> bool:
    """Retorna True apenas quando um alerta muda de estado, inclusive apos reinicio."""
    with state_lock():
        payload = _read_state()
        alerts = payload.setdefault("alerts", {})
        changed = alerts.get(name, initial) != value
        if changed:
            alerts[name] = value
            payload["updated_at"] = time.time()
            _write_state(payload)
        return changed


def alert_cooldown_elapsed(name: str, cooldown_seconds: int) -> bool:
    """Rate-limita avisos recorrentes e persiste o prazo entre processos/reinicios."""
    now = time.time()
    with state_lock():
        payload = _read_state()
        sent_at = payload.setdefault("alert_sent_at", {})
        try:
            previous = float(sent_at.get(name, 0))
        except (TypeError, ValueError):
            previous = 0
        if previous > 0 and now - previous < max(0, cooldown_seconds):
            return False
        sent_at[name] = now
        payload["updated_at"] = now
        _write_state(payload)
        return True
