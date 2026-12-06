from __future__ import annotations

import email
import imaplib
import re
import time
from typing import Optional

from live_archive.config import IMAP_SERVER, IMAP_USER, IMAP_PASS
from live_archive.logger import get_logger

log = get_logger("imap_resolver")

def get_code_from_email(username: str) -> Optional[str]:
    """
    Conecta ao email configurado via IMAP, procura por emails do Instagram
    (security@mail.instagram.com) não lidos (ou recentes) e extrai o código
    de 6 dígitos. Retorna o código ou None.
    """
    if not IMAP_SERVER or not IMAP_USER or not IMAP_PASS:
        log.warning("Credenciais IMAP nao configuradas no .env. Impossivel resolver challenge para %s.", username)
        return False

    log.info("Aguardando 10s para o email de desafio do Instagram chegar...")
    time.sleep(10)

    try:
        mail = imaplib.IMAP4_SSL(IMAP_SERVER)
        mail.login(IMAP_USER, IMAP_PASS)
        mail.select("inbox")

        # Procura emails do Instagram nao lidos
        status, messages = mail.search(None, '(UNSEEN FROM "security@mail.instagram.com")')
        if status != "OK":
            return False

        mail_ids = messages[0].split()
        if not mail_ids:
            # Tentar emails recentes mesmo se lidos
            status, messages = mail.search(None, '(FROM "security@mail.instagram.com")')
            mail_ids = messages[0].split()
            if not mail_ids:
                log.info("Nenhum email do Instagram encontrado.")
                return False

        # Pega o email mais recente
        latest_email_id = mail_ids[-1]
        status, msg_data = mail.fetch(latest_email_id, '(RFC822)')

        for response_part in msg_data:
            if isinstance(response_part, tuple):
                msg = email.message_from_bytes(response_part[1])

                body = ""
                if msg.is_multipart():
                    for part in msg.walk():
                        content_type = part.get_content_type()
                        if content_type == "text/plain" or content_type == "text/html":
                            try:
                                body += part.get_payload(decode=True).decode()
                            except Exception:
                                pass
                else:
                    try:
                        body = msg.get_payload(decode=True).decode()
                    except Exception:
                        pass

                # Procura 6 digitos (codigo do Instagram)
                match = re.search(r'\b(\d{6})\b', body)
                if match:
                    code = match.group(1)
                    log.info("Codigo de verificacao IMAP encontrado: %s", code)
                    return code

    except Exception as e:
        log.error("Erro ao ler email via IMAP: %s", e)

    return False

def challenge_code_handler(username, choice):
    """
    Manipulador injetado no instagrapi.
    O instagrapi passa 'choice' = ChallengeChoice.EMAIL ou SMS.
    """
    try:
        from instagrapi.mixins.challenge import ChallengeChoice
        if choice == ChallengeChoice.EMAIL:
            return get_code_from_email(username)
    except ImportError:
        # Se ChallengeChoice não for importável ou for int
        pass

    if choice == 1:
        return get_code_from_email(username)

    log.warning("O desafio do Instagram exige SMS ou metodo nao suportado via IMAP.")
    return False
