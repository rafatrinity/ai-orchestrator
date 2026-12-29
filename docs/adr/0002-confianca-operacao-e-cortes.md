# ADR 0002 — Confiança, operação e cortes do MVP

- Status: aceito
- Data: 2026-12-29
- Origem: review geral multi-IA de 2026-12-29 (Muse + Gemini Tasks
  + ChatGPT, dois confrontos cruzados), sobre a `main` em `7ad34b2`
  (bootstrap + fatias 1–3 mergeadas, 106 testes)
- Relação com o ADR 0001: **emenda de caminho, não de destino.** Os
  5 pontos fundadores continuam valendo, inclusive autonomia máxima
  como objetivo. O que muda é a ordem e as condições de ativação.

## Contexto

O review geral convergiu: a tese e as decisões fundadoras estão
certas, mas o sistema construído é uma biblioteca determinística
operada manualmente — sem runner, cliente GitHub ou missão
executada pelo motor — e a trava central valida **forma**, não
**verdade**: `review.json` é auto-atestável por quem tem push
(veredito, famílias, `docs_sync`, dispositions e `round` são
declarações) e o verificador do CI roda do head do próprio PR
avaliado. Ligar um App porteiro sobre isso automatizaria um gate
forjável.

Três gates que não se misturam, nessa ordem:

1. **Gate de código** — merge com autorização de Rafael por PR/onda.
   É o vigente.
2. **Gate de confiança** — proveniência do review + verificador
   independente do PR. Não existe ainda.
3. **Gate de autonomia** — App ativado + piloto provado. Não existe
   ainda.

Nenhuma ativação de autonomia antes dos três, nessa ordem.

## Decisões

### 1. Modelo de attestation e proveniência (issue #15)

Três coisas distintas, nunca confundidas:

- **Resultado do review**: o conteúdo estruturado (`REV-XXX`,
  veredito, dispositions) produzido pelo revisor.
- **Attestation**: registro de proveniência de que aquele resultado
  foi produzido por uma execução real — identidade de execução,
  identidade autenticada de quem revisou, família, SHA revisado,
  hash do diff revisado, veredito e integridade do registro. Sem
  attestation válida, review não fecha gate de confiança.
- **Decisão do gate**: cálculo determinístico sobre resultado +
  attestation + CI + evidência. O gate não atesta nada; ele decide.

O registro de attestation vive **fora da branch do PR** (store do
motor / identidade do App), nunca como arquivo que o autor do PR
possa gravar. O verificador do gate roda **fora do conteúdo do
PR**: versão confiável do avaliador, check emitido pela identidade
confiável (App/serviço) — tornar o `review-gate` atual `required`
no ruleset **não** resolve, porque o avaliado continuaria podendo
adulterar o avaliador no próprio head. Arquivos de governança
(`AGENTS.md`, `orchestrator.yml`, workflows, contrato de review)
são protegidos contra autor/worker.

Enquanto o App não existe, vale a fatia verificável sem ele
(issue #15 fatia 1): existência real de `FIXED_IN_PR` (commit
existente, ancestral do head, checks exigidos verdes nele) e de
`DEFERRED_TO_ISSUE` (issue existente), `round` persistido e
monotônico no store vinculado a repo+PR+SHA, `docs_sync` conferido
contra o diff e checks exigidos configuráveis pelo perfil no SHA
exato. Isso elimina a mentira barata; **não** finge proveniência —
veredito e famílias seguem autodeclarados até a attestation.

### 2. Entrega ≠ ativação

Capacidade pronta e provada não é capacidade ligada. O App
porteiro (#5) é entregue e provado em modo prova relatado (decide
e relata, sem mergear); **ativação é decisão separada de Rafael,
por repositório**, depois do gate de confiança e de piloto
supervisionado com relatório. O mesmo vale para cron e para cada
repo da ordem de adoção do ADR 0001: entrar no padrão, provar
supervisionado, só então ativar autonomia — com período de prova
relatado nos primeiros merges autônomos.

