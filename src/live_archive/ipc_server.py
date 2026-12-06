import asyncio
import json
import logging
import os

from live_archive.config import TARGETS

SOCKET_PATH = "/tmp/ipc/ig_live_trigger.sock"

log = logging.getLogger("ipc_server")


def _targets_from_event(event_data: dict) -> list[str]:
    raw_target = event_data.get("target")
    if isinstance(raw_target, list):
        targets = [str(item).strip() for item in raw_target]
    elif isinstance(raw_target, str) and raw_target.strip():
        targets = [item.strip() for item in raw_target.split(",")]
    else:
        targets = TARGETS

    return [target for target in targets if target]


def _enqueue_download(
    target: str,
    live_identifier: str | None = None,
    trigger_source: str = "fbns",
) -> None:
    from live_archive.tasks import enqueue_or_run_live_task

    enqueue_or_run_live_task(target, live_identifier=live_identifier, trigger_source=trigger_source)

async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        data = await reader.readline()
        if not data:
            return

        message = data.decode("utf-8").strip()
        log.info("Recebido evento IPC: %s", message)

        event_data = json.loads(message)

        if event_data.get("event") == "LIVE_START":
            targets = _targets_from_event(event_data)
            live_identifier = event_data.get("live_identifier") or event_data.get("broadcast_id")
            if live_identifier is not None:
                live_identifier = str(live_identifier)
            for target in targets:
                log.info("Enfileirando download da live de %s via IPC...", target)
                _enqueue_download(target, live_identifier=live_identifier, trigger_source="fbns")

    except Exception as e:
        log.error("Erro ao processar mensagem IPC: %s", e)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

async def start_ipc_server():
    # Garantir que o diretorio do socket existe
    os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)

    if os.path.exists(SOCKET_PATH):
        try:
            os.remove(SOCKET_PATH)
        except OSError:
            pass

    server = await asyncio.start_unix_server(handle_client, path=SOCKET_PATH)

    try:
        os.chmod(SOCKET_PATH, 0o777)
    except Exception as e:
        log.warning("Nao foi possivel alterar permissoes do socket: %s", e)

    log.info("Servidor IPC escutando em %s", SOCKET_PATH)

    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(start_ipc_server())
