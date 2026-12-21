# Smells Like Tech AI Hub — especificação executável para Codex

**Versão:** 1.0 | **Data:** 13/12/2026 | **Host:** Windows 11 / PowerShell 7 (ou WSL2 quando necessário) | **Conta:** conta do usuário

> Este documento é o contrato de implementação do projeto. O agente deve executar as etapas, criar arquivos, instalar ferramentas autorizadas, validar resultados e registrar evidências. Não deve apenas responder com um tutorial. A implementação não está previamente realizada nem testada na conta do usuário. Valores de VRAM e CCUs são estimativas ou benefícios anunciados, não garantias de disponibilidade. Revalidar documentação e versões no momento da execução.

## 1. Missão e limites de autorização

Construir uma central reutilizável de agentes de desenvolvimento no PC, com inferência de modelos de pesos abertos em GPUs temporárias do Google Colab, quando a modalidade de conexão for suportada e permitida. Manter código-fonte e ferramentas de desenvolvimento no PC por padrão. Permitir seleção de projetos, modelos, agentes, orçamento, início/fim de sessão e auditoria de consumo. Operar sem comprar créditos, assinar serviços adicionais, cadastrar cartão ou ativar faturamento automaticamente. Não confundir a assinatura Google AI Pro com uma conta GCP faturável ou com acesso ilimitado a GPUs.

- Pode criar e modificar arquivos dentro deste projeto, instalar ferramentas oficiais gratuitas e configurar integrações com aprovação normal do sistema. Não modificar projetos de terceiros sem seleção explícita, nem sobrescrever configurações globais sem backup.
- Pedir intervenção humana para login, escolha da conta, MFA, consentimento OAuth, elevação administrativa e autorização de qualquer gasto adicional. Não ler senhas, cookies, tokens, perfis de navegador ou cofres de credenciais; não capturar dados de autenticação em logs. Usar o navegador autorizado apenas para o fluxo legítimo de autenticação e conferência de assinatura. Se o agente não tiver controle de navegador, abrir a URL oficial para o usuário.
- Antes de provisionar qualquer GPU, mostrar saldo, limite da sessão, custo estimado (se conhecido), hardware pretendido, e obter uma autorização explícita para a primeira sessão. A política aprovada pode autorizar sessões posteriores dentro dos limites, mas nunca compras ou consumo sem limite.
- Não usar túneis públicos, proxies remotos de terceiros, técnicas de keep-alive artificial, múltiplas contas, evasão de limites ou serviços desvinculados de computação interativa. A FAQ do Colab permite certas modalidades de controle remoto para contas pagas com saldo positivo, mas mantém outras proibições para todos os runtimes gerenciados. Não interpretar isso como autorização irrestrita para operar uma API permanente. Caso uso de inferência remota para agentes locais não seja confirmado como compatível, usar execução interativa em notebook/CLI e desabilitar a integração remota direta. Não trocar para GCP/Enterprise sem autorização separada de custos.
- Conta, plano, saldo, lista de aceleradores, compatibilidade SSH e preços por hora são fatos a verificar; não pressupor que 196 GB sejam VRAM. Não afirmar sucesso sem evidência observada.

## 2. Arquitetura e escopo

```text
Windows — AI Hub CLI + painel local + SQLite
  |-- adapters: OpenCode / Codex CLI / Aider / Goose / Cline / OpenHands
  |-- catálogo de modelos e perfis de contexto
  |-- supervisor: orçamento, lease, inventário, telemetria e encerramento
  |-- backend local: Ollama (CPU/GPU) opcional
  |-- backend Colab: google-colab-cli / MCP oficial
        |-- sessão explicitamente nomeada e temporária
        |-- GPU detectada: NVIDIA, VRAM por dispositivo, RAM e disco
        |-- inferência Ollama / llama.cpp / vLLM (um motor por sessão)
        |-- canal oficial e autenticado; serviço em loopback
        |-- encerramento e verificação de liberação do runtime
```

