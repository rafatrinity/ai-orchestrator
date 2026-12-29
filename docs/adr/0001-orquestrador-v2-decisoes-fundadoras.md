# ADR 0001 — Orquestrador v2: decisões fundadoras

- Status: aceito
- Data: 2026-12-29
- Decisor: Rafael, ponto a ponto em 2026-12-28/29

## Contexto

O processo multi-IA vigente era uma skill em prosa: funcionava, mas
dependia de memória de prompt e de Rafael aprovar cada merge. A
proposta: um núcleo único especializado em engenharia de software no
GitHub, com perfil declarativo por repositório (`orchestrator.yml`,
`AGENTS.md`, ADRs) — nem orquestrador generalista que vira prompt
vago, nem um orquestrador reconstruído por projeto.

Princípios adotados sem mudança: controle determinístico fora da LLM
(máquina de estados + SQLite), consenso por arbitragem (nunca média),
revisão às cegas, review JSON com `REV-XXX` e dispositions
obrigatórias, fronteira micro-melhoria vs. issue vinculada, teto de
3 rodadas de revisão (teto elevado a 5 em 2026-12-29, ADR 0002 §8), `WAITING_REVIEWER` sem autoaprovação,
`DEGRADED_AUTH` sem loop em CAPTCHA, mesa redonda periódica e
telemetria com proposta de routing via PR (nunca auto-alterando
invariants de segurança).

## Decisões

### 1. Canal e orçamento: híbrido, API como agente

APIs gratuitas + canais web atuais. Entre as famílias de fronteira,
só o Gemini tem API com cota gratuita utilizável (pesquisa de
2026-12-28); OpenAI, Anthropic e xAI não têm. Groq e OpenRouter
entram como famílias extras gratuitas de modelos abertos.

O lado API **não** é request/response cru: é uma aplicação de agente
que planeja, age com ferramentas reais (ler/buscar no repo em
worktree descartável, aplicar patch só no worktree, rodar
`scripts/verify.sh`/testes com timeout e log bruto como evidência,
pesquisar), verifica o próprio trabalho em pelo menos 1–2 rodadas e
só então entrega diff + evidência. Sem credenciais de produção, sem
rede livre, sem push/merge direto. Tetos por tarefa de rodadas,
tokens e requisições, porque as cotas gratuitas são apertadas.
Auto-verificação é do autor e nunca substitui a revisão cruzada de
família distinta.

### 2. Casa do núcleo: este repositório, público

Motor, harness do agente, schemas e templates versionados em
`rafatrinity/ai-orchestrator` (público, para os canais web lerem por
link). Estado operacional (SQLite, cooldowns, métricas) fica local
na máquina do motor, fora do repo. O núcleo segue o próprio
processo: `AGENTS.md`, ADRs, CI, ruleset e revisão cruzada.

### 3. Identidade e merge: GitHub App porteiro já no MVP

O objetivo é autonomia máxima: Rafael dá a missão e vê o resultado
final, sem aprovar merges nem revisar linha a linha; as travas
existem justamente para ele não precisar olhar. Logo, um GitHub App
porteiro (`ai-orchestrator[bot]`) aprova e mergeia **só** quando o
gate determinístico fecha: auto-verificação feita, revisão cruzada
de família distinta aprovada, `REV-XXX` sem pendência, CI verde no
SHA exato, docs sincronizados. Autor do PR é sempre diferente do
App; ruleset sem bypass para o App; Rafael mantém admin e o
kill-switch (desinstalar o App para tudo).

Até o App estar instalado e ativado, vale a regra atual: merge só
com autorização de Rafael por PR/onda.

### 4. Ordem de adoção e autonomia por repo

1. `ai-orchestrator` primeiro — o núcleo nasce pelo próprio processo.
2. `ai-native-game-engine` — piloto real, autonomia total de merge.
3. `abyssal-drillship-3d` e `sensor-net` — perfil + autonomia total.
4. `agendamento-cilios` por último, em dois níveis: merge autônomo
   em `release/design-v1` (homologação); na `master` (produção, com
   deploy automático), autonomia com escalonamento por categoria —
   pagamento, autenticação, segredos, preço/regra de negócio e
   qualquer coisa que mexa em dinheiro ou dado de cliente param e
   chamam Rafael. Primeiros merges autônomos em produção geram
   relatório de período de prova, sem travar o fluxo.

### 5. Cron leve, só retoma missões existentes

Tick periódico que só faz: probe de cooldown vencido e
reroteamento, retomada de missão existente esperando cota/CI/
revisor, e atualização do painel. Nunca inventa missão nem issue.
Mesa redonda por gatilho (10 PRs mergeadas ou fechamento de
milestone), não por calendário.

**Emenda (Rafael, 2026-12-29): a cada milestone resolvido, o cron
dispara automaticamente um review geral** (mesa redonda), com os
achados virando issues no padrão do repositório.

## Alternatives Considered

- **API-first puro nas famílias de fronteira:** rejeitado — exige
  contas pagas (OpenAI/Anthropic/xAI sem free tier de API) e perde
  os canais web gratuitos que funcionam hoje.
- **Request/response cru na API:** rejeitado — resposta apressada
  errada desperdiça o ciclo inteiro de revisão cruzada; o agente
  precisa se verificar com ferramentas antes de entregar.
- **Conta bot separada como porteiro:** rejeitada — como
  colaboradora em repos pessoais, dependeria de PAT clássico amplo e
  longevo, a credencial errada para autonomia; mais um ciclo de vida
  de conta (2FA, recuperação, convites por repo). Vantagem única
  seria `CODEOWNERS` nativo, que não compensa.
- **Só a conta de Rafael:** rejeitado para este cenário — autor,
  revisor e quem mergeia viram a mesma identidade, aprovação formal
  é impossível e quem tem o token amplo pode editar as próprias
  travas.
- **GitHub App só na fase 2:** era a recomendação inicial, superada
  quando o objetivo virou autonomia máxima sem aprovação de merge —
  sem o porteiro, a autonomia não tem trava de identidade.
- **Cron completo (mesa semanal + relatórios por calendário):**
  rejeitado — gasta cota gratuita auditando repo parado; gatilhos
  por evento cobrem o mesmo risco.
- **Sem cron:** rejeitado — missão estacionada em cooldown só
  andaria quando Rafael chamasse, e ele voltaria a ser o relógio do
  sistema.

## Consequências

- Passos interativos de Rafael na execução: criar/instalar o GitHub
  App (chave privada pelo fluxo seguro) e gerar chaves Groq/
  OpenRouter (fluxo seguro). Nada disso entra em chat ou no repo.
- Cada repo entra no padrão por PR própria, na ordem do ponto 4.
- A skill de coordenação multi-IA passa a apontar para este motor:
  processo vira código; a skill guarda julgamento e invariants.
