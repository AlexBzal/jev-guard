"""Patrón Circuit Breaker para clientes de APIs externas (TypeSafe AI, Claude, etc.).

Previene el agotamiento de recursos y la acumulación de latencia cuando un servicio externo
experimenta una caída prolongada, permitiendo que el sistema falle rápido (fail-fast)
y active las políticas de degradación configuradas.
"""
from __future__ import annotations

import logging
import threading
import time
from enum import Enum
from typing import Any, Callable

log = logging.getLogger(__name__)


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerOpenError(RuntimeError):
    """Lanzada cuando una llamada es rechazada inmediatamente porque el circuito está abierto."""
    pass


class CircuitBreaker:
    """Implementación segura para hilos del patrón Circuit Breaker."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        half_open_success_threshold: int = 1,
        name: str = "default",
    ):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_success_threshold = half_open_success_threshold
        self.name = name

        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time = 0.0
        self._lock = threading.Lock()

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._check_half_open_transition()
            return self._state

    def _check_half_open_transition(self) -> None:
        """Si el circuito está abierto y el tiempo de recuperación expiró, pasa a HALF_OPEN."""
        if self._state == CircuitState.OPEN:
            elapsed = time.monotonic() - self._last_failure_time
            if elapsed >= self.recovery_timeout:
                self._state = CircuitState.HALF_OPEN
                self._success_count = 0
                log.info(
                    "Circuit Breaker '%s': expiró el tiempo de espera (%.1fs). Transición a HALF_OPEN para llamada de prueba.",
                    self.name,
                    elapsed,
                )

    def can_execute(self) -> bool:
        """Verifica si la petición puede proceder o si el circuito debe frenarla inmediatamente."""
        with self._lock:
            self._check_half_open_transition()
            if self._state == CircuitState.CLOSED or self._state == CircuitState.HALF_OPEN:
                return True
            return False

    def record_success(self) -> None:
        """Registra una llamada exitosa."""
        with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self.half_open_success_threshold:
                    self._state = CircuitState.CLOSED
                    self._failure_count = 0
                    self._success_count = 0
                    log.info("Circuit Breaker '%s': llamada de prueba exitosa. Circuito CERRADO (restablecido).", self.name)
            elif self._state == CircuitState.CLOSED:
                self._failure_count = 0

    def record_failure(self) -> None:
        """Registra un fallo en la llamada al servicio externo."""
        with self._lock:
            self._last_failure_time = time.monotonic()
            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._failure_count = self.failure_threshold
                log.warning(
                    "Circuit Breaker '%s': falló la llamada de prueba en HALF_OPEN. Circuito reabierto por %.1fs.",
                    self.name,
                    self.recovery_timeout,
                )
            elif self._state == CircuitState.CLOSED:
                self._failure_count += 1
                if self._failure_count >= self.failure_threshold:
                    self._state = CircuitState.OPEN
                    log.error(
                        "Circuit Breaker '%s': alcanzado el umbral de %d fallos consecutivos. Circuito ABIERTO por %.1fs.",
                        self.name,
                        self.failure_threshold,
                        self.recovery_timeout,
                    )

    def reset(self) -> None:
        """Restablece manualmente el Circuit Breaker a estado cerrado."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._success_count = 0
            self._last_failure_time = 0.0

    def __call__(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Decorador para proteger una función con el Circuit Breaker."""
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not self.can_execute():
                raise CircuitBreakerOpenError(
                    f"Circuito abierto ({self.name}): el servicio no está disponible temporalmente. Fail-fast activado."
                )
            try:
                res = fn(*args, **kwargs)
                self.record_success()
                return res
            except Exception:
                self.record_failure()
                raise

        return wrapper
