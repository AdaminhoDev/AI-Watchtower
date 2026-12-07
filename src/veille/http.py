"""Client HTTP partagé par les collecteurs.

- `User-Agent` explicite, délai d'attente, 3 essais avec backoff exponentiel (tenacity)
  sur les erreurs réseau, 429 et 5xx ; jamais sur les autres 4xx, qui ne s'arrangeront pas ;
- respect de `robots.txt` pour les pages et flux de sites web (pas pour les API).
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


_DISALLOW_ALL = ["User-agent: *", "Disallow: /"]


class RobotsDisallowedError(RuntimeError):
    """`robots.txt` interdit cette URL : on ne la récupère pas."""


class Http:
    def __init__(self, client: httpx.AsyncClient, user_agent: str) -> None:
        self._client = client
        self.user_agent = user_agent
        self._robots: dict[str, RobotFileParser] = {}

    @retry(
        retry=retry_if_exception(is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, max=8),
        reraise=True,
    )
    async def _get(
        self,
        url: str,
        params: Mapping[str, str | int] | None,
        headers: Mapping[str, str] | None,
    ) -> httpx.Response:
        resp = await self._client.get(
            url,
            params=params,
            headers={"User-Agent": self.user_agent, **(headers or {})},
            follow_redirects=True,
        )
        resp.raise_for_status()
        return resp

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
        check_robots: bool = False,
    ) -> httpx.Response:
        if check_robots and not await self.allowed(url):
            raise RobotsDisallowedError(f"robots.txt interdit {url}")
        return await self._get(url, params, headers)

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        parser = self._robots.get(origin)
        if parser is None:
            parser = await self._load_robots(origin)
            self._robots[origin] = parser
        return parser.can_fetch(self.user_agent, url)

    async def _load_robots(self, origin: str) -> RobotFileParser:
        """Règles de la RFC 9309 : 4xx = tout est permis ; 5xx ou injoignable = rien ne l'est."""
        lines: list[str]
        try:
            resp = await self._get(f"{origin}/robots.txt", None, None)
            lines = resp.text.splitlines()
        except httpx.HTTPStatusError as exc:
            lines = [] if exc.response.status_code < 500 else _DISALLOW_ALL
        except httpx.TransportError:
            lines = _DISALLOW_ALL
        parser = RobotFileParser()
        parser.parse(lines)
        return parser