Escolha de implementação (alterável se houver motivo técnico registrado): Python 3.11+ para orquestração, Typer para CLI, SQLite para histórico, FastAPI + HTML/CSS/JS local para painel sem dependência de serviços externos, PowerShell 7 para bootstrap e launchers. Não instalar Rust/.NET/Node/Docker apenas para o painel; instalar os pré-requisitos de cada agente somente quando necessários. O painel deve escutar exclusivamente em 127.0.0.1, com proteção contra CSRF, validação de Host/Origin e token de sessão em operações mutáveis. Não expor o painel à rede. Use dependências com versões verificadas e travadas. Se houver ambiente Python já funcional, reutilizar sem alterar outros projetos.

### 2.1 Estrutura a gerar

```text
SmellsLikeTech-AIHub/
  AGENTS.md                     # este contrato, preservado
  README.md                     # instalação e uso reais, comandos testados
  .gitignore
  pyproject.toml
  uv.lock                       # ou lock equivalente
  bootstrap.ps1
  start-hub.ps1
  stop-hub.ps1
  config/
    settings.example.toml
    models.yaml
    agents.yaml
    budget.example.toml
  src/aihub/
    cli.py
    api.py
    settings.py
    supervisor.py
    budget.py
    storage.py
    telemetry.py
    backends/{local,colab}.py
    providers/{ollama,openai_compatible}.py
    agents/                     # adaptadores individuais
    web/                        # interface em português
  scripts/
    install-agents.ps1
    doctor.ps1
    verify-colab.ps1
    emergency-stop.ps1
  colab/
    setup.ipynb
    probe.py
    install_engine.py
    benchmark.py
    shutdown.py
  tests/{unit,integration,fixtures}/
  docs/{ARCHITECTURE,SECURITY,RECOVERY,STATUS}.md
  reports/                      # relatórios sanitizados, ignorar dados privados
  state/                        # SQLite, locks e logs locais; gitignored
```

Não copiar caches de modelos, pesos, bancos privados, tokens ou configurações reais para Git. Inicializar Git local se ausente. Não publicar repositório. Implementar em etapas e atualizar docs/STATUS.md ao término de cada uma com commits locais, evidências, pendências e próximo comando de retomada.

## 3. Fase A — inventário e autenticação

1. Inventariar Windows, CPU, RAM, GPU/VRAM local, espaço livre, PowerShell, Python/uv, Git, OpenSSH, Node/npm, WSL, Docker, VS Code, Codex, agentes já existentes. Não reinstalar o que estiver funcional. Identificar conflitos de portas, PATH e processos. Registrar apenas dados necessários, sem caminhos de arquivos pessoais no relatório compartilhável.
2. Conferir fontes oficiais da seção 12, instalar a versão estável atual de `google-colab-cli` via `uv tool install google-colab-cli` (alternativa `pip install google-colab-cli` em ambiente isolado); verificar `colab version`, `colab --help` e ajuda de subcomandos. Não usar comandos que não existam na versão instalada.
3. Abrir `https://colab.research.google.com/` e `https://one.google.com/` no navegador autorizado, pedir ao usuário confirmar conta Google AI Pro e verificar a assinatura na configuração do Colab. Não usar automação de preenchimento de senha. Preferir OAuth nativo do CLI, iniciado pelo humano em terminal, com consentimento no navegador. Primeira operação não faturável: `colab usage` ou `colab sessions`; confirmar identidade por método suportado sem registrar email completo. `colab auth` é autenticação dentro da VM para GCP, não é o login do CLI; não executar por padrão.
4. Ler o `colab-operator/SKILL.md` oficial da versão corrente. Opcionalmente integrar `googlecolab/colab-mcp` como servidor MCP stdio, usando release/commit revisado e instruções oficiais de configuração do Codex. Validar permissões. Não dar ao MCP de provisionamento acesso irrestrito aos agentes secundários: todas as criações/encerramentos passam pelo supervisor, não por ferramentas que ignorem orçamento.
5. Executar `colab usage`, `colab sessions` e registrar saldo, taxa agregada CCU/h e quantidade de sessões. Confirmar se o plano anuncia 200 CCUs/mês; usar o saldo real, não o valor nominal. O ciclo pode ser ligado à data de assinatura, não ao dia 1. Não criar VM neste passo. Se não houver saldo, autenticação ou suporte, entregar instalação local e parar a parte remota.

