"""Allowlist de famílias de modelos (issue #9).

A lista vive como constante no núcleo, não no ``orchestrator.yml`` de
cada repositório: família é identidade de quem escreveu/revisou, e um
perfil de repo não pode inventar uma família nova para satisfazer
``author_family != reviewer_family`` com um typo (``anthorpic``).
Adicionar família é mudança de código revisável neste repositório.

Família é a origem do modelo, não o provedor do canal: um modelo
aberto servido via Groq/OpenRouter continua sendo da família de quem
o treinou (ex.: ``openai/gpt-oss`` via Groq é família ``openai``,
``qwen`` via OpenRouter é família ``qwen``). Roteamento por provedor
é papel do gateway (``orchestrator/providers.py``); a invariante de
revisão cruzada compara famílias.
"""

from __future__ import annotations

KNOWN_FAMILIES = frozenset(
    {
        "anthropic",
        "google",
        "openai",
        "xai",
        "meta",
        "mistral",
        "qwen",
        "deepseek",
    }
)


def normalize_family(value: object) -> str | None:
    """Família normalizada (strip/casefold) ou ``None`` se desconhecida.

    Fail-closed: tipo errado, vazio, typo ou família inventada viram
    ``None`` — nunca uma "família nova" implícita.
    """
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    return normalized if normalized in KNOWN_FAMILIES else None


def require_family(value: object, *, field: str = "family") -> str:
    """Como :func:`normalize_family`, mas levanta ``ValueError`` nomeado."""
    normalized = normalize_family(value)
    if normalized is None:
        raise ValueError(
            f"{field}: família desconhecida {value!r}; "
            f"allowlist: {sorted(KNOWN_FAMILIES)}"
        )
    return normalized
