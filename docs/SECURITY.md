# Segurança e Privacidade — Smells Like Tech AI Hub

## 1. Isolamento de Rede (Loopback Exclusivo)
- Tanto o **Painel de Controle** (`127.0.0.1:8765`) quanto o **Gateway de Inferência** (`127.0.0.1:11435`) validam `bind_host == "127.0.0.1"` na inicialização e rejeitam qualquer tentativa de bind em `0.0.0.0` ou interfaces externas.
- Na VM remota do Google Colab, o daemon `ollama serve` escuta exclusivamente em `127.0.0.1:11434`.
- **Exceção controlada — ponte do celular (desligada por padrão):** um servidor HTTPS separado do painel pode ser ligado pelo usuário em Vínculos → Celular. Ele escuta só no IP privado da rede local (porta 8766), nunca em 0.0.0.0, e é descrito na seção 7. O painel e o gateway continuam exclusivamente em loopback.
- **Nenhum túnel público** (`ngrok`, `cloudflared`, proxies de terceiros) é utilizado. O transporte usa apenas canais autenticados oficiais do `google-colab-cli` (`colab ssh` com encaminhamento local ou `colab exec`).

## 2. Proteção do Painel Local e do Gateway
- **Anti-DNS Rebinding:** Middleware rejeita requisições cujo cabeçalho `Host` não seja `127.0.0.1` ou `localhost`.
- **Proteção CSRF e Sessão:** Todas as rotas mutáveis (`POST`, `PUT`, `PATCH`, `DELETE`) exigem simultaneamente:
  1. Cookie `aihub_session` (`HttpOnly`, `SameSite=Strict`);
  2. Cabeçalho `X-CSRF-Token` validado em tempo constante (`hmac.compare_digest`);
  3. Validação estrita de `Origin` / `Referer` loopback.
- **Autenticação do Gateway:** Agentes locais precisam apresentar `Authorization: Bearer <gateway_token>` (gerado com 256 bits de entropia em `state/gateway_session.token`).
- **Sem Shell HTTP:** A API HTTP não expõe nenhum endpoint de execução arbitrária de comandos shell.

## 3. Proteção contra Criação Implícita de VMs e Gastos Indevidos
- `allow_paid_topup` e `allow_cloud_billing` são travados em `false` por validador Pydantic.
- Tags `:cloud` e `-cloud` são bloqueadas no catálogo, no supervisor, nos adaptadores de agentes e no gateway.
- Como `colab ssh --proxy-mode -s <nome>` criaria uma VM caso a sessão não existisse, o Hub interpõe o módulo `aihub.backends.ssh_proxy_guard`, que verifica o arquivo `.lease.json` ativo e o `sessions.json` local antes de invocar o `colab.exe`, tornando impossível a alocação acidental por reconexão SSH.
- `colab stop --all` é bloqueado por código para jamais encerrar VMs externas do usuário.

## 4. Isolamento dos Agentes e Sanitização de Dados
- Agentes operam em modo restrito (`approval_policy = "on-request"`, `sandbox_mode = "workspace-write"`, `auto-commits: false`), sem privilégios de Administrador e com bloqueio explícito de flags como `--dangerously-bypass-approvals-and-sandbox`.
- Repositórios reais do usuário (`Tonal Hub`, `Converter`, `ConverterSmellsLikeTech`, `SmellsLikeTechConverter`, `SLT Gestão`, `SLT Disk Manager`, `SLT Disk Manager Repositorio`) são bloqueados por padrão até validação prévia na fixture de testes e autorização explícita (`--allow-protected-workspace`).
- **Privacidade por padrão (`store_prompts = false`):** A auditoria de inferência omite prompts. O histórico de conversas normais do Studio é separado e grava mensagens, propostas e resultados localmente em SQLite.
- **Sanitização e ACL:** `sanitize_text()` mascara tokens Bearer/OAuth, chaves de API, e-mails (`m***@***`) e caminhos de perfil pessoal (`%USERPROFILE%`). Diretórios `state/db`, `state/logs` e `state/ssh` recebem ACL restrita ao usuário Windows atual via `icacls`.

