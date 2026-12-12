from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import redis.asyncio as aioredis
from redis.exceptions import RedisError, ResponseError


class RedisUnavailableError(Exception):
    """Выбрасывается при недоступности Redis (для возврата HTTP 503 в API)."""


@dataclass(slots=True)
class StreamEvent:
    message_id: str
    payload: dict[str, Any]


class RedisClient:
    """Асинхронный клиент Redis: очередь событий (at-least-once) и кэш срезов."""

    def __init__(
        self,
        redis_url: str,
        default_cache_ttl: int = 300,
        stream_name: str = "analytics:events",
        consumer_group: str = "analytics-workers",
    ) -> None:
        self._redis_url = redis_url
        self._default_cache_ttl = default_cache_ttl
        self._stream_name = stream_name
        self._consumer_group = consumer_group
        self._client: aioredis.Redis | None = None

    @classmethod
    def from_existing(
        cls,
        client: aioredis.Redis,
        *,
        default_cache_ttl: int = 300,
        stream_name: str = "analytics:events",
        consumer_group: str = "analytics-workers",
    ) -> RedisClient:
        """Создаёт обёртку RedisClient поверх уже инициализированного клиента redis.asyncio."""
        wrapper = cls(
            redis_url="",
            default_cache_ttl=default_cache_ttl,
            stream_name=stream_name,
            consumer_group=consumer_group,
        )
        wrapper._client = client
        return wrapper

    async def connect(self) -> None:
        try:
            self._client = aioredis.from_url(
                self._redis_url,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=5,
            )
            await self._client.ping()
        except RedisError as exc:
            raise RedisUnavailableError(f"Redis connection failed: {exc}") from exc

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            raise RedisUnavailableError("Redis client is not connected")
        return self._client

    @staticmethod
    def _decode_event_payload(raw: str) -> dict[str, Any]:
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                return decoded
            return {"__invalid_json__": True, "raw": raw}
        except json.JSONDecodeError:
            return {"__invalid_json__": True, "raw": raw}

    async def ensure_consumer_group(self, stream: str | None = None) -> None:
        client = self._get_client()
        target_stream = stream or self._stream_name
        try:
            await client.xgroup_create(
                name=target_stream,
                groupname=self._consumer_group,
                id="0",
                mkstream=True,
            )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise RedisUnavailableError(f"Failed to create consumer group: {exc}") from exc
        except RedisError as exc:
            raise RedisUnavailableError(f"Redis error on group create: {exc}") from exc

    async def publish_event(
        self,
        payload: dict[str, Any],
        stream: str | None = None,
    ) -> str:
        client = self._get_client()
        target_stream = stream or self._stream_name
        try:
            return await client.xadd(
                target_stream,
                {"data": json.dumps(payload, ensure_ascii=False)},
            )
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to publish event: {exc}") from exc

    async def read_events(
        self,
        consumer_name: str,
        count: int = 10,
        block_ms: int = 1000,
        stream: str | None = None,
    ) -> list[StreamEvent]:
        client = self._get_client()
        target_stream = stream or self._stream_name
        try:
            response = await client.xreadgroup(
                groupname=self._consumer_group,
                consumername=consumer_name,
                streams={target_stream: ">"},
                count=count,
                block=block_ms,
            )
            return self._parse_stream_messages(response)
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to read events: {exc}") from exc

    async def ack_event(
        self,
        message_id: str,
        stream: str | None = None,
    ) -> int:
        client = self._get_client()
        target_stream = stream or self._stream_name
        try:
            return await client.xack(target_stream, self._consumer_group, message_id)
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to ack event {message_id}: {exc}") from exc

    async def reclaim_stale_events(
        self,
        consumer_name: str,
        min_idle_time_ms: int = 60_000,
        count: int = 10,
        stream: str | None = None,
    ) -> list[StreamEvent]:
        """Забирает неподтверждённые сообщения упавших воркеров для повторной обработки."""
        client = self._get_client()
        target_stream = stream or self._stream_name
        try:
            _next_id, messages, _deleted = await client.xautoclaim(
                name=target_stream,
                groupname=self._consumer_group,
                consumername=consumer_name,
                min_idle_time=min_idle_time_ms,
                start_id="0-0",
                count=count,
            )
            events: list[StreamEvent] = []
            for msg_id, fields in messages:
                raw = fields.get("data", "{}")
                events.append(
                    StreamEvent(
                        message_id=msg_id,
                        payload=self._decode_event_payload(raw),
                    )
                )
            return events
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to reclaim stale events: {exc}") from exc

    @classmethod
    def _parse_stream_messages(cls, response: list[Any]) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        if not response:
            return events
        for _stream_key, messages in response:
            for msg_id, fields in messages:
                raw = fields.get("data", "{}")
                events.append(
                    StreamEvent(
                        message_id=msg_id,
                        payload=cls._decode_event_payload(raw),
                    )
                )
        return events

    async def get_cache(self, key: str) -> Any | None:
        client = self._get_client()
        try:
            raw = await client.get(key)
            return json.loads(raw) if raw is not None else None
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to read cache key '{key}': {exc}") from exc

    async def set_cache(
        self,
        key: str,
        value: Any,
        ttl: int | None = None,
    ) -> None:
        client = self._get_client()
        expire_seconds = self._default_cache_ttl if ttl is None else ttl
        try:
            serialized = json.dumps(value, ensure_ascii=False)
            await client.set(key, serialized, ex=expire_seconds)
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to write cache key '{key}': {exc}") from exc

    async def invalidate_cache(self, *keys: str) -> int:
        if not keys:
            return 0
        client = self._get_client()
        try:
            return await client.delete(*keys)
        except RedisError as exc:
            raise RedisUnavailableError(f"Failed to invalidate cache keys: {exc}") from exc

    async def invalidate_by_pattern(self, pattern: str) -> int:
        client = self._get_client()
        deleted = 0
        try:
            keys = [key async for key in client.scan_iter(match=pattern)]
            if keys:
                deleted = await client.delete(*keys)
            return deleted
        except RedisError as exc:
            raise RedisUnavailableError(
                f"Failed to invalidate cache pattern '{pattern}': {exc}"
            ) from exc