## 4. Fase B — política de CCUs ANTES de alocar GPU

### 4.1 Configuração inicial sugerida

```toml
[budget]
nominal_monthly_ccu = 200.0
monthly_cap_ccu = 180.0
reserve_ccu = 20.0
session_cap_ccu = 12.0
first_smoke_cap_ccu = 2.0
session_max_minutes = 120
idle_stop_minutes = 10
poll_active_seconds = 60
max_managed_sessions = 1
warn_remaining_ccu = [100.0, 50.0, 25.0]
auto_stop = true
allow_paid_topup = false
allow_cloud_billing = false
allow_free_tier_fallback = false
unknown_rate_requires_approval = true
```

Defaults são decisões de projeto ajustáveis pelo usuário, não tarifas do Google. Reserva deve permanecer mesmo que o saldo nominal seja maior/menor. Alertar antes de atingir limites; bloquear nova tarefa se ela ultrapassar a projeção do saldo disponível. Não utilizar a reserva automaticamente. Após ler o saldo e o histórico, sugerir alterações, mas não ampliar limites unilateralmente.

### 4.2 Fonte de dados e cálculos

- Fonte preferencial: comando `colab usage` (saldo, taxa horária agregada e quantidade de VMs). Descobrir se há formato estruturado na versão instalada; caso contrário parser tolerante a versões, números e saída de erro, coberto por fixtures. Não chamar endpoint interno nem extrair credenciais diretamente. Se falhar, oferecer entrada manual de saldo/taxa com timestamp e modo conservador; bloquear alocação e execução remota automatizada enquanto não houver dados confiáveis, exceto teste inicial explicitamente autorizado e limitado por tempo.
- `colab sessions` confirma VMs ativas; `colab status -s NOME` inspeciona a sessão gerenciada. Taxa de conta não equivale necessariamente à taxa individual. Se houver outras VMs, não atribuir o consumo delas ao Hub; informar taxa agregada e marcar atribuição individual como estimada. Não encerrar VMs alheias automaticamente.
- Estimativa de consumo por intervalo = taxa agregada CCU/h × duração em horas. Integrar amostras em UTC; separar saldo oficial, consumo estimado, diferença observada e créditos/renovações. Nunca tratar aumento de saldo como consumo negativo nem inventar datas de renovação. Registrar mudanças de taxa, amostras ausentes, tarefas, modelo, agente e hardware. Usar limites decimais sem arredondamento prematuro.
- Saldo utilizável = max(0, saldo observado − reserva − margem de encerramento). Tempo estimado disponível = saldo utilizável / taxa agregada quando taxa > 0. Tempo máximo de sessão = mínimo entre lease, limite temporal, orçamento de sessão restante/taxa aplicável, orçamento do ciclo restante/taxa conservadora e tempo disponível. Reservar margem de encerramento configurável (ex.: 2 minutos de taxa agregada, com mínimo definido pelo usuário). Taxa zero ou desconhecida não significa horas infinitas.
- Polling apenas quando necessário; durante sessão ativa, 60 s por padrão, com backoff em 429/5xx; nenhuma sondagem da GPU para manter a sessão artificialmente viva. Leitura de saldo não deve alocar runtime. Após duas falhas consecutivas no monitor, bloquear novas tarefas e tentar parar a sessão do Hub, mostrar erro se não confirmado. Monitorar custo por inicialização/download, inferência, inatividade e encerramento; atribuição por tarefa estimada quando houver concorrência (MVP serial).
- Parada preventiva ao cruzar orçamento, reserva, prazo, timeout de inatividade real ou cancelamento. Bloquear novas requisições, salvar estado, cancelar inferência, parar VM por `colab stop -s NOME`, confirmar em `colab sessions` e atualizar saldo. Parar só o motor não encerra a cobrança. Se a conexão cair, tentar parada com timeout e backoff limitado, sinalizar ESTADO DESCONHECIDO e instruir usuário a encerrar no Colab. Não iniciar outra VM até reconciliar.
- Supervisor separado do agente, lease persistente em disco e processo independente do painel. Recuperação de encerramento após reiniciar PC; não prometer parada se a rede/PC estiver indisponível. Usar limite temporal remoto adicional somente se recurso oficial/documentado e testado; nunca burlar timeout. Botão de emergência e rotina manual disponíveis mesmo sem servidor local.

