"""Client LLM minimal pour un endpoint compatible OpenAI (Groq, OpenRouter, Gemini, Ollama…).

Le SDK `openai` ne sert ici que de client HTTP : pas d'outils, pas d'agent. Le modèle reçoit
un prompt et renvoie du JSON, validé par un modèle pydantic. Si le JSON est invalide, on fait
un seul nouvel essai en lui renvoyant l'erreur ; ensuite, c'est à l'appelant de se replier.

Les erreurs réseau, 429 et 5xx sont réessayées par le SDK (`max_retries`). Une erreur qui
persiste remonte : l'appelant laisse alors l'événement pour la prochaine exécution.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Protocol, TypeVar, cast

from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from openai.types.shared_params import ResponseFormatJSONObject, ResponseFormatText
from pydantic import BaseModel, ValidationError

from veille.log import get_logger
from veille.settings import Settings

if TYPE_CHECKING:
    import httpx2  # client HTTP du SDK openai (dépendance de celui-ci)

T = TypeVar("T", bound=BaseModel)

log = get_logger("veille.llm")


class LLMNotConfiguredError(RuntimeError):
    """LLM_BASE_URL, LLM_API_KEY ou le nom du modèle manque."""


class ChatClient(Protocol):
    """Ce dont on a besoin d'un client LLM : une réponse texte à une liste de messages."""

    async def chat(self, model: str, messages: list[dict[str, str]], *, json_mode: bool) -> str: ...


class OpenAICompatibleClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 60.0,
        min_interval_s: float = 0.0,
        max_retries: int = 3,
        http_client: httpx2.AsyncClient | None = None,  # injectable pour les tests
    ) -> None:
        self._client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=max_retries,
            http_client=http_client,
        )
        self._min_interval_s = min_interval_s
        self._last_call = 0.0

    async def _pace(self) -> None:
        """Espace les appels : les offres gratuites limitent le nombre de requêtes par minute."""
        wait = self._last_call + self._min_interval_s - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_call = time.monotonic()

    async def chat(self, model: str, messages: list[dict[str, str]], *, json_mode: bool) -> str:
        await self._pace()
        response_format: ResponseFormatJSONObject | ResponseFormatText = (
            {"type": "json_object"} if json_mode else {"type": "text"}
        )
        resp = await self._client.chat.completions.create(
            model=model,
            messages=cast(list[ChatCompletionMessageParam], messages),
            temperature=0,
            response_format=response_format,
        )
        return resp.choices[0].message.content or ""


class LLM:
    """Compte les appels (pour le budget par exécution) et valide les sorties JSON."""

    def __init__(self, client: ChatClient) -> None:
        self._client = client
        self.calls = 0

    async def json(
        self, model: str, system: str, user: str, schema: type[T], *, retries: int = 1
    ) -> T | None:
        """Sortie validée par `schema`, ou None si elle reste invalide après `retries` essais."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        for attempt in range(retries + 1):
            self.calls += 1
            text = await self._client.chat(model, messages, json_mode=True)
            try:
                return schema.model_validate_json(text)
            except ValidationError as exc:
                log.warning("JSON invalide renvoyé par le LLM", attempt=attempt + 1, error=str(exc))
                messages += [
                    {"role": "assistant", "content": text},
                    {
                        "role": "user",
                        "content": (
                            "Ta réponse n'est pas valide :\n"
                            f"{exc}\n"
                            "Renvoie uniquement l'objet JSON corrigé, sans aucun autre texte."
                        ),
                    },
                ]
        return None


def build_llm(settings: Settings) -> LLM:
    if not settings.llm_base_url or not settings.llm_api_key:
        raise LLMNotConfiguredError("LLM_BASE_URL et LLM_API_KEY doivent être définis")
    client = OpenAICompatibleClient(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value(),
        timeout=settings.triage.timeout_s,
        min_interval_s=settings.triage.min_interval_s,
    )
    return LLM(client)
