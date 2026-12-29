# ai-orchestrator

Núcleo determinístico de orquestração multi-IA para engenharia de
software no GitHub. Um motor único aprende as regras de processo,
revisão, CI e cotas uma vez; cada repositório participante só declara
seu perfil (`orchestrator.yml`, `AGENTS.md`, ADRs).

## Tese

- **Controle determinístico fora da LLM:** fila, máquina de estados,
  cooldowns de cota, locks e o gate de merge vivem em código
  (Python stdlib + PyYAML, SQLite local). A LLM julga, planeja,
  codifica, revisa e arbitra — não guarda o estado do fluxo.
- **Consenso por arbitragem, nunca média de opiniões:** propostas
  independentes, crítica cruzada e arbitragem contra critérios
  explícitos; alternativas rejeitadas vão para o ADR.
- **Revisão cruzada de família distinta:** `author_family != reviewer_family`
  é invariant. Sem revisor de outra família, a tarefa estaciona em
  `WAITING_REVIEWER`; ninguém aprova o próprio trabalho.
- **Review estruturado:** JSON validado por schema, itens `REV-XXX`
  com disposition obrigatória antes do merge.
- **Autonomia com travas:** o objetivo é missão entra, resultado final
  sai, sem aprovação manual de merge — com um GitHub App porteiro que
  só aprova/mergeia quando o gate determinístico fecha. Até o App
  estar instalado e ativado, merge continua exigindo autorização
  humana por PR/onda (ver `AGENTS.md`).

## Estado operacional

SQLite, cooldowns e métricas ficam **fora** deste repositório, na
máquina que roda o motor. Nada de segredos, tokens ou estado
operacional versionados aqui.

## Decisões

As decisões fundadoras estão em
[`docs/adr/0001-orquestrador-v2-decisoes-fundadoras.md`](docs/adr/0001-orquestrador-v2-decisoes-fundadoras.md).
Regras de processo para agentes e humanos: [`AGENTS.md`](AGENTS.md).
Perfil deste repositório: [`orchestrator.yml`](orchestrator.yml).

## Desenvolvimento

```bash
./scripts/verify.sh
```

Roda compilação, validação do perfil e a suíte de testes unitários.