## 5. Fase C — provisionamento e detecção real

Após testes sem GPU e autorização humana, abrir uma sessão econômica e curta; nome fixo `slt-aihub-<id>`; registrar ownership e lease ANTES da alocação. Não repetir tentativas indefinidamente. Exemplos de CLI verificados na documentação (ajustar à versão local):

```powershell
colab usage
colab sessions
# SOMENTE após aprovação e validação do orçamento:
colab new -s slt-aihub-smoke --gpu T4
colab status -s slt-aihub-smoke
colab ssh -s slt-aihub-smoke -- nvidia-smi
# Alternativa: colab exec -s slt-aihub-smoke -f colab/probe.py
colab stop -s slt-aihub-smoke
colab sessions
colab usage
```

`colab new` consome recursos; `colab ssh` interativo sem sessão pode criar VM: nunca chamar implicitamente. Preferir `colab run --gpu T4 script.py` sem `--keep` para trabalhos únicos, após checar orçamento. Para observar a mesma sessão no navegador, `colab url -s NOME --open`, se disponível. Não criar GPU para testar interface ou parser.

Criar `probe.py` para coletar JSON com nomes/UUIDs sanitizados, memória total e livre por dispositivo em MiB, driver, CUDA compatível com engine, compute capability, RAM total/livre, espaço em disco, arquitetura e versão Python. Usar `nvidia-smi --query-gpu=name,memory.total,memory.free,driver_version --format=csv,noheader,nounits`, `free -h`, `df -h`, `lscpu` ou equivalentes. Detectar GPUs múltiplas sem somar VRAM ingenuamente: verificar suporte real a tensor/layer parallelism, interconexão, memória por GPU, KV cache e overhead. Distinguir GiB, GB, RAM e VRAM. Não prometer 196 GB. Hardware de escolha é o que a conta disponibilizar (T4/L4/G4/A100/H100 etc. conforme versão/entitlement); se a primeira tentativa falhar, mostrar motivo e propor alternativa menor, não escalar silenciosamente.

## 6. Fase D — catálogo e seleção de modelos

Usar modelos de pesos abertos com licença e proveniência verificadas; não confundir pesos abertos com abertura de todos os dados/código de treinamento. Cada entrada deve registrar fonte oficial, tag/revisão/digest, tamanho de download, quantização, contexto máximo anunciado e inicial, estimativa VRAM, tool calling, parser/chat template, licença, compatibilidade de GPU/engine, estado testado e benchmarks. Não usar `:cloud` nem API paga como fallback automático. Verificar tags reais antes de pull. Consultar as model cards atuais e incluir candidatos recentes só depois de validar disponibilidade, licença, tamanho e ferramentas.

