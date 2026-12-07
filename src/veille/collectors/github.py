"""Releases des SDK officiels, via l'API REST de GitHub."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from veille.http import Http
from veille.models import RawItem
from veille.settings import GithubRepoConfig

API = "https://api.github.com"


def parse_releases(data: Any, cfg: GithubRepoConfig, since: datetime) -> list[RawItem]:
    if not isinstance(data, list):
        raise ValueError(f"réponse inattendue de l'API GitHub pour {cfg.repo}")
    items: list[RawItem] = []
    for release in data:
        tag = release.get("tag_name") or ""
        if release.get("draft") or not tag.startswith(cfg.tag_prefix):
            continue
        published = datetime.fromisoformat(release["published_at"])
        if published < since:
            continue
        items.append(
            RawItem(
                source=f"github:{cfg.repo}",
                source_type="release",
                url=release["html_url"],
                title=f"{cfg.repo} {release.get('name') or tag}",
                content=release.get("body"),
                published_at=published,
                companies=(cfg.company,),
                meta={
                    "repo": cfg.repo,
                    "tag": tag,
                    "version": tag.removeprefix(cfg.tag_prefix),
                    "prerelease": "true" if release.get("prerelease") else "false",
                },
            )
        )
    return items


class GithubReleasesCollector:
    def __init__(self, cfg: GithubRepoConfig, http: Http, token: str | None = None) -> None:
        self.name = f"github:{cfg.repo}"
        self._cfg = cfg
        self._http = http
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    async def fetch(self, since: datetime) -> list[RawItem]:
        resp = await self._http.get(
            f"{API}/repos/{self._cfg.repo}/releases",
            params={"per_page": 20},
            headers=self._headers,
        )
        return parse_releases(resp.json(), self._cfg, since)
