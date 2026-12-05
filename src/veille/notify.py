"""Envoi des notifications, derrière une interface `Notifier` commune.

Le pipeline ne connaît que `Notifier.send(Notification)` : ajouter un canal (Telegram,
Discord, e-mail…) revient à écrire une classe de plus et à l'enregistrer dans
`build_notifiers`, sans toucher au reste.
"""

from __future__ import annotations

import sys
from typing import Protocol, TextIO

import httpx
from pydantic import BaseModel, ConfigDict, Field
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from veille.settings import Settings


class Notification(BaseModel):
    """Message indépendant du canal."""

    model_config = ConfigDict(frozen=True)

    title: str
    body: str
    priority: int = Field(default=3, ge=1, le=5)  # échelle ntfy : 1 = min, 5 = urgent
    tags: list[str] = Field(default_factory=list)  # noms d'emoji ntfy, ex. "rotating_light"
    click_url: str | None = None  # lien ouvert quand on touche la notification
    links: list[str] = Field(default_factory=list, max_length=3)  # liens sources affichés


class Notifier(Protocol):
    name: str

    async def send(self, msg: Notification) -> None: ...


class NotifierConfigError(RuntimeError):
    """Un canal activé est mal configuré (ex. NTFY_TOPIC manquant)."""


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


def _render_body(msg: Notification) -> str:
    if not msg.links:
        return msg.body
    return msg.body + "\n\n" + "\n".join(f"🔗 {link}" for link in msg.links)


class NtfyNotifier:
    """Publie sur un topic ntfy (ntfy.sh ou serveur auto-hébergé).

    On utilise la publication JSON (`POST <serveur>/` avec `topic`, `title`, `priority`,
    `tags`, `click`) plutôt que les en-têtes HTTP `Title`/`Tags`/… : les en-têtes HTTP
    n'acceptent que de l'ASCII, alors que nos titres contiennent des accents et des emojis.
    Les champs sont exactement les mêmes.
    """

    name = "ntfy"

    def __init__(
        self,
        server: str,
        topic: str,
        token: str | None = None,
        *,
        user_agent: str = "ai-watchtower",
        client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
    ) -> None:
        if not topic:
            raise NotifierConfigError("NTFY_TOPIC est vide")
        self._url = server.rstrip("/") + "/"
        self._topic = topic
        self._headers = {"User-Agent": user_agent}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        self._client = client
        self._timeout = timeout

    def payload(self, msg: Notification) -> dict[str, object]:
        data: dict[str, object] = {
            "topic": self._topic,
            "title": msg.title,
            "message": _render_body(msg),
            "priority": msg.priority,
        }
        if msg.tags:
            data["tags"] = msg.tags
        if msg.click_url:
            data["click"] = msg.click_url
        return data

    @retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, max=8),
        reraise=True,
    )
    async def send(self, msg: Notification) -> None:
        payload = self.payload(msg)
        if self._client is not None:
            resp = await self._client.post(self._url, json=payload, headers=self._headers)
        else:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(self._url, json=payload, headers=self._headers)
        resp.raise_for_status()


class ConsoleNotifier:
    """Affiche les notifications dans le terminal (`--dry-run`, développement)."""

    name = "console"

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    async def send(self, msg: Notification) -> None:
        stream = self._stream or sys.stdout
        tags = " ".join(f"[{t}]" for t in msg.tags)
        lines = [
            "─" * 60,
            f"🔔 P{msg.priority} {tags} {msg.title}".rstrip(),
            _render_body(msg),
        ]
        if msg.click_url:
            lines.append(f"(clic → {msg.click_url})")
        print("\n".join(lines), file=stream, flush=True)


def build_notifiers(settings: Settings, *, dry_run: bool = False) -> list[Notifier]:
    """Construit les canaux activés dans config.toml. En dry-run : la console uniquement."""
    if dry_run:
        return [ConsoleNotifier()]

    notifiers: list[Notifier] = []
    for channel in dict.fromkeys(settings.notify.channels):  # dédoublonne en gardant l'ordre
        match channel:
            case "ntfy":
                if not settings.ntfy_topic:
                    raise NotifierConfigError(
                        "Le canal ntfy est activé mais NTFY_TOPIC n'est pas défini"
                    )
                token = settings.ntfy_token.get_secret_value() if settings.ntfy_token else None
                notifiers.append(
                    NtfyNotifier(
                        settings.ntfy_server,
                        settings.ntfy_topic,
                        token,
                        user_agent=settings.http_user_agent,
                    )
                )
            case "console":
                notifiers.append(ConsoleNotifier())
    return notifiers