| VRAM livre aproximada | Candidatos iniciais | Perfil inicial |
|---|---|---|
| 8–12 GiB | Qwen3.5 9B, Qwen2.5-Coder 7B (fallback, validar ferramentas) | 4–8k contexto; quantização leve; CPU offload explícito se necessário |
| 16 GiB | GPT-OSS 20B (~14 GB de pesos), Qwen3.5 9B | 4–8k, medir folga; preferir menor se offload excessivo |
| 24 GiB | Qwen3.8 27B (~18 GB), Devstral Small 2 24B (~15 GB), GPT-OSS 20B | 8–16k, quantização 4 bits quando disponível |
| 32–48 GiB | Qwen3.8 27B em quantização maior; Qwen4 35B-A3B (~36–37 GB de download, preferir 48+ GiB); Qwen3-Coder 30B | 8–32k após medir |
| 64–80 GiB | Qwen3-Coder-Next 80B (~52 GB), GPT-OSS 120B (~65 GB, preferir 80+ GiB), Qwen4 | 16–32k após medir; testar memória e throughput |
| 96–192+ GiB efetivos | Qwen4 em maior precisão, GPT-OSS 120B, Devstral 2 123B e modelos mais recentes compatíveis | verificar quantização, licença e paralelismo; escolher por benchmark, não tamanho |

Tamanhos de download não são VRAM necessária. Sempre reservar overhead, KV cache, CUDA e margem (iniciar com 15–25% de VRAM livre como heurística, ajustar empiricamente). Não iniciar contexto de 128k/256k/1M só porque está anunciado. Validar geração e ferramentas primeiro, com limites de saída. Evitar carregar dois modelos grandes simultaneamente. Escolher um modelo por sessão e baixar somente após verificar disco/tempo/custo. Incluir comparação de qualidade por CCU, não apenas tokens/s. Se download desperdiçar muito tempo de GPU, considerar cache opcional no armazenamento autorizado, medindo quota e velocidade; não assumir persistência da VM nem copiar todos os pesos para Drive por padrão. Não montar todo Drive sem necessidade/consentimento.

## 7. Fase E — inferência e transporte suportado

1. MVP: Ollama, por simplicidade, versão oficial verificada; configurar bind em `127.0.0.1` remoto e contexto limitado (variáveis conforme versão). Instalar com script/artefato oficial revisado, verificar integridade e não executar comandos de fontes aleatórias. Confirmar `ollama --version`, modelo, `/api/tags`, geração, `/v1/chat/completions` e tool calling. Validar APIs efetivamente usadas pelo agente; Codex pode exigir Responses API e ferramentas com formato específico. Não fingir compatibilidade por mera resposta HTTP 200.
2. Para GPU maior, oferecer vLLM ou llama.cpp após avaliar CUDA, quantização, arquitetura do modelo e suporte real a templates/parsers. Fixar dependências em ambiente isolado. vLLM pode usar GPU memory utilization e limite de contexto; não usar argumentos inválidos para a versão/modelo. Se não houver suporte, manter Ollama ou trocar modelo. Não instalar todos os motores na primeira sessão.
3. Conexão PC→VM: priorizar o CLI/MCP oficial do Colab para execução interativa. Verificar se o SSH oficial e encaminhamento de porta loopback são permitidos pela modalidade e efetivamente suportados no runtime e na versão (a documentação confirma acesso SSH/ProxyCommand, não garante encaminhamento de portas para inferência). Não improvisar com ngrok, Cloudflare Tunnel, proxies remotos ou endpoints públicos. Caso suportado e permitido, configurar transporte autenticado via SSH oficial, portas restritas a localhost e verificação de identidade conforme documentação. Desabilitar encaminhamentos não necessários. Usar nome de sessão existente; algumas formas de `--proxy-mode` podem criar sessão se ausente: impedir criação implícita mediante supervisor e preflight, não usar reconexão automática que aloque VMs.
4. Se port forwarding não for permitido/disponível, implementar modo alternativo interativo: notebook/CLI envia uma tarefa explícita ao runtime com inferência dentro da VM e retorna artefatos, sem servidor exposto. Pode avaliar adaptador local de requisição por execução oficial, somente se autorizado, com serialização segura, sem manter runtime artificialmente ativo, e após teste de latência e protocolo. Se não atender tool calling/streaming, oferecer modo por tarefa ou agente na VM com workspace temporário selecionado (patches/diffs revisados no PC), sem prometer integração transparente. Não enviar repositório completo, segredos ou dados de clientes por padrão. Se nenhuma modalidade se encaixar nas regras, deixar backend remoto direto desabilitado e documentar bloqueio.
5. Gateway local opcional (loopback, token local, sem acesso externo) traduz somente protocolos oficialmente suportados. Validar modelos permitidos, limites de contexto e saída, timeout, concorrência 1, cancelamento, budget guard antes de cada chamada; sem fallback para cloud paga. Erros claros para saldo baixo, sessão encerrada, falha de autenticação, GPU indisponível, contexto excedido e formato incompatível. Nenhum agente deve acessar endpoint remoto diretamente contornando o guard. Não armazenar prompts/código por padrão.

