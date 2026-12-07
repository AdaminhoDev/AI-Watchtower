"""Dépôts SEC EDGAR.

- Entreprises cotées : CIK retrouvé à partir du fichier officiel ticker → CIK de la SEC (jamais
  codé en dur), puis liste des dépôts récents (API JSON `submissions`).
- Entreprises non cotées (OpenAI) : flux Atom des dépôts du jour, filtré par formulaire et par
  début de nom d'entreprise.

La SEC exige un `User-Agent` avec un contact et bloque les clients qui n'en ont pas : le
collecteur refuse de démarrer si `HTTP_USER_AGENT` ne contient pas d'adresse e-mail.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import feedparser

from veille.collectors.base import CollectorConfigError
from veille.collectors.rss import entry_datetime
from veille.http import Http
from veille.log import get_logger
from veille.models import RawItem
from veille.settings import Company, EdgarConfig, EdgarNameWatch

log = get_logger("veille.collectors.edgar")

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
CURRENT_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
# Titre d'une entrée du flux Atom : "S-1 - OpenAI Group PBC (0001234567) (Filer)"
_CURRENT_TITLE = re.compile(r"^(?P<form>\S+) - (?P<name>.+?) \((?P<cik>\d{10})\)")


def check_user_agent(user_agent: str) -> None:
    if not _EMAIL.search(user_agent):
        raise CollectorConfigError(
            "EDGAR désactivé : HTTP_USER_AGENT doit contenir une adresse e-mail de contact "
            '(ex. "ai-watchtower/0.1 (contact: vous@exemple.com)"), sinon la SEC bloque.'
        )


def resolve_ciks(data: Any, tickers: list[str]) -> dict[str, int]:
    """{"NVDA": 1045810, …} à partir de company_tickers.json. Ignore les tickers inconnus."""
    by_ticker = {str(row["ticker"]).upper(): int(row["cik_str"]) for row in data.values()}
    return {t: by_ticker[t.upper()] for t in tickers if t.upper() in by_ticker}


def parse_submissions(
    data: Any,
    *,
    ticker: str,
    company: Company,
    forms: set[str],
    since: datetime,
) -> list[RawItem]:
    cik = int(data["cik"])
    name = str(data.get("name") or ticker)
    recent = data["filings"]["recent"]
    items: list[RawItem] = []
    for i, form in enumerate(recent["form"]):
        if form not in forms:
            continue
        accepted = datetime.fromisoformat(recent["acceptanceDateTime"][i].replace("Z", "+00:00"))
        if accepted < since:
            continue
        accession = recent["accessionNumber"][i]
        document = recent["primaryDocument"][i]
        description = recent["primaryDocDescription"][i] or form
        sec_items = recent.get("items", [""] * len(recent["form"]))[i] or ""
        items.append(
            RawItem(
                source="edgar",
                source_type="filing",
                url=ARCHIVE_URL.format(
                    cik=cik, accession=accession.replace("-", ""), document=document
                ),
                title=f"{name} ({ticker}) : formulaire {form} ({description})",
                content=f"Rubriques : {sec_items}" if sec_items else None,
                published_at=accepted.astimezone(UTC),
                companies=(company,),
                meta={"form": form, "accession": accession, "items": sec_items, "ticker": ticker},
            )
        )
    return items


def parse_current_feed(body: bytes, watch: EdgarNameWatch, since: datetime) -> list[RawItem]:
    """Dépôts du jour d'une entreprise sans ticker, filtrés par formulaire exact."""
    items: list[RawItem] = []
    for entry in feedparser.parse(body).entries:
        match = _CURRENT_TITLE.match(entry.get("title", ""))
        if match is None:
            continue
        form, name = match.group("form"), match.group("name")
        # Les filtres de la SEC sont des préfixes : "S-1" ramène aussi "S-1MEF", "S-1/A"…, et
        # "OpenAI" ramènerait aussi "OpenAIRE Foundation". On revérifie donc les deux.
        if form not in watch.forms or not re.match(rf"{re.escape(watch.name)}\b", name, re.I):
            continue
        published = entry_datetime(entry)
        if published is not None and published < since:
            continue
        items.append(
            RawItem(
                source="edgar",
                source_type="filing",
                url=entry["link"],
                title=f"{name} : formulaire {form}",
                published_at=published,
                companies=(watch.company,),
                meta={"form": form, "cik": match.group("cik")},
            )
        )
    return items


class EdgarCollector:
    name = "edgar"

    def __init__(self, cfg: EdgarConfig, http: Http) -> None:
        check_user_agent(http.user_agent)
        self._cfg = cfg
        self._http = http

    async def fetch(self, since: datetime) -> list[RawItem]:
        items: list[RawItem] = []
        forms = set(self._cfg.forms)
        if self._cfg.tickers:
            tickers = await self._http.get(TICKERS_URL)
            ciks = resolve_ciks(tickers.json(), list(self._cfg.tickers))
            missing = set(self._cfg.tickers) - set(ciks)
            if missing:
                log.warning("tickers inconnus de la SEC, ignorés", tickers=sorted(missing))
            # Requêtes en série : la SEC limite à 10 requêtes par seconde.
            for ticker, cik in ciks.items():
                resp = await self._http.get(SUBMISSIONS_URL.format(cik=cik))
                items += parse_submissions(
                    resp.json(),
                    ticker=ticker,
                    company=self._cfg.tickers[ticker],
                    forms=forms,
                    since=since,
                )
        for watch in self._cfg.name_watch:
            for form in watch.forms:
                resp = await self._http.get(
                    CURRENT_URL,
                    params={
                        "action": "getcurrent",
                        "type": form,
                        "company": watch.name,
                        "owner": "include",
                        "count": 40,
                        "output": "atom",
                    },
                )
                items += parse_current_feed(resp.content, watch, since)
        return items
