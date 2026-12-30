# AGENTS.md — regras de processo

Este repositório é o núcleo do orquestrador e segue o próprio
processo que ele impõe aos outros. GitHub é a fonte de verdade.

## Invariants

1. **Revisão cruzada de família distinta.** Quem implementa não aprova
   o próprio trabalho: `author_family != reviewer_family`. Sem revisor
   de outra família disponível, a tarefa estaciona em
   `WAITING_REVIEWER` — autoaprovação nunca é saída.
2. **Review estruturado com `REV-XXX`.** Todo achado de revisão vira
   item `REV-XXX` com severidade, categoria, local e disposition
   obrigatória. Nenhum PR fica pronto para merge com item `PENDING`.
   Fechamentos válidos: `FIXED_IN_PR` (com SHA do commit e CI verde
   depois dele), `DEFERRED_TO_ISSUE` (com número da issue vinculada e
   justificativa de fora de escopo) ou `REJECTED_WITH_RATIONALE`
   (com justificativa e `reviewer_agreed=true` ou `arbitration_ref`
   não vazia — justificativa sozinha não fecha item).
3. **Gate de merge determinístico.** Merge exige: revisão cruzada
   aprovada, nenhum `REV-XXX` pendente, CI verde no SHA exato do head,
   documentação sincronizada com o código e descrição do PR atual.
4. **Fronteira de ressalva.** Micro-melhoria segura ou teste extra
   (até ~50 linhas, sem mudar contrato público) entra no mesmo PR, em
   commit separado, retestada. Melhoria estrutural ou fora de escopo
   vira issue vinculada criada **antes** do merge, com milestone e
   prioridade. Nada fica só numa lista de "aprovado com ressalvas".
