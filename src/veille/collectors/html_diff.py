"""Page de news sans flux RSS : on extrait les liens d'articles de la page.

« Détecter les nouveaux » ne demande rien de plus ici : la page est relue à chaque exécution,
et la contrainte d'unicité sur l'URL en base écarte ceux déjà connus. La page ne donne pas
de date par lien : `published_at` reste vide.
"""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from veille.http import Http
from veille.models import RawItem
from veille.settings import HtmlPageConfig


def extract_links(html: str, cfg: HtmlPageConfig) -> list[RawItem]:
    pattern = re.compile(cfg.link_pattern)
    excluded = {p.rstrip("/") for p in cfg.exclude_paths}
    base_host = urlsplit(cfg.url).hostname
    found: dict[str, RawItem] = {}

    for anchor in LexborHTMLParser(html).css("a[href]"):
        url = urljoin(cfg.url, anchor.attributes.get("href") or "")
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        if parts.hostname != base_host or not pattern.search(parts.path) or path in excluded:
            continue
        # Une carte d'article contient souvent titre, extrait, catégorie… : le titre vient en
        # premier. On découpe sur les blocs de texte et on garde le premier.
        segments = [s for s in anchor.text(separator="\n", strip=True).split("\n") if s.strip()]
        if not segments or len(segments[0].split()) < cfg.min_title_words:
            continue
        if url in found:
            continue  # même article lié plusieurs fois sur la page
        found[url] = RawItem(
            source=f"html:{cfg.name}",
            source_type=cfg.source_type,
            url=url,
            title=segments[0],
            content=" ".join(segments[1:]) or None,
            companies=(cfg.company,),
        )
    return list(found.values())


class HtmlDiffCollector:
    def __init__(self, cfg: HtmlPageConfig, http: Http) -> None:
        self.name = f"html:{cfg.name}"
        self._cfg = cfg
        self._http = http

    async def fetch(self, since: datetime) -> list[RawItem]:
        resp = await self._http.get(self._cfg.url, check_robots=True)
        return extract_links(resp.text, self._cfg)
