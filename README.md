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

O store (`orchestrator/store.py`) guarda tarefas, eventos
append-only, runs idempotentes por `run_id`, locks lógicos com
expiração e registros de gate por SHA, com schema versionado e
migração idempotente. Caminho default:
`~/.local/state/ai-orchestrator/state.sqlite3` (ou
`ORCHESTRATOR_STATE_DB`). Transições passam pela máquina de estados
e pelo guard da issue #10: `READY_TO_MERGE`/`MERGED` exigem gate
fechado registrado para o SHA exato; `RETEST → IN_REVIEW` só sem
novo commit.

Cada PR carrega `.orchestrator/review.json` com o review estruturado
mais recente; o workflow `review-gate` valida o arquivo e falha
fechado sem ele ou com gate aberto (contrato no `AGENTS.md`). Desde
a fatia 1 da issue #15, o gate também verifica evidência contra a
API do GitHub (`orchestrator/evidence.py`): commit de `FIXED_IN_PR`
existente/ancestral com checks verdes, issue de
`DEFERRED_TO_ISSUE` existente, comentário de evidência do owner
no próprio PR para `round_cap_exception` (rodada acima do teto
não é autodeclarada), `docs_sync` conferido contra o diff
e checks exigidos do perfil no SHA exato. Proveniência
(attestation fora da branch + verificador independente do PR)
ainda não existe e exige o App porteiro — ver ADR 0002.