## 8. Fase F — instalar agentes e integrar

Instalar incrementalmente no PC. Manter Codex existente e sua configuração da assinatura intacta. Usar perfis específicos do projeto/launchers e versões compatíveis. Se instalação exigir UAC, usuário autoriza. Não executar comandos de instalação de origem não verificada. Registrar versão, licença, local do binário, comando real de launch e testes. Não mudar default global do usuário.

| Prioridade | Agente | Instalação e integração |
|---|---|---|
| P0 | OpenCode | Release oficial Windows ou pacote oficial; provider OpenAI-compatible/Ollama custom, base URL loopback do Hub, modelo selecionado e contexto real. Agente primário para edição/terminal. |
| P0 | Codex CLI | Verificar versão instalada. Perfil separado para modelo local/remoto via provider suportado; `--oss` e `--local-provider ollama` quando aplicável. Testar Responses API, tool calls e streaming. Se falhar, manter Codex cloud manual e sinalizar perfil local indisponível. Nunca consumir cotas cloud silenciosamente. |
| P1 | Aider | Instalação isolada via método oficial; usar modelo e API compatíveis, integração Git. Validar edição e diff. |
| P1 | Goose | Release oficial Windows ou WSL2 conforme suporte atual. Configurar provider local/compatível, ferramentas mínimas e sandbox. |
| P1 | Cline | Extensão oficial VS Code (se instalado), configuração por perfil/workspace e provider compatível. Confirmar consentimento e configuração GUI manual quando necessário. |
| P2 | OpenHands | Instalação oficial local, WSL2/Docker apenas se necessário e autorizado. Testar em workspace descartável com montagem limitada e sem acesso a socket Docker do host para o agente. |

Opcional: Kilo Code, Mistral Vibe e novos agentes com licença aberta verificável; não aumentar dependências antes de estabilizar os P0. Cline e Kilo podem sobrepor funcionalidades. Verificar versão/licença e suporte Windows de cada projeto. Cada agente deve ter modo restrito por padrão, workspace escolhido pelo usuário, aprovação para comandos destrutivos/fora do workspace, sem execução como administrador, sem acesso a credenciais do Hub. Não habilitar auto-approve irrestrito nem usar `--dangerously-bypass-approvals-and-sandbox`. Usar Git para diff/reversão. Agentes secundários devem trabalhar em fixture de testes antes de acessar Tonal Hub, Converter, SLT Gestão ou Disk Manager. Nunca dar acesso automático a esses repositórios.

## 9. Fase G — CLI e painel em português

Implementar comandos do próprio Hub (nomes são requisitos de design, não comandos já existentes):

```text
aihub doctor                 # dependências e conexão; sem criar VM
aihub usage                  # saldo/taxa/histórico, sem alocação
aihub models list            # catálogo e compatibilidade
aihub agents list            # instalado, versão, testes, perfil
aihub session plan --gpu L4 --model qwen3.8:27b
aihub session start --profile balanced  # preflight + autorização inicial
aihub session status
aihub session stop           # libera VM gerenciada e confirma
aihub launch opencode --workspace <caminho>
aihub report --format json   # relatório sanitizado
aihub dashboard              # painel loopback
```