## 5. Conversas privadas

O Studio mantém o histórico privado e as propostas em SQLite na memória do processo. Cada janela usa um identificador aleatório. O descarte é solicitado ao sair da página e a memória é liberada quando o servidor termina. Em caso de falha do navegador com servidor independente, encerre também o servidor. Ao salvar, o Studio copia a conversa para o banco persistente. Ações que gravam arquivos, executam comandos ou clonam repositórios exigem salvar primeiro.

A inferência pode enviar o pedido e trechos do projeto para a máquina selecionada. A contabilidade de sessão continua ativa. Imagens e vídeos gravam só o benchmark local descrito na seção 6. O modo privado não oferece apagamento forense do sistema operacional, do provedor de inferência, de capturas de tela ou da área de transferência.

## 6. Geração de mídia

**Benchmark local.** Cada imagem ou vídeo concluído grava data (só o dia), GPU, RAM, modelo, resolução, duração do vídeo, tempo de geração e, se a pessoa quiser, uma nota de 1 a 10. Nada mais entra: nem pedido, nem conversa, nem o arquivo gerado, nem um identificador da conversa. Conversas privadas geram o mesmo registro, sem indicação de que vieram de uma conversa privada. Os dados ficam no banco local e em `state/logs/benchmark-midia.json`, não são enviados e saem junto com o histórico local quando ele é apagado.

Apenas modelos cadastrados podem ser iniciados. O supervisor envia a descrição e os ajustes numéricos ao processo do Diffusers na VM selecionada. O código é fixo e os dados são serializados. O processo de mídia não recebe a árvore de arquivos do projeto. Não são importados fluxos ou scripts fornecidos pelo usuário. A execução usa o CLI oficial na sessão existente, sem criar um endpoint remoto.

O Colab CLI mantém seu próprio histórico de execução. O Studio isola esse histórico de execução e os arquivos em trânsito em diretórios temporários, removidos ao fim da operação. Uma interrupção abrupta pode deixar temporários no disco ou na VM. O banco de mensagens privadas é volátil. Baixar um PNG ou MP4 explicitamente salva uma cópia fora da conversa. Salvar a conversa torna as mensagens e os resultados persistentes. A exclusão do chat não apaga cópias exportadas.

## 7. Ponte do app Android

- **Superfície mínima:** aplicação FastAPI própria (`aihub.mobile`), que expõe apenas `/m/*`. Desde a 1.5, `/m/pc/*` repassa ao painel, dentro do processo, só as rotas da lista fechada `PANEL_ROUTES`: conversas, projetos já conhecidos, aprovação de propostas, uso da máquina, ajustes, memória e sincronização. Ficam fora leitura e gravação livre de arquivos, chaves e tokens, cadastro 18+, contas Google, pareamento, exportações, instalação e atualização, e o início de sessão sem plano. O token do celular não chega ao painel, e o segredo do painel não sai do PC.
- **Propostas pelo celular:** aprovar uma alteração ou um comando pelo app executa no PC a mesma ação da janela do Studio, com as mesmas validações e após confirmação. Um celular pareado e desbloqueado tem esse poder: revogue o aparelho perdido em Vínculos → Celular.
- **Privados:** o PC identifica o aparelho pelo token e repassa essa identidade por um campo interno que nenhum cliente HTTP define. Conversas privadas do PC e de outro celular respondem 404.
- **Rede:** bind no IP privado detectado; recusa a inicialização se o endereço não for privado. Cada requisição passa por verificação do cliente (privado, loopback ou link-local). Nada é anunciado na rede e não há túnel.
- **TLS:** certificado EC P-256 autoassinado gerado no PC (`state/mobile`, ACL do usuário). O app fixa a impressão digital SHA-256 no pareamento e recusa qualquer outro certificado depois.
- **Pareamento:** código de 10 caracteres (alfabeto Crockford, ~50 bits), uso único, 180 s, bloqueio após 5 tentativas erradas. O app não envia o código: envia `HMAC-SHA256(código, "slt-pair-v1|" + impressão digital vista na mesma conexão TLS)`. Um intermediário com outro certificado produz uma prova diferente e é recusado.
- **Credencial:** token aleatório de 256 bits por aparelho; o PC guarda só o SHA-256 e compara em tempo constante. No celular, o token fica cifrado com AES-GCM por chave não exportável do Android Keystore. Revogação individual no PC; desparear apaga a chave no celular.
- **Gasto:** iniciar sessão exige um plano calculado pelo PC há menos de 5 minutos, de uso único, viável e confirmado pelo usuário no app.
- **App:** WebView com páginas locais, CSP sem `connect-src`, navegação externa bloqueada, sem JavaScript remoto. A rede com o PC passa pela ponte Java, que só aceita caminhos `/m/` e IPv4 privado. A sincronização (seção 9) fala só com `oauth2.googleapis.com`, `openidconnect.googleapis.com` e `www.googleapis.com` por HTTPS, e o Sobre consulta só `https://softwares.smellsliketech.com.br/api/releases/slt-studio-android` (sem seguir redirecionamentos) e abre a página do portal no navegador. `allowBackup=false` e tráfego em texto claro proibido. Única permissão: `INTERNET`.
- **Limites:** quem estiver na mesma rede pode ver que a porta está aberta e tentar códigos durante uma janela de pareamento. Use a ponte em redes confiáveis e desligue quando não precisar.

