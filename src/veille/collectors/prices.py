"""Cours de bourse via l'API Finnhub (offre gratuite : 60 requêtes par minute).

Collecteur à part : il produit des `Quote`, pas des articles. La clé d'API passe dans l'en-tête
`X-Finnhub-Token` plutôt que dans l'URL, pour ne jamais apparaître dans les journaux.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from veille.collectors.base import CollectorConfigError
from veille.http import Http
from veille.log import get_logger
from veille.models import Quote
from veille.settings import PricesConfig

QUOTE_URL = "https://finnhub.io/api/v1/quote"

log = get_logger("veille.collectors.prices")


def parse_quote(data: Any, *, ticker: str, cfg: PricesConfig) -> Quote | None:
    """None si Finnhub ne connaît pas le symbole (il renvoie alors des zéros)."""
    price, prev_close, ts = data.get("c"), data.get("pc"), data.get("t")
    if not price or not prev_close or not ts:
        return None
    high, low = data.get("h"), data.get("l")  # 0 ou absent : inconnu
    return Quote(
        ticker=ticker,
        company=cfg.tickers[ticker].company,
        price=float(price),
        prev_close=float(prev_close),
        ts=datetime.fromtimestamp(int(ts), tz=UTC),
        high=float(high) if high else None,
        low=float(low) if low else None,
    )


class PricesCollector:
    name = "prices"

    def __init__(self, cfg: PricesConfig, http: Http, api_key: str | None) -> None:
        if not api_key:
            raise CollectorConfigError("cours désactivés : FINNHUB_API_KEY n'est pas défini")
        self._cfg = cfg
        self._http = http
        self._headers = {"X-Finnhub-Token": api_key}

    async def fetch_quotes(self) -> list[Quote]:
        quotes: list[Quote] = []
        for ticker in self._cfg.tickers:
            try:  # un ticker en échec ne prive pas les autres de leur cours
                resp = await self._http.get(
                    QUOTE_URL, params={"symbol": ticker}, headers=self._headers
                )
                quote = parse_quote(resp.json(), ticker=ticker, cfg=self._cfg)
            except Exception as exc:
                log.error("cours indisponible", ticker=ticker, error=repr(exc))
                continue
            if quote is None:
                log.warning("symbole inconnu de Finnhub", ticker=ticker)
                continue
            quotes.append(quote)
        return quotes