O provider gateway (`orchestrator/providers.py`) decide qual canal
(provedor/modelo/canal web ou API) pode ser chamado agora, sem fazer
a chamada: estado persistido no store (schema v9), seleção por
capability excluindo a família do autor na revisão
(`WAITING_REVIEWER` sem família distinta, nunca autoaprovação),
circuit breaker de cota com `cooldown_until` exato e probe/
half-open exclusivo (um por canal, resultado velho após rearm
descartado sem sobrescrever — probe idem, fencing por época
monotônica, inclusive rearm por timeout com timestamp idêntico),
5xx transitório com cooldown e retomada na mesma
missão (#46), `DEGRADED_AUTH` sem loop em CAPTCHA/login, degradação por
latência, leases de concorrência com expiração e tetos por tarefa
(rodadas/requests/tokens) atômicos como reserva de pior caso,
reconciliados ao consumo efetivo reportado pelo adaptador, com
contadores RPM/TPM/RPD por canal. Famílias de modelo vêm da
allowlist e do registro model→família do núcleo
(`orchestrator/families.py`): typo não cria família nova e modelo
não se declara de outra família. `record_outcome` exige a lease
da chamada; `head_sha` é sempre SHA completo de 40 hex.

## Walking skeleton de missão (issue #16, fatia fake)

`orchestrator/mission.py` é a espinha supervisionada: CLI de missão
(criar/retomar/inspecionar), cliente GitHub injetável e loop
issue → autor (gateway) → branch/PR idempotentes → CI no head →
revisor de família distinta → review estruturado → gate. Canal
fake nunca fecha o gate (#30, identidade de execução pelo
registro confiável do núcleo — só adaptador real concreto via
factory de produção (transporte injetado/trocado é simulado), tipo
exato; atributo autodeclarado e subclasse do fake não bastam):
simulação
aprovada escala para
humano com motivo explícito e custo fake marcado à parte no
`inspect`; `READY_TO_MERGE` exige autor e revisor reais, sempre
**sem merge** (merge segue exigindo autorização humana). Estado da missão persiste no store (schema v9);
checkpoints de autor (antes dos efeitos externos), bruto de
review (antes de outcome/CI) e de review (atômico com
gate+rodada) fazem retomar após interrupção sem
rechamar adaptador, recobrar orçamento ou duplicar PR/comentário.
CI é reconsultado no head antes do revisor e do gate; rodada de
review só conta quando o review conclui. Custo por missão (rodadas,
requests, tokens, tempo manual/decorrido) sai no `inspect`.
`WAITING_REVIEWER`, cooldown com reroteamento, `WAITING_AUTH` e
teto de orçamento são representados. Cliente GitHub real entrou supervisionado (seção abaixo);
missão real pequena segue critério restante da #16:

```bash
ai-orchestrator-mission create m1 --fake --issue 16
ai-orchestrator-mission run m1 --fake
ai-orchestrator-mission inspect m1 --fake
```

## Harness Gemini API + sandbox (issue #4)

`orchestrator/harness.py`: adaptador Gemini API real
(`gemini-4-hydrogen`, free tier; chave só pelo cofre, surrogate —
nunca em código/log/env), usage real (`usageMetadata`) reconciliado
no orçamento — usage ausente/inválido não é zero: a reserva
autorizada vale. Cada chamada pede autorização ao motor antes de
sair (`authorize_call`: a reserva inicial já autoriza a 1ª
chamada e só o delta acima dela é cobrado; seguintes, integral),
`maxOutputTokens` imposto; sem teto, não chama), 429→quota com
retry-after, 401/403→auth. O agente lê o repo por tool-loop allowlisted de leitura
(árvore no prompt, `list_files`/`read_file`/`search_text` com
tetos por operação, `read_file` sem seguir symlink
(`O_NOFOLLOW`), `list_files` com truncamento explícito (inclusive
corrida `OSError`), gitlink preservado (conteúdo no placeholder
bloqueia; checagem por fd `O_DIRECTORY|O_NOFOLLOW`+`scandir(fd)`,
troca por symlink no meio não redireciona), review da rodada
anterior no ctx — #41) e propõe
arquivos em JSON; quem impõe permissão é o código das
ferramentas (allowlist `tools.allowed` do perfil:
`list_files`/`read_file`/`search_text`/`write_file`/`run_verify`), com deny de
governança (`AGENTS.md`, `orchestrator.yml`, `scripts/verify.sh`,
`pyproject.toml`, `.github/workflows/*`, `.orchestrator/*`,
`.gitattributes`, `.gitmodules` — #32) sobre o path canonicalizado
e o destino
resolvido (symlink de pai não fura), busca sem seguir symlink, path
só dentro do worktree descartável
e conteúdo de issue/diff tratado como dado não confiável. Sem shell
livre, push ou merge. Auto-verificação de 1–2 rodadas roda o verify
do perfil no sandbox e corrige com o log; verify que não fica verde
é outcome distinto `verify_failed` (sem PR/review), com evidência
(diff, log, verificado/não verificado, riscos) registrada na missão
e entregue ao revisor, separada da revisão cruzada.
Sandbox: bubblewrap obrigatório (namespaces, rede isolada,
filesystem somente-leitura exceto worktree/`/tmp`, env limpo sem
segredos, timeout, saída em streaming com teto, rlimits de
CPU/memória, watchdog do namespace PID inteiro — descendente
`setsid` conta nas estatísticas, morre no kill e nenhum
descendente sobrevive ao verify — e quota agregada RÍGIDA de
armazenamento/inodes: `/work` + `/tmp` subdirs do mesmo tmpfs
`size=` + `nr_inodes=` via unshare, ENOSPC no kernel sem janela
de poll, sync-back limitado pela quota, com guard de
governança e sem escrever através de symlink do destino ou
de pai —
verify que toca governança não sincroniza nada de volta);
worktree nasce `--no-checkout` da `base_sha` fixada da
missão, populado e commitado por plumbing git sem hooks/filtros
(#32/#33);
sem bubblewrap, `run_verify` recusa
(fail-closed, sem fallback de processo). CLI supervisionada (GitHub fake, sem
push): `ai-orchestrator-mission run m1 --gemini --repo-path .`

## Cliente GitHub real (issues #16/#4, supervisionado)

`orchestrator/github_client.py`: REST via cofre/surrogate
(`custom.github-api`; token nunca em código/log/env/exceção,
redirect recusado) + push git SSH da branch `mission/<task>` a
partir do checkout local (origin conferido contra o repo do
perfil, commit do autor precisa existir localmente). PR aberto
head+base e comentário por marker HTML são consultados antes de
criar e reconsultados após 422/resposta perdida/exceção ambígua
no POST — retry em 429/5xx (`Retry-After` com teto) nunca duplica
PR/comentário; comentário concorrente é serializado por lock e
duplicata externa é reconciliada (fica o mais antigo). Exceções
não encadeiam a causa do transporte, timeout do git vira erro
sanitizado sem ecoar stdout/stderr parciais, e mensagem/stderr
ecoados passam por redação genérica de credencial (Authorization
de qualquer esquema, header-like, userinfo de URL, query sensível).
Checks são check-runs reais paginados no SHA exato (conclusão
mais recente; rodando é status, nunca verde presumido). Sem
merge/aprovação no cliente. O gate da missão aplica sempre
(sem opt-in) a mesma verificação de evidência do review-gate
(`evidence.py`: FIXED/DEFERRED existem, checks no SHA exato,
`docs_sync` contra os arquivos reais do PR) e CI verde é
allowlist — só `success`; `neutral`/`skipped`/desconhecido
bloqueiam (#30/#31). Integridade pré-missão (#33): issue
completa ou nada (`get_issue` fail-closed antes de adquirir
canal), `base_sha` remota fixada na criação, reconferida antes
e depois de cada efeito externo — inclusive após a reconsulta
de CI do checkpoint, antes do comentário de review — e contra
o `base_sha` do PR (base movida no meio bloqueia sem
transição; comentário de autor/review carrega `base_sha`/
`head_sha` e, se a base mover durante/depois do
`comment_once`, o comentário obsoleto é apagado do PR e o
humano é notificado; `READY_TO_MERGE` é vinculado à
`base_sha` avaliada — `inspect` mostra `ready_to_merge_base_sha`
e merge exige `revalidate_ready_to_merge()` no consumo, pois a
base pode mover depois do último recheck pré-transição;
checkpoint sem `base_sha` explícita bloqueia fail-closed, sem
atribuição retroativa), lock por missão
com fencing token monotônico e heartbeat de renovação durante
chamada longa (dois executores não executam; takeover/escrita
obsoleta é recusado antes do efeito seguinte). Revisor ainda fake trava o gate: a
missão escala em vez de fingir aprovação.

```bash
ai-orchestrator-mission run m1 --github --repo-path . --issue 16
# --github implica autor Gemini real; revisor fake trava o
# gate (#30) até adaptador real de outra família
```

## Decisões

As decisões fundadoras estão em
[`docs/adr/0001-orquestrador-v2-decisoes-fundadoras.md`](docs/adr/0001-orquestrador-v2-decisoes-fundadoras.md);
confiança, operação, prioridades recalculadas e cortes do MVP em
[`docs/adr/0002-confianca-operacao-e-cortes.md`](docs/adr/0002-confianca-operacao-e-cortes.md).
Regras de processo para agentes e humanos: [`AGENTS.md`](AGENTS.md).
Perfil deste repositório: [`orchestrator.yml`](orchestrator.yml),
validado por schema semântico e consumido pelo código
(`orchestrator/profile.py`: checks exigidos, defaults do gateway,
autonomia/escalação validados; inválido falha fechado). A máquina
de estados inclui `ESCALATED`, `WAITING_AUTH` e `CANCELLED`
(terminal), com retomada restrita pela origem no store.

## Desenvolvimento

```bash
./scripts/verify.sh
```

Roda compilação, validação do perfil e a suíte de testes unitários
(com relatório de cobertura quando o extra `[dev]` está instalado —
relatório, sem gate).

## Distribuição

Pacote instalável a partir do checkout (versão pinável pelos repos
participantes; publicação em PyPI está fora de escopo, issue #20):

```bash
python3 -m pip install .
ai-orchestrator-review-gate --help
ai-orchestrator-profile orchestrator.yml
ai-orchestrator-mission --help
./scripts/test-clean-install.sh   # venv novo + entrypoints
# PYTHON=<interpretador> escolhe a base do venv (CI passa o do setup-python)
```

Dependências e actions do CI são pinadas por versão exata/SHA
(`pyproject.toml`, `.github/workflows/ci.yml`) — nada de tag móvel
nem `pip install` solto.

**Licença: GPL-3.0** (decisão de Rafael em 2026-12-29, issue #20).
O texto oficial completo está em [`LICENSE`](LICENSE) e o
`pyproject.toml` declara `GPL-3.0-only` — sem declaração
"or later".

O `.orchestrator/review.json` mergeado na `main` é o veredito do
último PR, não um passe para o próximo: branch nova herda o arquivo
aprovado antigo, mas o gate o rejeita (o `head_sha` revisado não é o
head novo e o diff desde ele toca código). O ciclo correto é a
branch declarar `CHANGES_REQUESTED` honesto no primeiro commit e só
gravar `APPROVED` no commit pós-veredito, tocando só esse arquivo
(contrato no `AGENTS.md`, invariant 8).
