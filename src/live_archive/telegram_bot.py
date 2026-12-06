#!/usr/bin/env python3
"""Ponto de entrada do bot Telegram (servico dedicado)."""

from live_archive.notifier import run_bot_forever

if __name__ == "__main__":
    run_bot_forever()