## 8. Token do Hugging Face

O token de leitura é validado no `whoami-v2` antes de ser salvo, cifrado com DPAPI (escopo do usuário) em `state/hf_token.dpapi` e nunca devolvido ao navegador; a API informa só se existe. A verificação de acesso usa `auth-check` do próprio repositório e devolve apenas o estado. O token vai para a VM somente no pedido de execução de um modelo restrito, vira variável de ambiente do processo de mídia e é removido do objeto da tarefa. `sanitize_text()` mascara `hf_…` em logs. O histórico do Colab CLI desse pedido fica em diretório temporário removido ao fim.

## 9. Contas, chaves e sincronização (1.4)

- **Conta do Colab.** Login pelo `google-colab-cli` oficial (página do Google + código colado). O token fica no Credential Manager do Windows. O e-mail só existe em memória e aparece mascarado; o histórico de uso é separado por um identificador derivado (SHA-256 truncado), sem o e-mail. Sair da conta é recusado enquanto houver máquina ligada.
- **Chaves de API e cadastro local.** Chaves de provedores e o cadastro local (nome e data de nascimento) ficam cifrados com DPAPI em `state/secrets`. A API devolve só se existem e os 4 últimos caracteres da chave. A senha uncensored opcional é guardada como hash scrypt com sal; 5 erros bloqueiam por 5 minutos e a liberação dura 30 minutos.
- **Conta Google do Studio (PC e celular juntos).** O Windows usa [OAuth para computador](https://developers.google.com/identity/protocols/oauth2/native-app), PKCE S256, estado aleatório, retorno em loopback e DPAPI para o token de atualização. Ao sair, o PC tenta revogar o token e remove a cópia local. O Android usa o [AuthorizationClient](https://developers.google.com/identity/authorization/android) do Google Play Services, com identificação pelo pacote e certificado. O acesso fica em memória no processo do app. Sair do app encerra a sessão local. Para revogar a autorização do serviço, use as [conexões da Conta Google](https://myaccount.google.com/connections).
- **Pedidos do celular ao PC.** O PC aceita uma lista fechada de ações (parar ou retomar um trabalho, conectar com plano, cancelar ou desconectar a máquina, criar, renomear, excluir ou mandar mensagem a um chat, trocar modelo e atualizar saldo), com identificador validado e mensagem de até 4.000 caracteres. O PC ignora pedidos repetidos e pedidos de uma execução anterior da sincronização. Trocar para modelo uncensored ou mandar mensagem continua passando pela trava uncensored e pelo filtro de conteúdo do PC. Iniciar uma máquina exige um plano de uso único calculado pelo PC, viável no orçamento e confirmado no app em até 5 minutos. O canal não usa provedor por chave de API para mensagens e não aprova propostas de arquivos ou comandos. Uma mensagem pode acionar o agente no projeto do chat e consumir CCUs de uma sessão já aberta.
- **Limites.** Quem tiver a sua conta Google consegue ver o estado e mandar esses pedidos. O nome do plano do Colab não é exposto pelo CLI oficial. Os agentes pagos usam o login do próprio programa oficial; o Studio não captura nem repassa esse login.

## 10. Atualização pelo Sobre (1.4)

- **Fonte única:** o Studio consulta `https://softwares.smellsliketech.com.br/api/releases/slt-studio-windows`, sem seguir redirecionamentos, com resposta de até 64 KiB.
- **Download aceito:** só `https://github.com/mikerock12/…/releases/download/…`, com nome `SmellsLikeTech-AIHub-Setup-<versão>.exe`, tamanho informado (até 512 MiB) e SHA-256 do portal. O arquivo é conferido ao baixar e de novo antes de instalar; se não conferir, é apagado e nada é instalado.
- **Instalação:** o instalador Inno Setup roda em modo silencioso na mesma pasta, fecha o Studio e o reabre no fim (`/RESTARTAPP=1`). É recusada com máquina do Colab ligada e num checkout do Git.
- **Limite:** o instalador não tem assinatura de código comercial; a confiança vem do portal por HTTPS e do SHA-256.

### Sincronização sem faturamento

O projeto de distribuição deve permanecer no [plano Standard do Workspace](https://developers.google.com/workspace/guides/quota-pricing), sem conta do Cloud Billing, teste promocional ou adesão ao Scaled Tier. Pelas regras atuais, o plano Standard limita o uso sem cobrar excedente. Os [termos de faturamento](https://workspace.google.com/terms/api-billing/) admitem mudanças. Revise os avisos do Google antes de continuar o uso se as condições mudarem. Os três escopos do app não dão acesso às configurações de faturamento. O Studio não verifica alterações administrativas no console nem solicita aumentos de cota.

- O PC começa com a sincronização desligada. Ao ativá-la, o PC e o Android usam apenas a pasta oculta do aplicativo (`drive.appdata`). Os outros escopos são `openid` e `userinfo.email`. Os dados sincronizados incluem estado, saldo, GPU, modelos, identificadores de conversas, progresso de trabalhos e até 50 comandos, inclusive o texto enviado pelo celular. A opção **Mostrar os chats no celular fora de casa** começa desligada. Ligada, envia títulos e textos de até 12 chats salvos recentes, com 12 mensagens de até 3.000 caracteres cada. Conversas privadas, arquivos, propostas, imagens e vídeos não são enviados. Desligar a opção esvazia o arquivo no próximo ciclo da sincronização. Evite inserir segredos nas mensagens.
- O app interrompe as consultas ao Drive diante de HTTP 401, 402, 403 ou 429. Confira a conta e as [cotas](https://developers.google.com/workspace/drive/api/guides/quotas). No PC, desligue e ligue a sincronização. No Android, saia e entre de novo. Se a cota acabar, aguarde a renovação. O app não migra para um serviço pago.
- Sair não apaga os documentos ocultos já enviados. A pessoa pode excluir os dados ocultos pelo gerenciamento de aplicativos do Drive. O histórico do chat no PC é separado. Os dados não são destinados ao treinamento de modelos.
- A integração de sincronização lê e grava arquivos definidos pelo app por temporizador e por ações da pessoa. Nenhuma ferramenta do modelo recebe o acesso OAuth do Drive. O [adendo de ferramentas de IA](https://workspace.google.com/terms/ai-tools/) estabelece requisitos específicos para acessos controlados por agentes, inclusive o uso de Google MCP. Não disponibilize a API REST do Drive como ferramenta do agente. Confira o enquadramento do fluxo completo antes da distribuição externa, inclusive o tratamento dos comandos e a remoção de dados após desconexão.