### 3. Host, estado, segredos e backup

- Motor e cron rodam na VM local de Muse (host único do MVP);
  indisponibilidade do host pausa missões — aceito no MVP, sem
  alta disponibilidade. Missão estacionada retoma pelo tick; nada
  depende de relógio humano.
- Estado operacional é o SQLite local fora do repo. Backup é cópia
  periódica do arquivo fora da VM + restore testado; integridade
  conferida na abertura (schema versionado, versão futura
  recusada, registros append-only). Decisão por medição (issue
  #18, 2026-12-29): contenção real de 8 processos disputando
  leases/orçamento/lock serializou sem erro com `BEGIN IMMEDIATE`
  + `busy_timeout` explícito de 5s (espera máxima observada
  < 0,1s), então **WAL não entrou** — journal rollback mantém
  backup de um arquivo só via API do SQLite (`Store.backup`,
  restore testado). Revisitar se espera real se aproximar do
  teto de 5s ou surgir leitor concorrente pesado. Nada de
  Postgres no MVP.
- Segredos (chave privada do App, chaves de API) vivem só no fluxo
  seguro/cofre, acessíveis ao processo do motor/porteiro. Worker/
  agente de API **nunca** recebe token do App, credencial de
  produção ou acesso à home do host: worktree não é sandbox —
  execução de código de repo participante exige fronteira real
  (container/VM descartável ou equivalente, usuário sem privilégio,
  rede bloqueada/allowlist, limites de CPU/memória/tempo, deny de
  arquivos de governança). Conteúdo de issue/PR/diff é entrada não
  confiável (prompt injection): a política mora nas ferramentas e
  na fronteira, não no prompt.
- Kill-switches: desinstalar/desativar o App para merge autônomo;
  kill-switch por canal no gateway para provedores; cron desligável
  sem afetar missões registradas. Rafael mantém admin sempre.

### 4. Canais web fora do cron

Canal web (Gemini/ChatGPT/Claude na web) é **mediado e
supervisionado**: Muse opera a sessão, o motor guarda estado,
orçamento e evidência. O cron **nunca** dirige canal web
automaticamente, sem scraping e sem loop em login/CAPTCHA:
`DEGRADED_AUTH` estaciona a missão e notifica Rafael. Automação de
web só volta à mesa com mecanismo oficial/suportado e decisão nova.

### 5. Contradição cron × review geral, resolvida

O tick do cron não inventa trabalho: só retoma missões existentes,
probe de cooldown e detecção de gatilhos. O review geral por
milestone resolvido (emenda do ADR 0001) é o gatilho, não o tick:
ele cria issues **somente** de achados concretos com evidência,
deduplicados contra issues existentes e vinculados ao
review/milestone, de forma idempotente (exatamente um review por
milestone). "Cron nunca cria issue" e "achados viram issues"
coexistem assim: quem cria é o review disparado por evento, com
evidência — nunca o relógio.

### 6. Prioridades recalculadas

- **P0 — Confiança** (#15): evidência verdadeira e avaliador
  independente. Sem P0, nenhuma autonomia em repo algum.
- **P1 — Núcleo operável**: estados de falha (#11, prioridade
  alta), loader/schema do `orchestrator.yml` consumido pelo código
  (perfil hoje só tem `verify.required_checks` consumido pelo CI
  neste PR; o resto segue decorativo até o loader), dívidas
  baratas do núcleo, este ADR,
  distribuição (LICENSE, `pyproject`, pins).
- **P2 — Walking skeleton supervisionado**: espinha mínima ponta a
  ponta no próprio ai-orchestrator (CLI de missão, cliente GitHub,
  adaptador fake e depois um canal real supervisionado, harness #4
  mínimo com sandbox de verdade), custo por missão medido desde a
  primeira missão.
- **P3 — Piloto, ativação e cron, nessa ordem**: piloto
  ai-native-game-engine supervisionado (#7) sem enfraquecer os
  checks existentes; `escalate_categories` desenhado e testado
  antes de qualquer autonomia no agendamento-cilios; App (#5) com
  entrega ≠ ativação; cron (#6) por último, sem web automático.

Nova profundidade no núcleo (mais abstração/edge cases no gateway,
telemetria elaborada) fica **congelada** até existir missão real
pelo motor.

### 7. Cortes e adiamentos com gatilho de retorno

Cortado do MVP até prova do caminho: telemetria/routing elaborado,
painel/dashboard, bootstrap completo de repo novo, consenso/
arbitragem executável completo, mesa redonda automática por
calendário, merge queue, mutation testing generalizado, APIs
pagas, Postgres.

Adiado com gatilho explícito: revisão às cegas executável (entra
com a espinha P2), pós-merge check/revert executável (entra com o
App; revert é operação separada verificada), critério de mérito do
revisor além da família (antes da autonomia total), adoção em
abyssal-drillship-3d/sensor-net (depois do piloto), agendamento-
cilios (depois de `escalate_categories` testado), web automático
(só com mecanismo oficial e decisão nova). Nada some sem decisão:
cada item retorna pelo seu gatilho ou é cortado de novo em ADR.

### 8. Emenda 2026-12-29 — teto de rodadas de revisão 3 → 5

Decisão de Rafael durante o PR #25: o teto de rodadas de revisão
por PR sobe de 3 para 5 (`MAX_REVIEW_ROUNDS` no núcleo,
`process.max_review_rounds` no perfil limitado pelo mesmo teto).
Motivo registrado: rodadas consumidas por nits e pela entrada
tardia da decisão de LICENSE estouraram o teto antigo sem impasse
de arbitragem — o teto existe para forçar escalação quando não há
convergência, não para bloquear correção convergente. A regra de
escalação continua: duas rodadas sem convergência escalam para o
humano com duas opções fechadas e recomendação, e estourar 5
rodadas também escala em vez de seguir girando. Alternativa
rejeitada: abrir "novo ciclo" resetando o contador, que enfraqueceria
a monotonicidade do `round` persistido.

## Alternatives Considered

- **Tornar `review-gate` required e seguir**: rejeitado — o
  avaliador vem do head do PR; required só torna obrigatório um
  check que o avaliado pode adulterar.
- **Assinar o `review.json` na branch**: rejeitado como fonte de
  autoridade — quem tem push grava arquivo e assinatura juntos se a
  chave estiver ao alcance do autor/worker; attestation mora fora
  da branch, sob identidade que o autor não controla.
- **App primeiro, confiança depois**: rejeitado — automatizaria um
  gate forjável com identidade forte, pior que gate manual honesto.
- **Postgres/host gerenciado já**: rejeitado — sem contenção medida
  nem missão real, é custo e superfície novos; SQLite local com
  backup/restore testado cobre o MVP.
- **Cron dirigindo canal web**: rejeitado — sessão web é frágil
  (login/CAPTCHA), sem contrato de automação; `DEGRADED_AUTH`
  estacionando e notificando é o comportamento certo.
- **Continuar aprofundando o núcleo antes da espinha**: rejeitado —
  profundidade de julgamento sem caminho executável foi exatamente
  o desvio que o review apontou; congela até a primeira missão.
- **Reverter autonomia máxima**: rejeitado — o destino do ADR 0001
  continua; o review corrigiu caminho e condições, não o objetivo.

## Consequências

- Merge continua exigindo autorização de Rafael por PR/onda até
  gate de confiança + piloto + ativação explícita por repo.
- Passos interativos de Rafael seguem: criar/instalar o GitHub App
  e gerar chaves Groq/OpenRouter, sempre pelo fluxo seguro.
- Issues do MVP foram refinadas/criadas a partir do review geral
  (P0 #15, este ADR #19, espinha, loader de perfil, dívidas,
  distribuição; refinamentos em #4/#5/#6/#7/#11) — o GitHub é o
  registro vivo; este ADR guarda as decisões.