Painel com saldo oficial e timestamp, taxa CCU/h agregada, consumo estimado da sessão/ciclo, reserva, gráfico diário, tempo restante estimado, sessão ativa e outras VMs (somente leitura), GPU/VRAM/RAM/disco, modelo/quantização/contexto, status do transporte, agente, projeto escolhido e logs sem segredos. Botões: atualizar saldo, simular custo sem alocar, selecionar perfil, iniciar/encerrar sessão, abrir Colab na sessão existente, exportar CSV/JSON, abrir agente e parada de emergência. Mostrar confirmação clara antes de iniciar runtime e efeitos da parada. Modo econômico (modelos menores, contexto curto), equilibrado (modelo de código com melhor sucesso por CCU) e potência (hardware/modelo maior dentro do orçamento explicitamente aprovado). Nunca apresentar uma taxa fixa inventada. Mostrar saldo desatualizado e incerteza como estados diferentes de zero.

Histórico SQLite com migrações: `usage_samples`, `sessions`, `jobs`, `model_trials`, `events`, `budget_cycles`, `agent_versions`. UTC interno, exibição America/Sao_Paulo. CSV/JSON exportáveis para análise pelo Codex, sem prompt/código/token/email; campos mínimos: timestamp, sessão, hardware, modelo, agente, início/fim, tempo ativo/idle/setup, taxa observada, delta saldo, CCUs estimadas, sucesso, latência, tokens quando retornados e razão de parada. Diferenciar métrica estimada, medida, ausente e renovação. Proteger logs com ACL local, política de retenção configurável (90 dias default), rotação e opção de apagar histórico local sem apagar conta/recursos Google.

## 10. Fase H — testes e critérios de aceite

Priorizar testes unitários/offline e mocks de CLI antes de qualquer GPU. Smoke real só com autorização e orçamento. Criar fixture Git descartável com tarefas pequenas em Rust, C#, Python/TypeScript, conforme toolchains instaladas. Tarefas: leitura de arquivo, edição multi-arquivo, chamada de ferramenta válida, execução de testes, correção de falha, revisão de diff e cancelamento. Não instalar SDKs gigantes só para benchmark. Medir taxa de sucesso, ferramentas válidas, tokens/s, tempo até primeiro token, wall time, pico VRAM, offload, setup/download, CCUs estimadas e sucesso por CCU. Comparar modelos nas mesmas tarefas, contexto e condições; não declarar vencedor universal com amostra pequena. Usar modelos de maior porte apenas se melhora justificar custo. Não gastar toda cota em benchmarking.

Testar orçamento com saldo insuficiente, taxa desconhecida/variável, saldo renovado, sessões externas, parser quebrado, 401/403/429, OOM, falha de download, porta em uso, CLI desatualizada, cancelamento, queda de rede, processo morto, reinício, VM órfã, stop repetido e recuperação sem reabrir GPU. Simular relógio monotônico/UTC e falhas de energia por mocks. Testar escape de argumentos/paths Windows, path traversal, CSRF, binding loopback, logs sem segredos, backups de configuração. Não aceitar shell arbitrário via HTTP. Verificar que iniciar agente não consegue criar sessão fora do supervisor.

Critérios mínimos:
- [ ] Inventário e login confirmados, plano/saldo consultados sem alocar GPU.
- [ ] Política de orçamento testada offline, painel mostra fonte e timestamp.
- [ ] Uma sessão autorizada com GPU real detectada e encerramento confirmado.
- [ ] Um modelo adequado retorna geração e tool calls válidas, sem OOM.
- [ ] OpenCode configurado e executa tarefa no workspace de teste (ou limitação documentada); Codex perfil separado testado ou marcado incompatível.
- [ ] Demais agentes instalados/testados individualmente ou marcados bloqueados com motivo; não fingir conclusão.
- [ ] Stop automático demonstrado por simulação e, se autorizado, sessão curta real; VM ausente após stop; saldo atualizado.
- [ ] README contém comandos exatos testados, procedimento de login, limites, recuperação, como mudar modelo, atualizar e desinstalar.
- [ ] Nenhum gasto adicional, nenhum token em Git/log, nenhuma porta pública, nenhum projeto real alterado sem autorização.

