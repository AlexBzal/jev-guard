"""Bus de eventos para el flujo en vivo (Server-Sent Events).

Soporta dos modalidades:
1. `EventBus` local (en memoria): para desarrollo y procesos individuales.
2. `RedisEventBus` distribuido (Redis Pub/Sub): permite coordinar eventos en tiempo real
   a través de múltiples réplicas / pods en producción (Kubernetes / ECS).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from typing import Any

log = logging.getLogger(__name__)

Subscription = tuple[asyncio.AbstractEventLoop, asyncio.Queue]
DEFAULT_REDIS_CHANNEL = "jevguard:events"
RECONNECT_MIN_S = 0.5
RECONNECT_MAX_S = 10.0


class EventBus:
    """Bus de eventos en memoria."""

    def __init__(self, max_queue: int = 500):
        self._subs: set[Subscription] = set()
        self._lock = threading.Lock()
        self._max = max_queue

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> Subscription:
        sub = (loop, asyncio.Queue(maxsize=self._max))
        with self._lock:
            self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def publish(self, event: dict[str, Any]) -> None:
        self._dispatch_local(event)

    def _dispatch_local(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(self._put, queue, event)
            except RuntimeError:  # el loop ya cerró
                self.unsubscribe((loop, queue))

    @staticmethod
    def _put(queue: asyncio.Queue, event: dict[str, Any]) -> None:
        if queue.full():  # un cliente lento pierde los eventos más viejos, no frena al resto
            queue.get_nowait()
        queue.put_nowait(event)

    def close(self) -> None:
        pass


class RedisEventBus(EventBus):
    """Bus distribuido que publica y escucha eventos mediante Redis Pub/Sub."""

    def __init__(self, redis_url: str, channel: str = DEFAULT_REDIS_CHANNEL, max_queue: int = 500):
        super().__init__(max_queue=max_queue)
        import redis
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        self.channel = channel
        # Publicar ocurre dentro de cada decisión: si Redis no responde, debe fallar pronto y no frenar al agente.
        self.redis_client = redis.Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=0.5,
                                                 socket_timeout=0.5, retry=Retry(NoBackoff(), 1))
        self._stop_event = threading.Event()
        self._sub_thread = threading.Thread(
            target=self._listen_redis, daemon=True, name="redis-sse-listener"
        )
        self._sub_thread.start()

    def _listen_redis(self) -> None:
        """Escucha hasta que se cierre el bus. Si la conexión se corta, vuelve a suscribirse con espera creciente."""
        wait = RECONNECT_MIN_S
        while not self._stop_event.is_set():
            pubsub = None
            try:
                pubsub = self.redis_client.pubsub()
                pubsub.subscribe(self.channel)
                while not self._stop_event.is_set():
                    message = pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    wait = RECONNECT_MIN_S  # la conexión responde
                    if message and message.get("type") == "message" and message.get("data"):
                        self._deliver(message["data"])
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                log.warning("Se perdió la conexión con Redis Pub/Sub (%s). Reintento en %.1f s.", exc, wait)
                self._stop_event.wait(wait)
                wait = min(wait * 2, RECONNECT_MAX_S)
            finally:
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except Exception:
                        pass

    def _deliver(self, data: str) -> None:
        try:
            self._dispatch_local(json.loads(data))
        except Exception as exc:
            log.error("Error al procesar mensaje de Redis: %s", exc)

    def publish(self, event: dict[str, Any]) -> None:
        payload = json.dumps(event, ensure_ascii=False, default=str)
        try:
            self.redis_client.publish(self.channel, payload)
        except Exception as exc:
            log.warning("Fallo al publicar en Redis (%s). Despachando localmente.", exc)
            self._dispatch_local(event)

    def close(self) -> None:
        self._stop_event.set()
        try:
            self.redis_client.close()
        except Exception:
            pass


def make_event_bus(redis_url: str | None = None, max_queue: int = 500) -> EventBus:
    """Crea un EventBus distribuido si hay URL de Redis configurada, o local en caso contrario."""
    url = redis_url or os.environ.get("JEV_GUARD_REDIS_URL") or os.environ.get("REDIS_URL")
    if url:
        try:
            return RedisEventBus(url, max_queue=max_queue)
        except Exception as exc:
            log.warning("No se pudo conectar a Redis (%s). Operando en modo local.", exc)
    return EventBus(max_queue=max_queue)
