import asyncio
import json
import logging
import os
from live_archive.fbns_listener import delivery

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
    from live_archive.tasks import process_live_task

    process_live_task.apply_async(args=(target, live_identifier, trigger_source), retry=False)


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        data = await reader.readline()
        if not data:
            return

        message = data.decode("utf-8").strip()
        event_data = json.loads(message)

        if event_data.get("target") not in TARGETS:
            return
        await asyncio.to_thread(delivery.accept, SOCKET_PATH, event_data, _enqueue_download)
        log.info("Evento confirmado pela fila local.")
        writer.write(b"1")
        await writer.drain()
    except Exception as exc:
        log.error("Erro ao processar mensagem IPC (%s).", type(exc).__name__)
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

    os.chmod(SOCKET_PATH, 0o600)
    log.info("Servidor IPC escutando em %s", SOCKET_PATH)

    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(start_ipc_server())
