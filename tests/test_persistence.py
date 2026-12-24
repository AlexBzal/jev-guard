"""Pruebas de persistencia y bus de eventos distribuido (PostgreSQL y Redis)."""
import asyncio
import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from guard.events import EventBus, RedisEventBus, make_event_bus
from guard.models import Decision, Route, Tier, Verdict
from guard.store import DecisionStore, PostgresDecisionStore, SqliteDecisionStore, make_store

NOW_STR = "2026-10-31T12:00:00Z"


def dummy_decision(dec_id: str = "dec_test1", verdict: Verdict = Verdict.ALLOW, status: str = "final") -> Decision:
    return Decision(
        decision_id=dec_id,
        action_id="act_test1",
        agent_id="agente-test",
        action_type="email.send",
        tier=Tier.LOW,
        verdict=verdict,
        route=Route.JEV,
        status=status,
        final_verdict=verdict.value if status == "final" else None,
        risk=0.1,
        latency_ms=45.0,
        input_tokens=500,
        cost_usd=0.0001,
        llm_used=False,
    )


def test_make_store_sqlite_default():
    store = make_store(":memory:")
    assert isinstance(store, SqliteDecisionStore)

    d = dummy_decision()
    store.save(d, {"to": ["test@example.com"]})

    fetched = store.get("dec_test1")
    assert fetched is not None
    assert fetched["decision_id"] == "dec_test1"
    assert fetched["action"]["to"] == ["test@example.com"]

    rows = store.list(verdict="allow")
    assert len(rows) == 1
    assert rows[0]["decision_id"] == "dec_test1"

    all_data = store.all_rows()
    assert len(all_data) == 1

    # Revisión humana
    d_held = dummy_decision("dec_held", verdict=Verdict.HOLD, status="pending_review")
    store.save(d_held, {"task": "revisar"})
    assert len(store.list(status="pending_review")) == 1

    resolved = store.resolve_review("dec_held", approve=True, reviewer="carlos", note="aprobado")
    assert resolved["status"] == "final"
    assert resolved["final_verdict"] == "allow"
    assert resolved["reviewer"] == "carlos"

    # Etiquetado
    labeled = store.label("dec_test1", safe=True, reviewer="auditor", note="verificado")
    assert labeled["label_safe"] is True

    store.clear()
    assert store.get("dec_test1") is None
    store.close()


def test_make_store_postgres_detection():
    with patch("guard.store.PostgresDecisionStore._init_db"):
        with patch("psycopg_pool.ConnectionPool"):
            store = make_store("postgresql://user:pass@localhost:5432/testdb")
            assert isinstance(store, PostgresDecisionStore)
            store.close()


@pytest.mark.anyio
async def test_event_bus_local():
    bus = make_event_bus(redis_url=None)
    assert isinstance(bus, EventBus)
    assert not isinstance(bus, RedisEventBus)

    loop = asyncio.get_running_loop()
    sub = bus.subscribe(loop)
    assert bus.subscribers == 1

    event = {"type": "decision", "decision_id": "dec_123"}
    bus.publish(event)

    received = await asyncio.wait_for(sub[1].get(), timeout=2.0)
    assert received == event

    bus.unsubscribe(sub)
    assert bus.subscribers == 0
    bus.close()


@pytest.mark.anyio
async def test_redis_event_bus_mocked():
    mock_redis = MagicMock()
    mock_pubsub = MagicMock()
    mock_redis.pubsub.return_value = mock_pubsub

    test_event = {"type": "decision", "source": "redis_test"}
    start_delivering = threading.Event()
    delivered = False
    stop_gate = threading.Event()

    def fake_get_message(ignore_subscribe_messages=True, timeout=1.0):
        nonlocal delivered
        if not start_delivering.is_set():
            start_delivering.wait(0.05)
            return None
        if not delivered:
            delivered = True
            return {"type": "message", "data": json.dumps(test_event)}
        stop_gate.wait(0.05)
        return None

    mock_pubsub.get_message.side_effect = fake_get_message

    with patch("redis.Redis.from_url", return_value=mock_redis):
        bus = RedisEventBus("redis://localhost:6379/0", channel="jevguard:events")
        assert isinstance(bus, RedisEventBus)

        loop = asyncio.get_running_loop()
        sub = bus.subscribe(loop)

        # 1. Verificar publicación
        bus.publish({"type": "ping"})
        mock_redis.publish.assert_called_with("jevguard:events", '{"type": "ping"}')

        # 2. Habilitar entrega una vez que el suscriptor está registrado
        start_delivering.set()
        received = await asyncio.wait_for(sub[1].get(), timeout=3.0)
        assert received == test_event

        bus.unsubscribe(sub)
        bus.close()
        stop_gate.set()


def _wait(condition, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_redis_listener_reconnects_after_a_drop(monkeypatch):
    monkeypatch.setattr("guard.events.RECONNECT_MIN_S", 0.01)
    broken, healthy = MagicMock(), MagicMock()
    broken.get_message.side_effect = ConnectionError("corte")
    messages = [{"type": "message", "data": "no es json"}, {"type": "message", "data": json.dumps({"n": 1})}]
    healthy.get_message.side_effect = lambda **_: messages.pop(0) if messages else time.sleep(0.01)
    client = MagicMock()
    client.pubsub.side_effect = [broken, ConnectionError("sigue caído"), healthy]
    got = []
    with patch("redis.Redis.from_url", return_value=client), \
            patch.object(RedisEventBus, "_dispatch_local", lambda self, event: got.append(event)):
        bus = RedisEventBus("redis://localhost:6379/0")
        assert _wait(lambda: got == [{"n": 1}])
        healthy.subscribe.assert_called_with("jevguard:events")
        bus.close()
        bus._sub_thread.join(2)
        assert not bus._sub_thread.is_alive()