5. **Consenso por arbitragem.** Nunca média de opiniões: propostas
   independentes, crítica cruzada, arbitragem contra critérios
   explícitos; alternativas rejeitadas registradas no ADR. Duas
   rodadas sem convergência escalam para o humano com duas opções
   fechadas e uma recomendação. Teto de 5 rodadas de revisão por PR (decisão de Rafael em
   2026-12-29, ADR 0002: nits + LICENSE tardia estouraram 3 sem
   impasse; escalação por não-convergência continua valendo).
   Exceção: uma rodada extra (6ª) só com decisão humana registrada
   no `review.json` (`round_cap_exception`: quem, data, motivo,
   referência, `max_round=6`) **e evidência verificável**
   (`evidence`: comentário do GitHub no próprio PR, conferido via
   API — autor é o owner do repo, `author_association=OWNER`,
   marcador `round-cap-exception: max_round=6` no corpo; sem
   evidência conferida o gate bloqueia fail-closed, autodeclaração
   não concede rodada extra — REV-008) — nunca renumerar p/ furar
   o teto nem virar teto novo (primeiro uso: PR #35, Rafael em
   2026-12-29, corrigir REV-007 com residual TOCTOU p/ o App #5).
6. **Revisão às cegas primeiro.** O revisor recebe primeiro issue +
   ADR/contratos + diff + logs reais de CI; a justificativa do autor
   só depois do veredito inicial.
7. **Auto-verificação não substitui revisão.** O agente de API roda
   1–2 rodadas de auto-verificação com ferramentas reais antes de
   entregar; isso é controle de qualidade do autor, não revisão.
8. **Contrato do `review-gate`.** Todo PR carrega
   `.orchestrator/review.json` na branch com o review estruturado
   mais recente (schema de `orchestrator/review.py`), incluindo
   `head_sha`: o SHA exato do commit revisado. O check compara com o
   head real do PR — aprovação antiga não passa em commit novo.
   Ciclo pós-veredito: o commit que grava o veredito no
   `review.json` não pode conter o próprio SHA, então ele só toca
   `.orchestrator/review.json` sobre o commit revisado, e o check
   aceita esse sucessor apenas se o diff desde o SHA revisado for
   exatamente esse arquivo. Antes da revisão cruzada, o arquivo
   declara honestamente o veredito pendente (ex.:
   `CHANGES_REQUESTED`) e o check fica vermelho — fail-closed, sem
   exceção para arquivo ausente. O workflow ainda não é required no
   ruleset (decisão registrada na issue #2).
9. **Guard gate↔transições.** No store, entrar em `READY_TO_MERGE`
   ou `MERGED` exige `GateResult.allowed is True` registrado para o
   SHA exato do head conhecido — informar SHA divergente não reusa
   gate antigo nem sobrescreve o head; `RETEST → IN_REVIEW` só sem
   novo commit (head conhecido e igual ao registrado), senão volta
   por `CI_PENDING`. `head_sha` vazio/espaços é rejeitado em toda
   escrita.
10. **Provider gateway e famílias.** Família de modelo vem da
    allowlist do núcleo (`orchestrator/families.py`, constante —
    perfil de repo não inventa família; typo não satisfaz revisão
    cruzada). O gateway (`orchestrator/providers.py`, issue #3) só
    seleciona canal `HEALTHY` com capability e vaga de concorrência
    (lease com expiração); revisão exclui a família do autor e, sem
    família distinta, devolve `WAITING_REVIEWER`. Quota marca
    `COOLDOWN_QUOTA` com `cooldown_until` exato que nunca encurta;
    cooldown vencido só habilita probe, e só sucesso de probe
    reabilita — resultado de probe só vale se o canal ainda estiver
    probeável na mesma época monotônica do acquire ao registrar
    (disable/auth/cooldown novo em voo descartam o resultado
    velho, mesmo que o cooldown novo já tenha vencido ou tenha o
    mesmo `cooldown_until` do anterior — fencing token
    `breaker_epoch`, schema v9, REV-009/rodada 4), e outcome
    normal não fecha lease de probe nem lease expirada.
    Auth/CAPTCHA marca `DEGRADED_AUTH` sem expiração nem
    probe (recuperação explícita, notificação ao humano pelo
    chamador). Latência degrada por limiar de timeouts consecutivos.
    Tetos por tarefa (rodadas/requests/tokens) são atômicos e
    fail-closed sem orçamento registrado. Re-registrar canal ou
    alternar kill-switch nunca reseta o circuit breaker.

11. **Evidência verificada, proveniência ainda não (issue #15,
    ADR 0002).** O gate confere existência, não só forma:
    `FIXED_IN_PR` exige commit existente, ancestral do head e
    checks exigidos verdes nele; `DEFERRED_TO_ISSUE` exige issue
    existente; `round_cap_exception` exige comentário de evidência
    do owner no próprio PR conferido via API (autor/associação/
    marcador, REV-008); `docs_sync=SYNCED` é conferido contra o
    diff (código
    sem docs bloqueia); CI verde são os checks exigidos do perfil
    no SHA exato, consultados — não booleano declarado; `round` é
    persistido no store, monotônico por repo+PR+SHA. Verificador
    indisponível bloqueia (fail-closed). Isto **não** é
    proveniência: veredito/famílias seguem autodeclarados e o
    avaliador roda do head do PR até attestation fora da branch +
    verificador independente via App (#5). Entrega ≠ ativação:
    capacidade provada em modo prova não liga autonomia; ativação
    é decisão de Rafael, por repo, após gate de confiança e piloto.

12. **Estados de falha e perfil consumido (issues #11/#17).**
    `ESCALATED` (de `CONSENSUS`/`IN_PROGRESS`/`RETEST`/`IN_REVIEW`/
    `WAITING_REVIEWER`/`ACTION_REQUIRED`), `WAITING_AUTH` (reflexo na tarefa do
    `DEGRADED_AUTH` do canal; estacionar não consome rodada) e
    `CANCELLED` (terminal, de qualquer estado não terminal exceto
    `MERGED`) fazem parte da máquina. Retomada é restrita pela
    origem registrada no store (`RESUME_TARGETS`): `WAITING_AUTH`
    volta exatamente à origem e `ESCALATED` só fecha o impasse —
    nenhum dos dois pula CI ou gate, e estacionar/escalar/retomar
    não troca o `head_sha` registrado (commit novo só entra pelo
    fluxo normal, via `CI_PENDING`). O `orchestrator.yml` é
    validado por schema semântico (`orchestrator/profile.py`,
    chave desconhecida falha) e consumido: `verify.sh` valida,
    o workflow lê `verify.required_checks` pelo loader e o
    gateway nasce dos defaults do perfil
    (`ProviderGateway.from_profile`). Perfil inválido nunca vira
    default silencioso; autonomia atual autônoma sem
    `gatekeeper_app_installed=true` é perfil inválido.

13. **Contratos fechados do núcleo (issue #18).** `head_sha` é
    sempre SHA completo de 40 hex em toda escrita do store (curto
    é ambíguo, não é identidade de gate). `record_outcome` exige
    `lease_id` válido da chamada — outcome sem lease não muda
    estado/cooldown — e `release` nunca remove lease de probe.
    Canal só registra com modelo conhecido do registro do núcleo
    (`family_for_model`) cuja família bate com a declarada, e
    capability do conjunto conhecido; namespace `autor/modelo` precisa ser do autor da família (prefixo sozinho não prova origem), e `host/autor/modelo` só com host agregador conhecido (`groq`, `openrouter`). Orçamento é reserva de
    pior caso no `acquire`, reconciliada ao efetivo reportado
    pelo adaptador (`actual_*`/`reconcile_budget`, discrepância
    registrada, efetivo acima do teto nunca escondido);
    contadores RPM/TPM/RPD por canal bloqueiam antes do 429, com o delta de reconciliação lançado no instante da reserva, não no da reconciliação; custo sozinho acima do teto nunca promete `next_available_at`.
    SQLite: `busy_timeout` explícito de 5s, sem WAL por medição
    (ADR 0002 §3), backup via `Store.backup` com restore testado.

14. **Distribuição pinada (issue #20).** O núcleo é pacote
    instalável (`pyproject.toml`, entrypoints
    `ai-orchestrator-review-gate`/`ai-orchestrator-profile`, versão
    em `orchestrator.__version__`); dependências e actions do CI
    pinadas por versão exata/SHA, sem tag móvel nem `pip install`
    solto. Cobertura é relatório no `verify.sh`, sem gate.
    **Licença GPL-3.0** por decisão de Rafael em 2026-12-29: texto
    oficial completo em `LICENSE`, `pyproject.toml` declara
    `GPL-3.0-only` (sem "or later"). Branch nova não herda aprovação do
    `review.json` da `main`: declara `CHANGES_REQUESTED` honesto no
    primeiro commit (invariant 8).

15. **Walking skeleton supervisionado (issue #16).** A espinha de
    missão (`orchestrator/mission.py`) roda issue → autor → PR →
    CI → revisor de família distinta → gate e para em
    `READY_TO_MERGE` instruindo merge autorizado — nunca mergeia.
    Efeitos externos são idempotentes por chave determinística
    (branch/marker) e transições por `run_id` de passo; checkpoint
    do autor é gravado antes dos efeitos, o bruto de review logo
    após a chamada (antes de `record_outcome`/CI) e o de review é
    atômico com gate+rodada no store — retomar após interrupção
    não rechama adaptador, não recobra orçamento e não duplica
    PR/comentário. CI vermelho limpa `pending_author` antes de
    voltar a `IN_PROGRESS` (head reprovado não reaplica); CI não
    verde com review em mãos aguarda no checkpoint bruto, sem
    queimar a rodada. Rodada de review só é consumida em review
    concluído (falha reconcilia `actual_rounds=0`); sem adaptador
    ou com revisor da família do autor a reserva reconcilia a
    zero; `WAITING_REVIEWER` exclui canais falhos da rodada;
    exceção do adaptador vira `outcome=error` e o canal não é
    reselecionado no mesmo papel+rodada. Lease do revisor vencida
    na retomada — presente expirada ou já removida pelo cleanup —
    reconcilia o orçamento ao efetivo de forma idempotente e
    libera, sem rechamar; "inexistente" nunca é assumido como já
    reconciliado. CI é reconsultado no head
    antes do revisor e antes de fechar o gate. `head_sha` do `inspect` vem só da
    tarefa no store. Sem fingir proveniência nem autonomia.

16. **Harness API + sandbox (issue #4).** Adaptador Gemini real
    (`orchestrator/harness.py`, modelo free registrado, chave só
    pelo cofre/surrogate, usage real reconciliado — ausente/
    inválido não é zero, a reserva autorizada vale —, quota/auth
    mapeados) com auto-verificação de 1–2 rodadas registrada
    separadamente da revisão cruzada. Nenhuma chamada de API sai
    sem autorização do motor por chamada (`authorize_call` no
    gateway: a reserva inicial do `acquire` já autoriza a 1ª
    chamada — primeira autorização só cobra atomicamente o delta
    acima do pior caso reservado, seguintes cobram integral;
    orçamento de 1 request chama uma vez), reserva atômica de pior caso,
    `maxOutputTokens` imposto, teto de requests por papel; sem
    autorização/teto, não chama; reserva viva anterior à schema
    v6 migra com `authorized_calls=1` — pode já ter consumido
    chamada sem `authorize_call`, e a próxima não vira "1ª"
    subcobrada). Verify que não fica verde é
    outcome distinto `verify_failed` (sem PR/review), com
    evidência registrada na missão e entregue ao revisor. Ferramentas só da allowlist
    `tools.allowed` do perfil, impostas no código: conteúdo de
    issue/PR/diff/log é dado não confiável e não concede
    ferramenta nem muda regra; deny de governança (`AGENTS.md`,
    `orchestrator.yml`, `.github/workflows/*`,
    `.orchestrator/review.json`) sobre path canonicalizado e
    destino resolvido (segmento `..`/`.`/barra dupla e symlink de
    pai não furam), busca sem seguir symlink, path só no worktree
    descartável, sem shell livre/push/merge. `run_verify` roda só
    o comando do perfil, env limpo sem segredos, timeout, saída
    em streaming com teto de bytes (kill do grupo ao estourar),
    rlimits de CPU/memória/arquivo e watchdog do namespace PID
    inteiro (processos/RSS/CPU via /proc pelo inode do namespace
    do `--info-fd` — descendente `setsid` não escapa das
    estatísticas nem do kill, e nenhum descendente sobrevive ao
    verify) + quota agregada de armazenamento/inodes de
    `/work` + `/tmp` (tmpfs com `--size` como teto duro, watchdog
    somando bytes alocados/inodes dos dois lados, diretório
    ilegível é não-verificável e mata fail-closed — arquivo
    individual abaixo do `RLIMIT_FSIZE` não enche disco/RAM em
    agregado; rodada 4: quota é RÍGIDA de filesystem — `/work`
    e `/tmp` são subdirs do mesmo tmpfs montado pelo wrapper em
    user+mount namespace com `size=` + `nr_inodes=`, escrita
    concorrente bate ENOSPC no kernel sem janela de poll, seed/
    sync-back espelham só regular/dir sem `.git` e sem symlink
    p/ fora, limitados pela quota; scanner de storage/busca é
    incremental com teto de visitas, sem materializar paths;
    exceção pós-Popen cai em cleanup garantido que mata
    grupo+namespace, espera e fecha fds), sempre
    sob bubblewrap (rede isolada, FS
    somente-leitura exceto worktree/`/tmp`); sem bubblewrap,
    recusa fail-closed — sem fallback de processo. Famílias/rodada/head do review vêm do motor,
    nunca do modelo. CLI `--gemini` é supervisionada: GitHub segue
    fake; cliente real é a CLI `--github` (invariant 17), App é #5.

17. **Cliente GitHub real supervisionado (issues #16/#4).**
    `orchestrator/github_client.py` implementa o contrato da
    espinha sobre a API real: REST só via cofre/surrogate
    (`custom.github-api`, redirect recusado, token nunca em
    código/log/env/exceção), push da branch da missão por git SSH
    do checkout local (origin precisa ser o repo do perfil e o
    commit do autor precisa existir localmente — SHA fantasma é
    fail-closed, sem PR). Só branch `mission/<task>` é empurrada/
    vira PR (`main`/`master` recusadas por construção); remoto já
    no head exato é no-op, divergente atualiza com
    `--force-with-lease` ancorado no SHA observado. PR/comentário
    são idempotentes por reconsulta (PR aberto head+base, marker
    HTML paginado): 422/corrida/resposta perdida — inclusive
    exceção de transporte no POST (efeito ambíguo) — reconsultam o
    efeito antes de repetir POST; retry (429/5xx, `Retry-After`
    com teto) nunca duplica. `comment_once` serializa check+POST
    por lock thread+arquivo (mesmo host) e reconcilia duplicata
    de corrida externa mantendo o comentário mais antigo.
    Exceção do transporte/pusher nunca atravessa nem encadeia
    (`from None`, só o tipo) — causa pode carregar header/
    credencial; `TimeoutExpired` do git (cmd/stdout/stderr
    parciais na bagagem) vira `GitHubError` sanitizado, sem ecoar
    saída. Mensagem/stderr ecoados passam por redação
    genérica (`_redact`): Authorization de qualquer esquema,
    header-like (nome hifenizado ou sensível, cookie incluído),
    userinfo de URL e parâmetro sensível de query/fragmento/form
    somem por construção, sem depender do formato do token. Checks são check-runs paginados no
    SHA exato, conclusão mais recente por nome, rodando é status
    (nunca verde presumido). O cliente **não expõe merge/
    aprovação**: CLI `--github` (implica autor Gemini real,
    revisor segue família distinta supervisionada) para em
    `READY_TO_MERGE` como o fake; autonomia continua gated no
    App (#5) + proveniência (#15).

18. **Trava fake + evidência na missão + CI allowlist (issues
    #30/#31, review geral 2).** Execução simulada nunca fecha
    gate — identidade é de quem executou, pelo registro confiável
    do núcleo (`mission._real_adapter_types`: só classe concreta
    listada, tipo exato — atributo autodeclarado não basta,
    subclasse do fake ou de adaptador real e desconhecido são
    simulados; fake sob canal real continua fake; e a
    proveniência do transporte conta: adaptador real só nasce da
    factory de produção do núcleo (`GeminiAdapter.production()`,
    transporte do cofre) — transporte injetado
    (`simulated()`) ou trocado pós-factory marca a execução como
    simulada na chamada, e trocar de volta não apaga; construção
    direta sem factory é recusada) somada ao
    canal fake registrado: autor ou
    revisor fake com `APPROVED` escala para humano com motivo
    explícito — `READY_TO_MERGE` exige autor e revisor reais de
    famílias distintas. Custo de canal fake é marcado à parte no
    `inspect` (`fake_requests`/`fake_tokens`/`fake_rounds`,
    `simulated=true`), nunca somado como custo real (orçamento
    interno segue contando, conservador). O gate da missão aplica
    sempre (sem opt-in) a mesma verificação de evidência
    do CLI do review-gate (`evidence.py` via cliente real por
    surrogate: `FIXED_IN_PR`/`DEFERRED_TO_ISSUE` existem, checks
    verdes no SHA exato, `docs_sync` contra os arquivos reais do
    PR); sem verificador/diff, bloqueia fail-closed. CI verde é
    allowlist em todos os caminhos: só conclusão `success` conta;
    `neutral`/`skipped`/`action_required`/`stale`/
    `startup_failure`/desconhecida/ausente bloqueiam, pendente é
    só status de execução conhecido; rerun novo `queued` (sem
    timestamps, id maior) é o check mais recente e esconde
    sucesso antigo nos dois clientes de check-runs.

19. **Governança do verificador + integridade da missão (issues
    #32/#33, review geral 2).** Deny de governança inclui
    `scripts/verify.sh`, `pyproject.toml`, `.orchestrator/*`,
    `.gitattributes` e `.gitmodules`, além dos anteriores: o
    agente não edita o que decide se o trabalho está correto.
    Sync-back do sandbox valida governança contra o seed antes de
    espelhar — verify que modifica/apaga/cria governança não
    sincroniza nada de volta (`ORCH_GOVERNANCE_SYNC_DENIED`), e
    verify/commit recusam governança divergente da `base_sha`;
    sync nunca escreve através de symlink do destino nem de
    symlink de pai (link é removido e recriado, abertura
    `O_NOFOLLOW` — arquivo que substitui symlink p/ governança
    no sandbox, ou diretório que substitui pai symlink p/
    `scripts/`, não escreve nela no host depois do guard) e
    symlink de diretório dentro de governança entra no snapshot
    comparado.
    Git do harness é plumbing isolado: worktree `--no-checkout`
    populado por `ls-tree`/`cat-file` da base (sem smudge filter,
    sem post-checkout hook, sem copytree), commit por
    `hash-object --no-filters` + `update-index` + `commit-tree`
    (sem clean filter/hook), diff `--no-textconv --no-ext-diff`,
    `core.hooksPath=/dev/null` e config global/systema fora.
    Missão só avança com issue completa (`get_issue` fail-closed:
    number/state/title/body conferidos antes de adquirir canal —
    falha não chama adaptador nem consome orçamento) e com
    `base_sha` remota fixada na criação, reconferida antes e
    depois de cada efeito externo de autor/PR/review/gate —
    inclusive depois da reconsulta de CI do checkpoint, antes
    do comentário de review — e contra o `base_sha` capturado
    pelo GitHub no PR (TOCTOU entre conferir a branch e abrir o
    PR/comentar não transiciona nem comenta sobre base movida):
    comentário de autor/review carrega `base_sha`/`head_sha` e,
    se a base mover durante/depois do `comment_once` (inclusive
    exceção ambígua do POST ou hook pós-efeito, e na reconferência
    final antes de transicionar), o comentário obsoleto é apagado
    do PR (`delete_comment` por marker, mesmo lock do
    `comment_once`; falha ao apagar bloqueia com correção manual
    explícita) e a missão bloqueia com notificação, sem
    transicionar (rebase+reteste ou escalação humana, nunca gate
    sobre diff velho). Janela residual: base pode mover depois do
    último recheck imediatamente anterior à transição — nenhum
    recheck fecha isso. Semântica correta: `READY_TO_MERGE` é
    autorização **vinculada** à `base_sha` avaliada
    (`gate_base_sha`/`ready_base_sha` no checkpoint e no
    `inspect`, com `merge_requires_base_revalidation` e
    `merge_authorization.authorized=false` — estado sozinho nunca
    autoriza merge); consumo/merge exige
    `revalidate_ready_to_merge()` no ato, conferindo estado,
    gate `allowed` p/ o head exato, gate sobre a base vinculada
    e base atual == vinculada — base movida/indisponível depois
    do recheck/transição não autoriza merge (fail-closed,
    rebase+reteste/escalação), e autorização humana/App (#5)
    segue separada. Checkpoint de gate sem `base_sha` explícita
    (ausente/`None`/inválida/divergente da missão) bloqueia
    fail-closed antes de efeito/transição — base nunca é
    atribuída retroativamente a checkpoint sem proveniência.
    Lock por missão com fencing token monotônico (store
    schema v7, tombstone sem reset) e heartbeat de renovação
    durante chamada longa/efeito externo: TTL não vence no meio
    p/ outro executor assumir, takeover detectado recusa escrita
    e efeito seguinte, fence é conferido antes de cada efeito
    externo e escrita de executor obsoleto — save, transição e
    checkpoint de review — é recusada na mesma transação.

20. **Pré-missão real (issue #41, review geral 3).** Autor Gemini
    API não é cego: prompt leva árvore do worktree e `ctx["review"]`
    em rodada >1, e o modelo lê o repo por tool-loop allowlisted
    (`list_files`/`read_file`/`search_text`, só leitura, só
    worktree do sandbox, tetos de chamadas/resultados, cada
    chamada autorizada pelo motor) — ferramenta fora da allowlist
    vira erro devolvido, nunca execução; sem shell/host/credencial.
    `_build_tree` parte da árvore da base e aplica o worktree:
    arquivo rastreado que casa com `.gitignore` nunca some do
    commit, novo ignorado fica fora, tracked ausente é deleção;
    diff não persiste objetos no `.git` compartilhado (só commit).
    Rodada 1 do PR #42: teto de tool-loop é por operação (lote
    não fura), `read_file` abre com `O_NOFOLLOW` por componente
    (symlink final/pai nunca seguido), gitlink/submódulo é
    preservado como placeholder e remoção/conversão bloqueia, e
    `list_files` sinaliza truncamento (`truncated`/`reason`).
    Rodada 2: conteúdo dentro do placeholder de gitlink bloqueia
    (nunca descartado em silêncio) e `OSError` de corrida em
    `list_files` (iteração/`is_dir`) vira truncamento explícito.
    Rodada 3: a checagem do placeholder fixa o diretório por fd
    (`O_DIRECTORY|O_NOFOLLOW` por componente via `dir_fd`,
    `scandir(fd)`) — trocar o placeholder por symlink entre
    conferir e listar (TOCTOU) não redireciona a listagem, e
    symlink já presente na abertura bloqueia como substituição.
    Modo real (`--gemini`/`--github`) nunca tem autor fake:
    `fake-anthropic` só capability `review` e
    `require_real_author` recusa autor simulado antes de chamar.
    Watchdog de storage: entrada que some entre scandir/stat
    (race sob carga) não é "não-verificável" — só diretório
    ilegível esconde conteúdo e mata fail-closed.
21. **Transitório do provedor (issue #46).** 408/500/502/503/504
    é outcome `transient` com `http_status` registrado (evidência
    e `blocked_reason`), nunca `error` genérico: canal entra em
    cooldown curto (Retry-After ou cooldown de latência), missão
    estaciona com `next_available_at` sem marcar o canal como
    failed da rodada, e `resume` na mesma task após vencer faz
    half-open — a chamada real do `acquire` é o probe (lease e
    orçamento normais; sucesso reabilita, transient rearma).
    Half-open é exclusivo e atômico: só com zero leases ativas no
    canal (concurrency não autoriza stampede nem lease concorrente
    com probe), lease marcada `half_open` com a época provada.
    Fencing é por época monotônica (`breaker_epoch` em
    `provider_state`, incrementada a cada transição/rearm —
    inclusive rearm com `cooldown_until` idêntico, colisão de
    timestamp — e gravada na lease como token, schema v9; lease
    legada sem época nunca fecha probe/half-open). Resultado de
    lease de época anterior ao rearm é descartado sem crash e sem
    sobrescrever o estado vigente (auth/quota velhos só apertam o
    breaker); sucesso que não é do half-open exclusivo nunca
    reabilita. Probe explícito tem o mesmo fencing:
    `record_probe_result` descarta resultado cuja época difere da
    vigente, mesmo com cooldown já vencido (REV-009). Timeout que
    rearma — limiar de latência ou falha de probe, mesmo abaixo do
    limiar — incrementa a época como quota/transient/auth, mesmo
    com status/`cooldown_until` idênticos (colisão de timestamp,
    REV-011); timeout abaixo do limiar em HEALTHY não invalida
    leases concorrentes.

## Autonomia e merge (estado atual)

O objetivo do sistema é autonomia máxima: missão entra, resultado
final sai, sem aprovação manual de merge, com um GitHub App porteiro
aprovando/mergeando só quando o gate fecha (ADR 0001, ponto 3).

**Até o App porteiro estar instalado e ativado neste repositório, a
regra vigente é a atual: merge só com autorização de Rafael por PR ou
onda nomeada.** Desenhar autonomia futura não autoriza merge hoje.

## Fluxo de trabalho

- Trabalho em branch + PR contra `main`; sem push direto na `main`
  (exceção única: o commit de bootstrap do repositório vazio).
- Issue antes de código, no padrão completo: contexto, escopo,
  critérios de aceite, fora de escopo, labels, milestone, assignee.
- PR com resumo, contagem exata de testes, commit e o que não foi
  testado; referenciar a issue (`Refs #N` ou `Closes #N`).
- `./scripts/verify.sh` verde localmente antes de abrir o PR; CI
  verde no SHA exato antes de pedir merge.
- Sem segredos, tokens ou estado operacional (SQLite, cooldowns,
  métricas) neste repositório. Credenciais entram só por fluxo
  seguro, nunca em chat, commit ou log.
- Mudanças nos invariants de segurança do próprio orquestrador nunca
  são autônomas: proposta via PR revisável, decisão humana.
