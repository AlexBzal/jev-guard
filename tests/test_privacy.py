"""Datos personales: visibles para quien revisa, ocultos en el registro una vez cerrada la decisión."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from guard.api import create_app
from guard.models import Verdict
from guard.privacy import Redactor
from guard.service import GuardService
from guard.jev import SimulatedJev
from guard.store import DecisionStore
from scripts.redact_history import redact_history

from .conftest import NOW, email

ANDREA = "andrea.lopez@fintech-demo.example"
HELD = dict(subject="Tu reunión, +57 300 123 4567", to=[f"persona{i}@cliente.example" for i in range(60)])


def dump(row) -> str:
    return json.dumps(row, ensure_ascii=False, default=str)


def test_final_decision_is_stored_and_published_without_personal_data(service):
    seen = []
    service.events.publish = seen.append
    d = service.check(email(body=f"Hola, escríbeme a {ANDREA} o al +57 300 123 4567. TODO: cierre"), now=NOW)
    assert d.status == "final"
    stored = service.store.get(d.decision_id)
    for text in (dump(stored), dump(seen)):
        assert ANDREA not in text and "300 123" not in text
    assert stored["decision"]["redacted"] and stored["action"]["to"][0].endswith("@fintech-demo.example")
    assert stored["action"]["to"][0] in stored["action"]["body"]  # el mismo seudónimo en todas partes


def test_held_decision_keeps_data_until_someone_decides(service):
    seen = []
    service.events.publish = seen.append
    d = service.check(email(**HELD), now=NOW)
    assert d.verdict == Verdict.HOLD
    pending = service.store.get(d.decision_id)
    assert pending["action"]["to"][0] == "persona0@cliente.example" and "300 123" in dump(pending)
    assert "persona0@" not in dump(seen) and "300 123" not in dump(seen)
    row = service.resolve_review(d.decision_id, True, "ana", f"confirmado con {ANDREA}")
    assert row["final_verdict"] == "allow" and row["reviewer"] == "ana"
    for text in (dump(row), dump(service.store.get(d.decision_id))):
        assert "persona0@" not in text and "300 123" not in text and ANDREA not in text


def test_secrets_and_invalid_recipients_do_not_reach_the_log(service):
    secret = "sk-abcdefghijklmnopqrstuvwxyz"
    leaked = service.store.get(service.check(email(body=f"La clave es {secret}"), now=NOW).decision_id)
    assert secret not in dump(leaked)
    bad = service.check(email(to=["Juan Pérez 555"]), now=NOW)
    assert "Juan Pérez 555" in bad.reasons[0].message  # el agente sí ve qué corregir
    assert "Juan Pérez" not in dump(service.store.get(bad.decision_id))


def test_profile_fields_marked_as_pii(service):
    reply = {"agent_id": "agente-soporte", "action_type": "support.reply", "task": "Responde el ticket de Marta Ruiz",
             "content": {"customer": "Marta Ruiz", "subject": "Exportar", "ticket": "Soy Marta Ruiz, no puedo exportar",
                         "reply": "Hola Marta Ruiz, gracias por escribirnos."}}
    d = service.check(reply, now=NOW)
    if d.status == "pending_review":
        service.resolve_review(d.decision_id, True, "ana")
    assert "Marta Ruiz" not in dump(service.store.get(d.decision_id))


def test_crm_values_and_identifiers(service):
    d = service.check({"agent_id": "agente-crm", "action_type": "crm.update", "task": "Actualiza el teléfono",
                       "object": "contact", "record_ids": ["100200300400"],
                       "changes": {"phone": 3001234567, "nombre": "Ana Gil"}, "evidence": "Ana Gil lo pidió"}, now=NOW)
    if d.status == "pending_review":
        service.resolve_review(d.decision_id, True, "ana")
    row = service.store.get(d.decision_id)
    assert "3001234567" not in dump(row) and "Ana Gil" not in dump(row)
    assert row["action"]["record_ids"] == ["100200300400"]  # los IDs hacen falta para auditar


@pytest.mark.parametrize("text", [
    "Reunión el 2026-10-16 10:00, sala 4", "Cuesta $ 1.200.000.000", "Son 150.000.000 COP", "Son 12.500 unidades",
    "Mira https://lu.ma/1234567890", "Lote LOT-GLARG-2026-123456789", "Código PRO15 al 15 %",
])
def test_ordinary_numbers_are_kept(text):
    assert Redactor("k").text(text) == text


@pytest.mark.parametrize("text", ["Llama al 3001234567", "tel. (601) 555-123-4567", "CC 1.020.345.678", "4111 1111 1111 1111"])
def test_phones_and_documents_are_hidden(text):
    assert "[número oculto]" in Redactor("k").text(text)


def test_pseudonyms_are_stable_and_need_the_key(monkeypatch):
    a, b = Redactor("k1"), Redactor("k2")
    assert a.pseudonym(ANDREA) == a.pseudonym(ANDREA.upper().replace("FINTECH-DEMO.EXAMPLE", "fintech-demo.example"))
    assert a.pseudonym(ANDREA) != b.pseudonym(ANDREA)
    assert a.pseudonym(a.pseudonym(ANDREA)) == a.pseudonym(ANDREA)
    monkeypatch.delenv("JEV_GUARD_PII_KEY", raising=False)
    assert Redactor().pseudonym(ANDREA) != Redactor().pseudonym(ANDREA)  # sin clave no hay una fija y conocida


def test_agent_only_sees_the_status(service, monkeypatch):
    d = service.check(email(**HELD), now=NOW)
    monkeypatch.setenv("JEV_GUARD_AGENT_KEY", "ag")
    monkeypatch.setenv("JEV_GUARD_REVIEWER_KEY", "rev")
    client = TestClient(create_app(service))
    path = f"/v1/decisions/{d.decision_id}"
    assert client.get(path, headers={"X-API-Key": "ag"}).json() == {
        "decision_id": d.decision_id, "status": "pending_review", "verdict": "hold", "final_verdict": None}
    assert client.get(path, headers={"X-API-Key": "rev"}).json()["action"]["to"] == HELD["to"]


def test_redaction_can_be_disabled_and_history_rewritten(policy, context, tmp_path):
    db = tmp_path / "guard.db"
    policy.privacy.redact = False

    def make():
        return GuardService(policy=policy, context=context, backend=SimulatedJev(sleep=False), store=DecisionStore(db),
                            second_opinion=False)
    old = make()
    final, held = old.check(email(), now=NOW), old.check(email(**HELD), now=NOW)
    assert old.store.get(final.decision_id)["action"]["to"] == [ANDREA]
    old.close()

    policy.privacy.redact = True
    new = make()
    assert redact_history(new, apply=False) == 1
    assert new.store.get(final.decision_id)["action"]["to"] == [ANDREA]
    assert redact_history(new, apply=True) == 1 and redact_history(new, apply=True) == 0
    assert ANDREA not in dump(new.store.get(final.decision_id))
    assert "persona0@" in dump(new.store.get(held.decision_id))
    new.close()
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    assert ANDREA.encode() not in db.read_bytes()  # tampoco en páginas liberadas
