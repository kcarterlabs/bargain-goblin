"""ntfy (ntfy.sh or self-hosted) notifier.

Publishes as JSON to the server root (https://docs.ntfy.sh/publish/#publish-as-json)
instead of using Title/Tags headers, because headers can't carry non-Latin-1 text and
product titles often contain characters like "™".
"""

from __future__ import annotations

from typing import Any

import httpx

from bargain_goblin.config import Ntfy
from bargain_goblin.notify.base import DeliveryError, Message
from bargain_goblin.retry import is_retryable_status, retry_after_seconds

_PRIORITY = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5, "urgent": 5}


def _priority(value: str) -> int:
    return int(value) if value.isdigit() else _PRIORITY[value]


def split_topic_url(url: str) -> tuple[str, str]:
    """https://ntfy.sh/my-topic -> ("https://ntfy.sh", "my-topic")."""
    parsed = httpx.URL(url)
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        raise ValueError("ntfy URL must include a topic, e.g. https://ntfy.sh/<topic>")
    topic = parts[-1]
    base_path = "/".join(parts[:-1])
    base = str(parsed.copy_with(path="/" + base_path if base_path else "/", query=None))
    return base.rstrip("/"), topic


class NtfyNotifier:
    name = "ntfy"

    def __init__(self, cfg: Ntfy, client: httpx.AsyncClient):
        self._base, self._topic = split_topic_url(str(cfg.url))
        self._cfg = cfg
        self._client = client

    def _payload(self, message: Message) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "topic": self._topic,
            "title": message.title,
            "message": message.body,
            "priority": _priority(message.priority or self._cfg.priority),
            "tags": list(message.tags or self._cfg.tags),
        }
        if message.click_url:
            payload["click"] = message.click_url
        return payload

    async def send(self, message: Message) -> None:
        headers = {}
        if self._cfg.token:
            headers["Authorization"] = f"Bearer {self._cfg.token}"
        try:
            resp = await self._client.post(
                self._base + "/", json=self._payload(message), headers=headers
            )
        except httpx.TimeoutException as exc:
            raise DeliveryError(f"ntfy timeout: {type(exc).__name__}", retryable=True) from exc
        except httpx.TransportError as exc:
            raise DeliveryError(
                f"ntfy network error: {type(exc).__name__}", retryable=True
            ) from exc
        if resp.is_success:
            return
        # Never include the URL in errors: the topic name is the secret.
        raise DeliveryError(
            f"ntfy returned HTTP {resp.status_code}",
            retryable=is_retryable_status(resp.status_code),
            retry_after=retry_after_seconds(resp),
        )
