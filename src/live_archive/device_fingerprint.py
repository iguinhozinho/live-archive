from __future__ import annotations

import hashlib
import random
import uuid
from typing import Any

# Pool de 5 dispositivos Android reais com hardware correlacionado corretamente
HARDWARE_POOL = [
    {
        "manufacturer": "samsung",
        "model": "SM-G998B",
        "android_version": 30,
        "android_release": "11",
        "device": "p3s",
        "cpu": "exynos2100",
        "resolution": "1440x3200",
        "dpi": "515dpi"
    },
    {
        "manufacturer": "google",
        "model": "Pixel 6 Pro",
        "android_version": 31,
        "android_release": "12",
        "device": "raven",
        "cpu": "tensor",
        "resolution": "1440x3120",
        "dpi": "512dpi"
    },
    {
        "manufacturer": "OnePlus",
        "model": "IN2023",
        "android_version": 30,
        "android_release": "11",
        "device": "OnePlus8Pro",
        "cpu": "qcom",
        "resolution": "1440x3168",
        "dpi": "513dpi"
    },
    {
        "manufacturer": "Xiaomi",
        "model": "M2102K1G",
        "android_version": 31,
        "android_release": "12",
        "device": "star",
        "cpu": "qcom",
        "resolution": "1440x3200",
        "dpi": "515dpi"
    },
    {
        "manufacturer": "samsung",
        "model": "SM-S908B",
        "android_version": 32,
        "android_release": "12",
        "device": "b0s",
        "cpu": "exynos2200",
        "resolution": "1440x3088",
        "dpi": "500dpi"
    }
]

def _deterministic_uuid(seed: str) -> str:
    """Gera um UUID v4 de forma determinística baseado na seed fornecida."""
    m = hashlib.md5()
    m.update(seed.encode("utf-8"))
    hex_digest = m.hexdigest()
    # Formata como UUID v4
    return f"{hex_digest[:8]}-{hex_digest[8:12]}-4{hex_digest[13:16]}-a{hex_digest[17:20]}-{hex_digest[20:32]}"

def generate_deterministic_fingerprint(username: str) -> dict[str, Any]:
    """
    Gera device_settings e uuids únicos e persistentes para uma conta específica.
    Usa um hash SHA256 do username como seed global.
    """
    seed = hashlib.sha256(username.encode("utf-8")).hexdigest()

    # Criamos um gerador randomico deterministico
    rng = random.Random(seed)

    # Selecionar dispositivo
    hw = rng.choice(HARDWARE_POOL)

    # Gerar UUIDs consistentes
    phone_id = _deterministic_uuid(f"{seed}_phone_id")
    uuid_val = _deterministic_uuid(f"{seed}_uuid")
    client_session_id = _deterministic_uuid(f"{seed}_client_session_id")
    advertising_id = _deterministic_uuid(f"{seed}_advertising_id")
    device_id = f"android-{_deterministic_uuid(seed)[:16]}"

    # Construir Android App Version
    app_version = "314.0.0.32.115"
    version_code = "444458316"

    user_agent = (
        f"Instagram {app_version} Android ({hw['android_version']}/{hw['android_release']}; "
        f"{hw['dpi']}; {hw['resolution']}; {hw['manufacturer']}; {hw['model']}; "
        f"{hw['device']}; {hw['cpu']}; en_US; {version_code})"
    )

    return {
        "device_settings": {
            "app_version": app_version,
            "android_version": hw["android_version"],
            "android_release": hw["android_release"],
            "dpi": hw["dpi"],
            "resolution": hw["resolution"],
            "manufacturer": hw["manufacturer"],
            "device": hw["device"],
            "model": hw["model"],
            "cpu": hw["cpu"],
            "version_code": version_code,
        },
        "user_agent": user_agent,
        "uuids": {
            "phone_id": phone_id,
            "uuid": uuid_val,
            "client_session_id": client_session_id,
            "advertising_id": advertising_id,
            "device_id": device_id,
        }
    }
