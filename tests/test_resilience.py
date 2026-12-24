"""Pruebas de resiliencia: Circuit Breaker, reintentos con backoff y fail-fast."""
import time
from unittest.mock import MagicMock

import httpx
import pytest

from guard.circuit import CircuitBreaker, CircuitBreakerOpenError, CircuitState
from guard.jev import JevCircuitOpenError, JevError, TypeSafeJev
from guard.models import Tier, Verdict
from guard.sdk import GuardClient
from guard.service import GuardService

QUESTIONS = {"urgency": {"type": "noul"}}
VALID_RESPONSE = {
    "model": "jev-latest",
    "answers": {"urgency": {"type": "noul", "noul": 0.1}},
    "usage": {"input_tokens": 100, "output_tokens": 10},
}


def test_circuit_breaker_transitions():
    cb = CircuitBreaker(failure_threshold=3, recovery_timeout=0.2, name="test-cb")
    assert cb.state == CircuitState.CLOSED
    assert cb.can_execute() is True

    # 1. Registrar 2 fallos: aún sigue cerrado
    cb.record_failure()
    cb.record_failure()
    assert cb.state == CircuitState.CLOSED
    assert cb.can_execute() is True

    # 2. Tercer fallo: alcanza el umbral -> se abre
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert cb.can_execute() is False

    # El decorador o wrapper debe fallar rápido
    @cb
    def protected():
        return "ok"

    with pytest.raises(CircuitBreakerOpenError):
        protected()

    # 3. Esperar a que expire recovery_timeout -> pasa a HALF_OPEN
    time.sleep(0.22)
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.can_execute() is True

    # 4. Si la llamada de prueba falla en HALF_OPEN -> vuelve a OPEN
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert cb.can_execute() is False

    # 5. Esperar de nuevo -> HALF_OPEN -> prueba exitosa -> se restablece a CLOSED
    time.sleep(0.22)
    assert cb.can_execute() is True
    cb.record_success()
    assert cb.state == CircuitState.CLOSED
    assert cb.can_execute() is True


def test_typesafe_jev_retries_transient_and_succeeds():
    attempts = 0

    def mock_handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            # Falla los 2 primeros intentos con 429 y 503
            status = 429 if attempts == 1 else 503
            return httpx.Response(status, text="Rate limited / Unavailable")
        # El 3er intento tiene éxito
        return httpx.Response(200, json=VALID_RESPONSE)

    client = httpx.Client(transport=httpx.MockTransport(mock_handler))
    jev = TypeSafeJev(api_key="k", client=client, max_retries=3, retry_wait_multiplier=0.01)

    result = jev.evaluate({"x": 1}, QUESTIONS)
    assert attempts == 3
    assert result.answers["urgency"].noul == 0.1
    assert jev.circuit.state == CircuitState.CLOSED


def test_typesafe_jev_does_not_retry_client_errors():
    attempts = 0

    def mock_handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, text="Bad Request: invalid questions format")

    client = httpx.Client(transport=httpx.MockTransport(mock_handler))
    jev = TypeSafeJev(api_key="k", client=client, max_retries=3)

    with pytest.raises(JevError) as exc_info:
        jev.evaluate({"x": 1}, QUESTIONS)

    assert "400" in str(exc_info.value)
    # Debe fallar inmediatamente sin gastar reintentos en errores 4xx
    assert attempts == 1


def test_typesafe_jev_circuit_breaker_trips_and_fails_fast():
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.2, name="test-jev-cb")

    def mock_handler(request: httpx.Request):
        return httpx.Response(502, text="Bad Gateway")

    client = httpx.Client(transport=httpx.MockTransport(mock_handler))
    jev = TypeSafeJev(api_key="k", client=client, circuit_breaker=cb, max_retries=1)

    # Llamada 1: falla
    with pytest.raises(JevError):
        jev.evaluate({"x": 1}, QUESTIONS)
    assert cb.state == CircuitState.CLOSED

    # Llamada 2: falla y abre el circuito
    with pytest.raises(JevError):
        jev.evaluate({"x": 1}, QUESTIONS)
    assert cb.state == CircuitState.OPEN

    # Llamada 3: Circuito abierto -> lanza JevCircuitOpenError inmediatamente (fail-fast)
    t0 = time.perf_counter()
    with pytest.raises(JevCircuitOpenError):
        jev.evaluate({"x": 1}, QUESTIONS)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 50.0  # Menos de 50ms sin llamadas de red


def test_service_degrades_gracefully_when_circuit_open(policy, context):
    """Verifica que GuardService active la política on_jev_error sin bloquear peticiones."""
    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=10.0, name="service-jev-cb")
    cb.record_failure()  # Forzar circuito abierto

    broken_client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    broken_jev = TypeSafeJev(api_key="k", client=broken_client, circuit_breaker=cb, max_retries=1)

    service = GuardService(policy=policy, context=context, backend=broken_jev, second_opinion=False)

    from .conftest import NOW, email

    # Tier LOW: la política por defecto en defaults.yaml para on_jev_error es 'allow'
    decision = service.check(email(), now=NOW)
    assert decision.verdict == Verdict.ALLOW
    assert any("jev_error" in r.code for r in decision.reasons)


def test_retries_share_one_time_budget():
    """El SDK de los agentes espera 5 s: con JEV mudo, los reintentos juntos no pueden acercarse a eso."""
    given = []

    def silent(request: httpx.Request):
        given.append(request.extensions["timeout"]["read"])
        time.sleep(given[-1])
        raise httpx.ReadTimeout("mudo", request=request)

    jev = TypeSafeJev(api_key="k", client=httpx.Client(transport=httpx.MockTransport(silent)), timeout_s=0.2,
                      total_timeout_s=0.3, max_retries=3)
    t0 = time.perf_counter()
    with pytest.raises(JevError):
        jev.evaluate({"x": 1}, QUESTIONS)
    assert time.perf_counter() - t0 < 0.45
    assert given[0] == pytest.approx(0.2, abs=0.02) and given[1] < 0.15


def test_default_budget_leaves_room_for_the_sdk(policy):
    assert policy.jev.total_timeout_s <= GuardClient().timeout_s - 1.5
