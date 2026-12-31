"""Forward current, authorized repair evidence only after Evolution accepts the text."""

import base64
import binascii
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock

import requests

TEXT_URL = "https://evo.caldasindica.com/message/sendText/solar-teste"
MEDIA_URL = "https://evo.caldasindica.com/message/sendMedia/solar-teste"
TOOL_NAME = "registrar_manutencao_crcn"
_current = ContextVar("maintenance_turn", default=None)


@dataclass
class Turn:
    files: tuple
    active: bool = True
    lock: Lock = field(default_factory=Lock)
    result: str | None = None


@contextmanager
def attachment_scope(files):
    turn = Turn(tuple(files or ()))
    token = _current.set(turn)
    try:
        yield
    finally:
        turn.active = False
        turn.files = ()
        _current.reset(token)


def _photos(files):
    seen = set()
    for item in files:
        mime = item.content_type.split(";")[0].strip().lower()
        if not mime.startswith("image/"):
            continue
        if len(item.data) > 7_000_000:
            yield None
            continue
        try:
            raw = base64.b64decode(item.data, validate=True)
        except (ValueError, binascii.Error):
            yield None
            continue
        valid = (
            mime == "image/jpeg"
            and raw.startswith(b"\xff\xd8\xff")
            and raw.endswith(b"\xff\xd9")
        ) or (
            mime == "image/png"
            and raw.startswith(b"\x89PNG\r\n\x1a\n")
            and raw.endswith(b"IEND\xaeB\x60\x82")
        )
        if not valid:
            yield None
            continue
        digest = hashlib.sha256(raw).digest()
        if digest not in seen:
            seen.add(digest)
            yield (mime, item.data)


def _post(url, headers, body):
    try:
        response = requests.post(
            url, headers=headers, json=body, timeout=10, allow_redirects=False
        )
        if response.status_code not in (200, 201, 202):
            return None
        payload = response.json()
        if (
            not isinstance(payload, dict)
            or payload.get("error")
            or payload.get("status") in ("ERROR", "FAILED")
        ):
            return None
        key = payload.get("key")
        if (
            isinstance(key, dict)
            and key.get("remoteJid") == body["number"]
            and key.get("fromMe") is True
        ):
            return key.get("id")
    except (requests.RequestException, ValueError):
        return None


def register(endpoint, headers, number, text, include_photos):
    turn = _current.get()
    if (
        turn is None
        or not turn.active
        or endpoint != TEXT_URL
        or not isinstance(number, str)
        or not number.endswith("@g.us")
        or not number[:-5].isdigit()
        or not headers.get("apikey")
        or not isinstance(text, str)
        or not text.strip()
    ):
        return json.dumps({"error": "invalid_maintenance_request"})
    with turn.lock:
        if turn.result is not None:
            return turn.result
        turn.result = json.dumps({"error": "unconfirmed", "retry": False})
        auth = {"apikey": headers["apikey"]}
        message_id = _post(TEXT_URL, auth, {"number": number, "text": text})
        if not message_id:
            return turn.result
        accepted = skipped = attempts = 0
        if include_photos is True:
            for photo in _photos(turn.files):
                if photo is None or attempts >= 3:
                    skipped += 1
                    continue
                attempts += 1
                mime, data = photo
                receipt = _post(
                    MEDIA_URL,
                    auth,
                    {
                        "number": number,
                        "mediatype": "image",
                        "mimetype": mime,
                        "media": data,
                        "caption": "Foto da solicitação de manutenção",
                        "quoted": {
                            "key": {
                                "id": message_id,
                                "remoteJid": number,
                                "fromMe": True,
                            },
                            "message": {"conversation": text},
                        },
                    },
                )
                if receipt:
                    accepted += 1
                else:
                    skipped += 1
        turn.result = json.dumps(
            {
                "text_accepted": True,
                "photos_accepted": accepted,
                "photos_unconfirmed": skipped,
                "retry": False,
                "delivery_confirmed": False,
            }
        )
        return turn.result
