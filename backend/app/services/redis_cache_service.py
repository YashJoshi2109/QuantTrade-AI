"""
Universal Redis Cache Service for QuantTrade-AI

Unified cache-aside pattern with pub/sub for WebSocket broadcasts.
Falls back to in-memory TTLCache when Redis is unavailable.

Usage:
    from app.services.redis_cache_service import cache_service

    # Get or fetch with caching
    data = await cache_service.get_or_fetch("qt:quote:AAPL", 60, fetch_fn)

    # Publish to WebSocket channels
    await cache_service.publish("qt:ws:ideas", payload)
"""
import asyncio
import json
import logging
from typing import Any, Callable, Coroutine, Optional

logger = logging.getLogger(__name__)


class RedisCacheService:
    """Unified Redis + in-memory cache with pub/sub support."""

    def __init__(self):
        self._redis = None  # Set via init_redis()
        self._memory = None  # Lazy import of ttl_cache.cache
        self._inflight = {}  # (loop id, key) -> asyncio.Task, see get_or_fetch
        self._factory = None      # builds a new async client; lets other loops get their own
        self._home_loop = None    # loop the registered client was created on
        self._loop_clients = {}   # loop -> client, for loops other than the home loop

    def init_redis(self, redis_client, factory: Optional[Callable[[], Any]] = None) -> None:
        """Register the async Redis client. It is bound to the running loop (the
        server's). Background jobs run on another loop (app.services.async_bridge)
        and must not await it, so with a ``factory`` they get a client of their own."""
        self._redis = redis_client
        self._factory = factory
        try:
            self._home_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._home_loop = None

    def _client(self):
        """The async Redis client usable from the running loop (None: no Redis)."""
        if self._redis is None:
            return None
        if self._factory is None or self._home_loop is None:
            return self._redis
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return self._redis
        if loop is self._home_loop:
            return self._redis
        for dead in [lp for lp in self._loop_clients if lp.is_closed()]:
            self._loop_clients.pop(dead, None)
        cli = self._loop_clients.get(loop)
        if cli is None:
            cli = self._loop_clients[loop] = self._factory()
            try:
                from app.services import async_bridge
                if loop is getattr(async_bridge, "_loop", None):
                    async_bridge.on_loop_shutdown(self.aclose_loop_client)
            except Exception:  # noqa: BLE001
                pass
        return cli

    async def aclose_loop_client(self) -> None:
        """Close the client that belongs to the running (non-home) loop."""
        cli = self._loop_clients.pop(asyncio.get_running_loop(), None)
        if cli is not None:
            try:
                await (getattr(cli, "aclose", None) or cli.close)()
            except Exception:  # noqa: BLE001
                pass

    @property
    def _fallback(self):
        if self._memory is None:
            from app.services.ttl_cache import cache
            self._memory = cache
        return self._memory

    @property
    def available(self) -> bool:
        return self._redis is not None

    async def get(self, key: str) -> Optional[Any]:
        """Get from Redis, fall back to in-memory."""
        if (r := self._client()) is not None:
            try:
                raw = await r.get(key)
                if raw is not None:
                    return json.loads(raw)
            except Exception as e:
                logger.debug(f"Redis get error: {e}")
        # Fallback
        return self._fallback.get(key)

    async def set(self, key: str, value: Any, ttl: int = 60) -> None:
        """Set in both Redis and in-memory cache."""
        serialized = json.dumps(value, default=str)
        if (r := self._client()) is not None:
            try:
                await r.setex(key, ttl, serialized)
            except Exception as e:
                logger.debug(f"Redis set error: {e}")
        self._fallback.set(key, value, ttl)

    async def set_strict(self, key: str, value: Any, ttl: int = 60) -> bool:
        """Like set(), but True only when Redis really took the write (set() swallows errors)."""
        r = self._client()
        if r is None:
            return False
        try:
            await r.setex(key, ttl, json.dumps(value, default=str))
            return True
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Redis set error: {e}")
            return False

    async def get_or_fetch(
        self,
        key: str,
        ttl: int,
        fetch_fn: Callable[[], Coroutine],
    ) -> Any:
        """Cache-aside: return cached value or fetch, cache, and return.

        Single-flight: concurrent misses for the same key in this process share
        one ``fetch_fn`` call instead of each hitting the provider/DB (cache
        stampede when a hot key expires). A waiter that is cancelled does not
        cancel the shared fetch. Errors reach every waiter, as before."""
        cached = await self.get(key)
        if cached is not None:
            return cached
        loop = asyncio.get_running_loop()
        flight_key = (id(loop), key)
        task = self._inflight.get(flight_key)
        if task is None:
            async def _fill():
                result = await fetch_fn()
                if result is not None:
                    await self.set(key, result, ttl)
                return result

            task = loop.create_task(_fill())
            self._inflight[flight_key] = task
            task.add_done_callback(lambda _t: self._inflight.pop(flight_key, None))
        return await asyncio.shield(task)

    async def delete(self, key: str) -> None:
        if (r := self._client()) is not None:
            try:
                await r.delete(key)
            except Exception:
                pass
        self._fallback.delete(key)

    async def invalidate_pattern(self, pattern: str) -> int:
        """Delete all keys matching a pattern."""
        count = 0
        if (r := self._client()) is not None:
            try:
                async for key in r.scan_iter(match=pattern):
                    await r.delete(key)
                    count += 1
            except Exception as e:
                logger.debug(f"Redis invalidate error: {e}")
        count += self._fallback.clear_prefix(pattern.replace("*", ""))
        return count

    async def publish(self, channel: str, data: Any) -> None:
        """Publish message to Redis pub/sub channel for WebSocket broadcast."""
        if (r := self._client()) is not None:
            try:
                await r.publish(channel, json.dumps(data, default=str))
            except Exception as e:
                logger.debug(f"Redis publish error: {e}")

    async def subscribe(self, channel: str):
        """Subscribe to a Redis pub/sub channel. Returns async generator."""
        r = self._client()
        if r is None:
            return
        pubsub = r.pubsub()
        await pubsub.subscribe(channel)
        return pubsub


# Singleton
cache_service = RedisCacheService()
