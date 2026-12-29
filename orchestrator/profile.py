"""Loader/schema do perfil declarativo ``orchestrator.yml`` (issue #17).

Perfil inválido falha fechado com erro nomeando campo e valor — nunca
vira default silencioso. Chave desconhecida também falha: typo em
campo de segurança (``required_checks``, autonomia, escalação) não
pode passar despercebido. O perfil validado é consumido pelo
``verify.sh``, pelo workflow (checks exigidos) e pelo gateway
(defaults), não é decorativo.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .review import MAX_REVIEW_ROUNDS

SCHEMA_VERSION = 1
# Owner GitHub: alfanumérico/hífen, sem hífen nas pontas (máx. 39).
# Repo: alfanumérico/./_/- — "." e ".." barrados em _repository.
_REPO = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
    r"/[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]*")

_AUTONOMY_TARGETS = frozenset({
    "autonomous_merge_via_gatekeeper_app", "human_merge_authorization",
})
_AUTONOMY_CURRENT = frozenset({
    "human_merge_authorization", "autonomous_merge_via_gatekeeper_app",
})
_CRON_MODES = frozenset({"resume_existing_missions_only", "disabled"})
_ROUND_TABLE_TRIGGERS = frozenset({"ten_merged_prs", "milestone_closed"})
_STATE_LOCATIONS = frozenset({"local_sqlite_outside_repo"})


class ProfileError(ValueError):
    """Perfil inválido; a mensagem nomeia campo e valor."""


@dataclass(frozen=True)
class Profile:
    repository: str
    default_branch: str
    stack_language: str
    stack_runtime: str
    stack_dependencies: tuple[str, ...]
    verify_command: str
    required_checks: tuple[str, ...]
    max_review_rounds: int
    docs_sync_gate: bool
    default_quota_cooldown_seconds: float
    latency_failure_threshold: int
    latency_cooldown_seconds: float
    default_lease_ttl_seconds: float
    autonomy_target: str
    autonomy_current: str
    gatekeeper_app_installed: bool
    escalate_categories: tuple[str, ...]
    cron_mode: str
    general_review_on_milestone_resolved: bool
    round_table_triggers: tuple[str, ...]
    state_location: str
    tools_allowed: tuple[str, ...]


def _fail(field: str, value: object, why: str) -> ProfileError:
    return ProfileError(f"perfil inválido: {field}={value!r} ({why})")


def _section(data: dict, name: str, keys: set[str]) -> dict:
    value = data.get(name)
    if not isinstance(value, dict):
        raise _fail(name, value, "seção obrigatória, deve ser mapa")
    unknown = set(value) - keys
    if unknown:
        key = sorted(unknown, key=str)[0]
        raise _fail(f"{name}.{key}", value[key], "chave desconhecida")
    missing = keys - set(value)
    if missing:
        raise _fail(f"{name}.{sorted(missing)[0]}", None, "campo obrigatório")
    return value


def _str(field: str, value: object, *, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise _fail(field, value, "string não vazia sem espaços nas pontas")
    if pattern is not None and not pattern.fullmatch(value):
        raise _fail(field, value, "formato inválido")
    return value


def _bool(field: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise _fail(field, value, "deve ser booleano")
    return value


def _int(field: str, value: object, *, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _fail(field, value, f"inteiro entre {lo} e {hi}")
    return value


def _positive(field: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _fail(field, value, "número finito > 0")
    try:
        number = float(value)
    except OverflowError:
        raise _fail(field, value, "número finito > 0") from None
    if not math.isfinite(number) or number <= 0:
        raise _fail(field, value, "número finito > 0")
    return number


def _str_list(field: str, value: object, *, nonempty: bool = False,
              slug: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value):
        raise _fail(field, value, "lista não vazia" if nonempty else "lista")
    items = tuple(_str(f"{field}[]", v, pattern=_SLUG if slug else None)
                  for v in value)
    if len(set(items)) != len(items):
        raise _fail(field, value, "itens duplicados")
    return items


def _enum(field: str, value: object, allowed: frozenset[str]) -> str:
    # Tipo errado (lista/mapa) é erro de schema nomeado, nunca
    # TypeError de unhashable vazando do loader.
    if not isinstance(value, str) or value not in allowed:
        raise _fail(field, value, f"deve ser um de {sorted(allowed)}")
    return value


def _repository(value: object) -> str:
    repo = _str("repository", value, pattern=_REPO)
    name = repo.split("/", 1)[1]
    if name in (".", "..") or name.endswith(".") or name.endswith(".git"):
        raise _fail("repository", value, "nome de repo inválido")
    return repo


def _required_checks(value: object) -> tuple[str, ...]:
    checks = _str_list("verify.required_checks", value, nonempty=True)
    for check in checks:
        # Transporte workflow->CLI é lista separada por vírgula:
        # vírgula/quebra/controle num nome quebraria a lista e
        # poderia enfraquecer o gate em silêncio.
        if any(c in check for c in ",\n\r") or any(
                ord(c) < 32 for c in check):
            raise _fail("verify.required_checks", check,
                        "nome de check sem vírgula/quebra/controle")
    return checks


def parse_profile(data: object) -> Profile:
    if not isinstance(data, dict):
        raise _fail("<raiz>", data, "perfil deve ser mapa YAML")
    top = {"schema_version", "repository", "default_branch", "stack",
           "verify", "process", "providers", "autonomy", "cron", "state",
           "tools"}
    unknown = set(data) - top
    if unknown:
        key = sorted(unknown, key=str)[0]
        raise _fail(str(key), data[key], "chave desconhecida")
    if (not isinstance(data.get("schema_version"), int)
            or isinstance(data.get("schema_version"), bool)
            or data.get("schema_version") != SCHEMA_VERSION):
        raise _fail("schema_version", data.get("schema_version"),
                    f"suportado: {SCHEMA_VERSION}")

    stack = _section(data, "stack", {"language", "runtime", "dependencies"})
    verify = _section(data, "verify", {"command", "required_checks"})
    process = _section(data, "process", {
        "cross_family_review", "max_review_rounds", "review_items",
        "docs_sync_gate", "family_allowlist"})
    providers = _section(data, "providers", {
        "default_quota_cooldown_seconds", "latency_failure_threshold",
        "latency_cooldown_seconds", "default_lease_ttl_seconds"})
    autonomy = _section(data, "autonomy", {
        "target", "current", "gatekeeper_app_installed",
        "escalate_categories"})
    cron = _section(data, "cron", {
        "mode", "invents_work", "general_review_on_milestone_resolved",
        "round_table_triggers"})
    state = _section(data, "state", {"location"})
    tools = _section(data, "tools", {"allowed"})

    if process["cross_family_review"] != "required":
        raise _fail("process.cross_family_review",
                    process["cross_family_review"],
                    "revisão cruzada é invariant do núcleo: 'required'")
    if process["review_items"] != "REV-XXX":
        raise _fail("process.review_items", process["review_items"],
                    "deve ser 'REV-XXX'")
    if process["family_allowlist"] != "core_constant":
        raise _fail("process.family_allowlist", process["family_allowlist"],
                    "famílias são constante do núcleo; perfil não inventa")
    if cron["invents_work"] is not False:
        raise _fail("cron.invents_work", cron["invents_work"],
                    "cron nunca inventa trabalho (ADR 0001/0002)")

    target = _enum("autonomy.target", autonomy["target"], _AUTONOMY_TARGETS)
    current = _enum("autonomy.current", autonomy["current"], _AUTONOMY_CURRENT)
    installed = _bool("autonomy.gatekeeper_app_installed",
                      autonomy["gatekeeper_app_installed"])
    if current == "autonomous_merge_via_gatekeeper_app" and not installed:
        raise _fail("autonomy.current", current,
                    "merge autônomo exige gatekeeper_app_installed=true; "
                    "entrega ≠ ativação")
    triggers = _str_list("cron.round_table_triggers",
                         cron["round_table_triggers"], slug=True)
    bad = set(triggers) - _ROUND_TABLE_TRIGGERS
    if bad:
        raise _fail("cron.round_table_triggers", sorted(bad)[0],
                    f"gatilhos válidos: {sorted(_ROUND_TABLE_TRIGGERS)}")

    runtime = stack["runtime"]
    if isinstance(runtime, (int, float)) and not isinstance(runtime, bool):
        raise _fail("stack.runtime", runtime,
                    "string entre aspas (YAML leria 3.12 como número)")

    return Profile(
        repository=_repository(data.get("repository")),
        default_branch=_str("default_branch", data.get("default_branch")),
        stack_language=_str("stack.language", stack["language"]),
        stack_runtime=_str("stack.runtime", runtime),
        stack_dependencies=_str_list("stack.dependencies",
                                     stack["dependencies"]),
        verify_command=_str("verify.command", verify["command"]),
        required_checks=_required_checks(verify["required_checks"]),
        max_review_rounds=_int("process.max_review_rounds",
                               process["max_review_rounds"], lo=1,
                               hi=MAX_REVIEW_ROUNDS),
        docs_sync_gate=_bool("process.docs_sync_gate",
                             process["docs_sync_gate"]),
        default_quota_cooldown_seconds=_positive(
            "providers.default_quota_cooldown_seconds",
            providers["default_quota_cooldown_seconds"]),
        latency_failure_threshold=_int(
            "providers.latency_failure_threshold",
            providers["latency_failure_threshold"], lo=1, hi=100),
        latency_cooldown_seconds=_positive(
            "providers.latency_cooldown_seconds",
            providers["latency_cooldown_seconds"]),
        default_lease_ttl_seconds=_positive(
            "providers.default_lease_ttl_seconds",
            providers["default_lease_ttl_seconds"]),
        autonomy_target=target,
        autonomy_current=current,
        gatekeeper_app_installed=installed,
        escalate_categories=_str_list("autonomy.escalate_categories",
                                      autonomy["escalate_categories"],
                                      slug=True),
        cron_mode=_enum("cron.mode", cron["mode"], _CRON_MODES),
        general_review_on_milestone_resolved=_bool(
            "cron.general_review_on_milestone_resolved",
            cron["general_review_on_milestone_resolved"]),
        round_table_triggers=triggers,
        state_location=_enum("state.location", state["location"],
                             _STATE_LOCATIONS),
        tools_allowed=_str_list("tools.allowed", tools["allowed"], slug=True),
    )


def load_profile(path: str | Path = "orchestrator.yml") -> Profile:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ProfileError(f"perfil ilegível: {path}: {exc}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ProfileError(f"perfil YAML inválido: {path}: {exc}") from None
    return parse_profile(data)


def main(argv: list[str] | None = None) -> int:
    # Sem prog fixo: o usage reflete como foi invocado
    # (entrypoint ai-orchestrator-profile ou python -m ...).
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", default="orchestrator.yml")
    parser.add_argument("--print-required-checks", action="store_true",
                        help="imprime verify.required_checks separados por vírgula")
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.path)
    except ProfileError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.print_required_checks:
        print(",".join(profile.required_checks))
    else:
        print(f"perfil válido: {profile.repository} "
              f"(schema v{SCHEMA_VERSION}, checks: "
              f"{','.join(profile.required_checks)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