## 11. Execução por marcos e entregáveis

Começar por Fases A/B offline, depois C/D/E com uma sessão curta, depois agentes P0, painel e testes. Não deixar GPU ligada enquanto programa painel ou instala agentes no PC. Em cada marco, rodar testes, registrar `docs/STATUS.md`, erros e evidências e preservar estado. Se o Codex atingir limite de uso, a próxima execução deve retomar do último checkpoint; nunca deixar sessão ativa aguardando cota do agente. Encerrar runtime antes de terminar a execução de implementação. Gerar relatório final `reports/implementation-summary.md` com versão do SO, ferramentas instaladas, saldo inicial/final, hardware observado, sessões liberadas, modelos realmente testados, custos estimados, limitações, comandos diários e ações que exigem usuário. Não marcar itens pendentes como completos. Criar `scripts/emergency-stop.ps1` que consulta sessões e encerra somente as do Hub explicitamente selecionadas; incluir instruções do navegador para desconectar e excluir runtime se o CLI falhar. Desinstalação não deve apagar ferramentas globais já existentes, dados do usuário ou revogar credenciais de outras aplicações.

## 12. Fontes primárias a revalidar

- Benefícios AI Pro (200 CCUs): https://support.google.com/googleone/answer/14534406?hl=pt-BR
- FAQ, restrições e recursos: https://research.google.com/colaboratory/faq.html
- CLI oficial: https://github.com/googlecolab/google-colab-cli
- Skill oficial: https://github.com/googlecolab/google-colab-cli/blob/main/skills/colab-operator/SKILL.md
- Consumo: https://github.com/googlecolab/google-colab-cli/blob/main/docs/04_automation_and_utility.md
- SSH: https://github.com/googlecolab/google-colab-cli/blob/main/docs/06_ssh_access.md
- MCP oficial: https://github.com/googlecolab/colab-mcp
- OpenCode: https://opencode.ai/docs/providers/ ; Codex: https://github.com/openai/codex ; integração Ollama/Codex: https://github.com/ollama/ollama/blob/main/docs/integrations/codex.mdx
- Goose: https://github.com/aaif-goose/goose ; Aider: https://aider.chat/ ; Cline: https://github.com/cline/cline ; OpenHands: https://github.com/OpenHands/OpenHands
- Modelos: https://ollama.com/library/gpt-oss ; https://ollama.com/library/devstral-small-2 ; https://ollama.com/library/qwen3.8 ; https://ollama.com/library/qwen4 ; https://ollama.com/library/qwen3-coder-next ; https://ollama.com/library/devstral-2
- Motores: https://docs.ollama.com/ ; https://github.com/ggml-org/llama.cpp ; https://docs.vllm.ai/

## 13. Primeiro comando para o agente implementador

Leia AGENTS.md integralmente. Execute o projeto por marcos, começando com inventário e controle de CCUs sem GPU. Não se limite a explicar: crie o código, instale e configure ferramentas gratuitas conforme permissões, teste e mantenha docs/STATUS.md atualizado. Use OAuth oficial com minha intervenção apenas quando necessário. Confirme plano, saldo e hardware real; não compre créditos. Antes de criar a primeira VM apresente orçamento/tempo e solicite autorização. Teste OpenCode e Codex primeiro, depois demais agentes. Não deixe sessão Colab ativa ao finalizar ou ficar bloqueado. Se uma integração não for permitida ou suportada, use o modo interativo oficial e documente a limitação. Entregue README com comandos reais, painel de CCUs e relatório de verificação.
