"""Datos personales en el registro de auditoría.

Mientras una acción espera revisión se guarda completa: la persona necesita ver a quién va y qué dice.
Cuando la decisión se cierra, lo que queda en el registro y en el flujo en vivo va sin:

* correos: `ana@cliente.example` pasa a `anon-3f2a…@cliente.example`. El seudónimo es estable, así que
  se puede seguir auditando "todo lo que se le envió a esta persona" sin saber quién es.
* números largos (teléfonos, documentos, tarjetas), claves y contraseñas.
* campos personales: los marcados con `pii: true` en el perfil y los de nombre conocido (phone, nombre…).

Límite: un nombre propio dentro de un texto libre ("Hola Andrea") no se detecta.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from typing import Any, Iterable

from .facts import INLINE_EMAIL_RE, SECRET_PATTERNS

ANON_RE = re.compile(r"^anon-[0-9a-f]{12}(?:@|$)")
# Nueve dígitos o más, con separadores. No toca los que son parte de un enlace o de un código.
LONG_NUMBER_RE = re.compile(r"(?<![\w/=.\-])\+?\(?\d[\d ().\-]{7,}\d(?!\w)")
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
CURRENCY_BEFORE_RE = re.compile(r"(?:\$|€|\b(?:USD|COP|EUR|MXN))\s*$", re.IGNORECASE)
CURRENCY_AFTER_RE = re.compile(r"\s*(?:€|(?:USD|COP|EUR|MXN|pesos|d[oó]lares|euros)\b)", re.IGNORECASE)

RECIPIENT_KEYS = {"to", "cc", "bcc", "recipients"}
PERSONAL_KEYS = {"name", "full_name", "first_name", "last_name", "nombre", "nombres", "apellido", "apellidos",
                 "phone", "mobile", "telefono", "teléfono", "celular", "address", "direccion", "dirección",
                 "document_id", "cedula", "cédula", "birth_date", "fecha_nacimiento"}
# Identificadores internos y fechas: ahí un número largo no es un teléfono.
IDENTIFIER_KEYS = {"action_id", "agent_id", "decision_id", "action_type", "record_ids", "segment_id", "purpose",
                   "requested_at", "send_at", "scheduled_at", "created_at"}


class Redactor:
    def __init__(self, key: str | None = None):
        # Sin clave propia se usa una aleatoria: los seudónimos no se pueden revertir probando
        # correos conocidos, pero cambian en cada arranque y entre réplicas.
        key = key or os.environ.get("JEV_GUARD_PII_KEY") or secrets.token_hex(32)
        self._key = key.encode()

    def pseudonym(self, value: str) -> str:
        if ANON_RE.match(value):
            return value  # ya está oculto
        digest = hmac.new(self._key, value.strip().lower().encode(), hashlib.sha256).hexdigest()[:12]
        domain = value.rsplit("@", 1)[1] if INLINE_EMAIL_RE.fullmatch(value) else ""
        return f"anon-{digest}@{domain}" if domain else f"anon-{digest}"

    def text(self, text: str, personal: Iterable[str] = (), *, numbers: bool = True) -> str:
        """Oculta correos, claves y números largos, y cada aparición de los valores `personal`."""
        for pattern in SECRET_PATTERNS.values():
            text = pattern.sub("[clave oculta]", text)
        for value in sorted(set(personal), key=len, reverse=True):
            text = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", lambda _m, v=value: self.pseudonym(v), text,
                          flags=re.IGNORECASE)
        text = INLINE_EMAIL_RE.sub(lambda m: self.pseudonym(m.group(0)), text)
        return LONG_NUMBER_RE.sub(self._number, text) if numbers else text

    @staticmethod
    def _number(m: re.Match) -> str:
        raw, whole = m.group(0), m.string
        is_money = CURRENCY_BEFORE_RE.search(whole[max(0, m.start() - 6):m.start()]) or CURRENCY_AFTER_RE.match(whole, m.end())
        if sum(c.isdigit() for c in raw) < 9 or ISO_DATE_RE.search(raw) or is_money:
            return raw
        return "[número oculto]"

    def action(self, action: dict[str, Any], pii_fields: Iterable[str] = ()) -> tuple[dict[str, Any], set[str]]:
        """La acción sin datos personales, y los valores que hay que ocultar también en la decisión."""
        keys = PERSONAL_KEYS | {f.lower() for f in pii_fields}
        personal = {v for v in _personal_values(action, keys) if len(v) >= 3 and not ANON_RE.match(v)}
        return self.walk(action, personal, keys), personal

    def walk(self, obj: Any, personal: Iterable[str] = (), keys: Iterable[str] = (), key: str = "") -> Any:
        if isinstance(obj, dict):
            return {k: self.walk(v, personal, keys, str(k).lower()) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.walk(v, personal, keys, key) for v in obj]
        if key in keys and isinstance(obj, (str, int, float)) and not isinstance(obj, bool) and str(obj).strip():
            return self.pseudonym(str(obj))
        if isinstance(obj, str):
            if key in RECIPIENT_KEYS:
                return self.pseudonym(obj)
            return self.text(obj, personal, numbers=key not in IDENTIFIER_KEYS)
        return obj


def _personal_values(obj: Any, keys: set[str], key: str = "") -> Iterable[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _personal_values(v, keys, str(k).lower())
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _personal_values(v, keys, key)
    elif (key in keys or key in RECIPIENT_KEYS) and isinstance(obj, (str, int, float)) and not isinstance(obj, bool):
        yield str(obj).strip()
