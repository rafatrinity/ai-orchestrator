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


# Registro conhecido model -> família (issue #18). Prefixo do nome do
# modelo (após eventual "provedor/"), não do canal: "openai/gpt-oss"
# via Groq continua openai. Modelo desconhecido é recusado no
# registro do canal — família não se declara contra o modelo.
# Adicionar modelo/família é mudança de código revisável aqui.
MODEL_FAMILY_PREFIXES = (
    ("claude", "anthropic"),
    ("gemini", "google"),
    ("gpt", "openai"),
    ("chatgpt", "openai"),
    ("codex", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("grok", "xai"),
    ("llama", "meta"),
    ("mistral", "mistral"),
    ("mixtral", "mistral"),
    ("codestral", "mistral"),
    ("qwen", "qwen"),
    ("deepseek", "deepseek"),
)


# Namespace "autor/modelo" (OpenRouter/Groq) precisa ser do autor
# da família: "evil/claude-x" não vira anthropic só pelo prefixo do
# último segmento (REV-002 rodada 1 do PR #24).
MODEL_NAMESPACE_FAMILIES = {
    "anthropic": "anthropic",
    "google": "google",
    "openai": "openai",
    "x-ai": "xai",
    "xai": "xai",
    "meta-llama": "meta",
    "meta": "meta",
    "mistralai": "mistral",
    "mistral": "mistral",
    "qwen": "qwen",
    "deepseek": "deepseek",
}


# Hosts agregadores conhecidos: "groq/openai/gpt-oss-120b" é
# host/autor/modelo (3 segmentos). Host desconhecido não vira
# passe livre para namespace alheio.
MODEL_HOST_AGGREGATORS = frozenset({"groq", "openrouter"})


def family_for_model(value: object) -> str | None:
    """Família conhecida do modelo ou ``None`` (desconhecido)."""
    if not isinstance(value, str) or not value.strip():
        return None
    parts = value.strip().casefold().split("/")
    if len(parts) > 3 or any(not part for part in parts):
        return None
    if len(parts) == 3:
        if parts[0] not in MODEL_HOST_AGGREGATORS:
            return None
        parts = parts[1:]
    model = parts[-1]
    namespace_family = (
        MODEL_NAMESPACE_FAMILIES.get(parts[0]) if len(parts) == 2 else None
    )
    if len(parts) == 2 and namespace_family is None:
        return None
    for prefix, family in MODEL_FAMILY_PREFIXES:
        rest = model[len(prefix):]
        if model.startswith(prefix) and (
                not rest or rest[0] in "-._" or rest[0].isdigit()):
            if namespace_family is not None and namespace_family != family:
                return None
            return family
    return None
