# SLT Studio

Central local de agentes de desenvolvimento no Windows (**checkout em `D:\SLT-Studio`**) com inferência de modelos de pesos abertos em GPUs temporárias do **Google Colab**, supervisão estrita de orçamento de **Compute Units (CCUs)**, gateway loopback autenticado e auditoria SQLite sanitizada.

---

## 1. Diretriz de Armazenamento (`D:\SLT-Studio`)

Todos os ambientes virtuais Python (`.venv`), binários de ferramentas (`tools/`), agentes instalados localmente, caches (`cache/uv`, `cache/pip`, `cache/npm`, `cache/huggingface`), modelos locais opcionais (`models/ollama`), banco SQLite, leases, chaves SSH e temporários (`state/`) residem no disco **`D:`**.

Exceções mínimas documentadas no disco `C:`:
- Refresh token OAuth2 do `google-colab-cli` armazenado de forma segura no **Windows Credential Manager** nativo do SO (`keyring`), sem arquivo de senha/token em texto claro.
- O CLI iniciado diretamente fora do Studio pode manter metadados de usuário em C:. O Studio isola os arquivos de controle do CLI em state/colab. O registro de sessões usa `--config D:\SLT-Studio\state\colab\sessions.json`.
- Ferramentas globais já existentes no PC (`Python`, `Git`, `OpenSSH`, `Node.js`, `VS Code`, `Codex CLI`) são reutilizadas sem movimentação para não afetar outros projetos.

---

## 2. SLT Studio 1.5 para Windows x64

### Instalação por usuário

Se você já usa a versão 1.3 ou se a instalação da 1.4.0 parou ao configurar as dependências, feche o Studio e instale a 1.6.5 na mesma pasta. O aplicativo reconhece os caminhos padrão antigos e preserva o arquivo de configuração e o banco de conversas.

Abra **SmellsLikeTech-AIHub-Setup-1.6.5.exe** em Windows com WebView2 e acesso à internet. O instalador Inno Setup traz o ícone, o Studio, o uv e Python 3.12.16 com SHA-256 verificado. Baixa as dependências de uv.lock e o Colab CLI 0.8.1. O destino padrão é D:\SmellsLikeTech-AIHub-Studio quando o disco D: existe; sem ele, a pasta de programas do usuário. Escolha uma pasta dedicada fora do checkout. Agentes externos continuam opcionais. O instalador não solicita elevação, login ou GPU. Use o atalho do menu Iniciar ou da área de trabalho.

Cada instalação usa sua própria pasta state e configurações. Para manter seu histórico existente, use o atalho SmellsLikeTech-AIHub.lnk no checkout. Feche uma instalação antes de abrir outra, pois ambas usam as mesmas portas locais. O executável gráfico padrão é .venv\Scripts\SmellsLikeTech-AIHub.exe. O ícone aparece nos atalhos e na janela nativa. No Explorer o binário interno pode mostrar o ícone genérico do Python. Os arquivos não têm assinatura comercial.

Para atualizar, execute o instalador na pasta da instalação anterior com a janela fechada. Para remover, encerre as sessões e use Aplicativos instalados no Windows. O desinstalador preserva os dados e os ambientes criados depois da instalação. Revise a pasta antes de remover sobras. Em falha de download, restabeleça a conexão e rode scripts\setup-runtime.ps1 na pasta instalada. No checkout use bootstrap.ps1, não o script do instalador.

### Novidades da 1.5

- **Andamento real.** O chat mostra a etapa em execução no Colab, a duração de cada etapa, o uso de GPU, VRAM e RAM e há quanto tempo a máquina respondeu. A porcentagem aparece quando existe uma medida: bytes carregados ou passos concluídos. Nas outras etapas a barra fica em movimento, sem número.
- **Tempo estimado.** Vem do ritmo dos passos em execução e das gerações anteriores do mesmo modelo na mesma GPU. A tela diz se a previsão cobre o pedido inteiro ou só a etapa. Sem base para calcular, aparece “Sem previsão ainda”. Depois de 20 s sem sinal da máquina, um aviso informa há quanto tempo ela não responde.
- **O que cada modelo lê.** A lista de modelos traz 👁 para imagens e 📄 para documentos de texto, com detalhes ao passar o mouse. **Anexar** fica sempre visível e aparece em cinza quando o modelo lê só a descrição.
- **Imagens no chat.** Qwen3.5 9B, Qwen3.8 27B, Qwen4 e Devstral Small 2 aceitam uma imagem PNG, JPEG ou WebP por pedido. Nenhum modelo do catálogo lê vídeos, e o Studio não extrai texto de PDF ou Word.
- **Celular como espelho do PC.** O app acompanha os trabalhos com os mesmos dados, anexa arquivos, cria, renomeia e exclui chats, escolhe o projeto, aprova propostas, troca GPU e modelo e muda os ajustes. Ajustes por modelo agora ficam no PC e valem nos dois.

### Novidades da 1.4 (pronto para ser código aberto)

- **Entrar no Colab por botão.** A barra superior tem **Entrar no Colab**. O Studio abre a página oficial do Google, você cola o código e o app mostra a conta (e-mail mascarado), o saldo de CCUs, a taxa por hora e um gráfico de uso das últimas 48 horas. Nada da conta fica no código nem em arquivos do projeto: o token fica no Credential Manager do Windows, como já fazia o `google-colab-cli`. O CLI oficial não informa o nome do plano, então o app mostra só o que o Google devolve. Sem conta conectada o Studio não liga máquina; o padrão é sempre Colab com CCUs.
- **Onde rodar.** O botão **Onde rodar** escolhe entre Colab (padrão), o próprio PC (com aviso se a placa não comportar o modelo), uma máquina sua por SSH (por exemplo uma VPS cobrada por hora, com túnel só para 127.0.0.1) ou um provedor por chave de API: OpenAI, Anthropic, Gemini, xAI, Moonshot (Kimi), DeepSeek, MiniMax e OpenRouter. As chaves ficam cifradas com DPAPI e nunca voltam para a tela.
- **Mais modelos.** DeepSeek R1 (8B a 70B) e DeepSeek Coder V2 no Colab; MiniMax pela API. Modelos **uncensored** (Dolphin 3, Dolphin Mistral, Dolphin Mixtral e Juggernaut XL v9, sem os filtros do fabricante) ficam ocultos até a pessoa preencher o **cadastro local** (nome e data de nascimento, salvos só neste PC) com 18 anos ou mais e ligar a opção nos Ajustes. Uma senha opcional pede confirmação ao escolher esses modelos. Pedidos envolvendo menores são recusados nos modelos uncensored, e pedidos sexuais envolvendo menores são recusados em qualquer modelo. Modelos uncensored não aceitam imagem de referência.
- **Agentes pagos com o seu login.** Claude Code, Codex, Gemini CLI, Kimi, Grok e Antigravity abrem pelo próprio programa oficial, com o login que você fez nele. O Studio não guarda nem repassa esse login; onde o fornecedor não permite login por terceiros, use a chave de API em **Onde rodar**.
- **Memória entre projetos (ai-memory, de Fábio Akita).** Em **Vínculos**, o cartão **Memória** instala a versão oficial do GitHub (com SHA-256 conferido), roda a configuração e faz os agentes abrirem por `ai-memory run`. O agente do Studio ganha a ferramenta `search_project_memory`. No Windows o ai-memory ainda é experimental.
- **PC e celular juntos.** Em **Vínculos → PC e celular juntos**, entre pelo navegador do Windows e marque **Sincronizar**. No Android, abra a aba **PC** e autorize a mesma conta pelo Google Play Services. PC e celular gravam o próprio estado numa pasta oculta do app no Google Drive dessa conta (escopo `drive.appdata`, que não vê seus arquivos) a cada 20 s. Cada lado mostra se o outro está ligado e o celular vê os trabalhos do PC e pode parar, mandar mensagem, criar, renomear ou excluir chats, trocar o modelo, simular e confirmar uma GPU, atualizar o saldo ou desconectar a máquina. Para ler títulos e mensagens fora de casa, ligue **Mostrar os chats no celular fora de casa**; a opção começa desligada e apaga o que foi enviado ao ser desligada. Imagens e vídeos ficam no PC. Funciona fora de casa, sem abrir portas.
- **Celular sem o PC.** O app tem **Usar no Colab sem o PC**, que abre `colab/mobile.ipynb` no navegador, logado na sua conta, com o mesmo filtro de conteúdo. As regras do Colab não permitem que outro app crie máquinas na sua conta nem que se use túnel ou proxy, então esse é o caminho permitido.
- **Pastas.** Projetos e Google Drive passam a ser configuráveis em `[storage]` (`projects_dir`, `google_drive_dir`). Sem configuração, o Studio usa `~/Projetos`. O instalador usa D: se existir, senão a pasta do usuário.

- **Sobre e atualização.** O botão **Sobre** mostra a versão e busca atualização no portal de apps (softwares.smellsliketech.com.br). No Windows instalado, o Studio baixa, confere o SHA-256, instala e reabre sozinho. No celular, **Ajustes → Sobre** abre a página do portal para baixar o APK novo.
- **Gerações que não se perdem.** Imagem e vídeo mostram a etapa e a porcentagem por passo. Quando falta memória de vídeo, o Studio tenta de novo sozinho com economia de memória e, se ainda faltar, com menos quadros ou resolução menor, e avisa no chat o que mudou. Se os pesos não cabem na RAM da máquina, ele avisa antes de carregar, em vez de o processo cair no meio. Falhas passageiras têm uma nova tentativa automática.

#### Retomar um pedido

Em **Chats → Trabalhos**, acompanhe a etapa, a porcentagem e a tentativa atual. Se o Studio fechar ou a sessão cair, reabra o programa, reconecte o mesmo motor e modelo e escolha **Continuar de onde parou**. O Studio não inicia uma GPU sozinho. O botão **Continuar** na aba **PC** do Android usa a sessão já aberta no computador.

Nas conversas salvas, o banco local mantém o pedido, a imagem de referência e os parâmetros até a conclusão ou exclusão da conversa. O Studio repete a geração de mídia com a semente salva. O resultado pode variar conforme o hardware. Para texto e código, o Studio envia o trecho recuperado como contexto. A barra representa as etapas disponíveis para o agente. O texto parcial depende da transmissão progressiva pelo motor. Chats privados ficam em memória e não podem ser recuperados depois de fechar o Studio.

**Escolhas prontas.** Nos chats de imagem e vídeo, no PC e no celular, os botões acima do campo de texto abrem listas de duração, formato, qualidade, resolução, taxa de quadros e passos. Cada modelo mostra só o que aceita. "Voltar ao padrão" desfaz as mudanças, e o ajuste fino continua em **Ajustes**.

**GPU sem vaga.** Se o Colab estiver sem vaga, o Studio tenta de novo por até 30 minutos, sem gastar CCUs. Ao conectar, você pode escolher não esperar ou esperar até 4 horas, e cancelar quando quiser. O Colab também pode recusar a GPU enquanto outra máquina estiver ligada na mesma conta. Nesse caso o Studio avisa e continua tentando.

**Duração do vídeo.** Nos chats de vídeo, no PC e no celular, escolha a duração acima do campo de texto. Cada modelo mostra só o que consegue gerar: por exemplo, até 5 segundos no Wan 2.2, até 20 segundos com som no LTX-2.3 e até 30 segundos no LTX 13B. O Studio estima o tempo de geração a partir dos testes na GPU ligada. Acima de 10 segundos, o LTX 13B gera trechos emendados: cada trecho continua os últimos quadros do anterior, por isso funciona bem com cenários e silhuetas, mas o rosto do personagem pode mudar de um trecho para outro e a imagem perde qualidade perto dos 30 segundos. A escolha fica salva por modelo e vale nos dois aparelhos.

**Vídeo com som.** O LTX-2.3 gera imagem e som juntos: ambiente, efeitos e fala, inclusive em português. Descreva o som no pedido e ponha a fala entre aspas. Os outros modelos de vídeo do catálogo saem sem som. O volume varia entre as gerações; confira o áudio antes de usar. O leitor de texto dele é um Gemma 3 e segue também a licença Gemma.

**Nota de cada resultado.** Depois de cada imagem ou vídeo, o Studio mostra quanto tempo levou e pergunta, de 1 a 10, quanto o resultado seguiu o pedido. Responder é opcional e a nota pode ser mudada. As médias deste PC aparecem nas informações do modelo, separadas por GPU, resolução e duração. O registro fica em `state/logs/benchmark-midia.json` e não contém pedido, conversa nem arquivo gerado. Isso vale também para as conversas privadas: o registro não diz de qual conversa veio.

#### Login Google do Studio (para quem compila)

Use dois clientes OAuth no mesmo projeto Google Cloud com a Google Drive API, no plano **Standard**, sem vincular faturamento. Cadastre apenas `openid`, `https://www.googleapis.com/auth/userinfo.email` e `https://www.googleapis.com/auth/drive.appdata`. O recurso é opcional. O instalador não inclui o JSON do desenvolvedor. Para sincronizar uma compilação própria com o PC, use um cliente Android do mesmo projeto do cliente de computador e registre a assinatura dessa compilação. Consulte as [regras de uso e privacidade](docs/SECURITY.md#sincronização-sem-faturamento).

- **Windows** — Crie um cliente de computador e salve o JSON em `config/google_oauth.json` na instalação. O Git ignora esse arquivo. O navegador padrão recebe o pedido de autorização com PKCE. O retorno é local e expira após cinco minutos.
- **Android** — Registre o pacote `br.com.smellsliketech.aihub` e o SHA-1 do certificado de distribuição. Compile com `-AndroidOAuth` após o registro. O APK não recebe o JSON do Windows. Ao encerrar o processo ou expirar o acesso, entre novamente.

O Studio não muda o plano da API. Se o Drive recusar o acesso ou a cota, confira o aviso antes de reativar. O uso de CCUs do Colab e os preços de provedores escolhidos à parte são independentes do Drive.

### Conversas e projetos

- Em **Chats** escolha **Novo chat** e selecione uma pasta ou filtre os repositórios do GitHub CLI. A clonagem exige confirmação e usa a pasta configurada para projetos. Uma pasta homônima só é reutilizada automaticamente se a origem corresponder.
- Use **•••** para renomear, trocar o projeto, criar um subchat, salvar uma conversa privada ou excluir uma conversa. Resolva propostas pendentes antes de trocar de pasta. A troca mantém as mensagens. Prefira uma conversa nova para dados de outro cliente.
- Subchats recebem uma cópia das mensagens disponíveis naquele instante. Aprovações, comandos pendentes e alterações posteriores não são compartilhados. Excluir o original preserva a cópia. O modelo recebe o histórico recente conforme o limite de contexto.
- Cada chat tem progresso, rascunho de mensagem em memória e cancelamento próprios. É possível trabalhar em vários projetos, com uma inferência por vez na mesma sessão. Parar aguarda a etapa em execução. Salve alterações manuais no editor antes de trocar de projeto.
- **Novo chat privado** mantém as mensagens e propostas em memória por janela, inclusive nos subchats privados. Fechar ou recarregar descarta o histórico temporário. Para torná-lo permanente, use **Salvar chat**, escreva /salvar ou envie “salve esta conversa”. Faça isso antes de aplicar propostas, executar comandos, salvar arquivos ou clonar. O modo privado não desfaz ações externas nem impede que a máquina de inferência receba a solicitação. A contabilidade agregada da sessão é mantida. Não há garantia de apagamento forense do SO ou de terceiros.

### Modelos e ajustes

A barra superior mostra o saldo mais recente e sua origem. Passe o mouse sobre o valor para ver a hora, ou atualize a leitura. Saldo antigo e taxa desconhecida têm avisos próprios. A janela lembra posição, tamanho restaurado e maximização em state\window.json. Clique duas vezes na área livre da barra para maximizar ou restaurar.

A lista **Modelo** na barra superior reúne Código e chat, Imagem e Vídeo. Os modelos ficam visíveis, inclusive os que exigem mais VRAM; os uncensored só aparecem depois do cadastro local. O aviso de memória é uma estimativa por GPU.

1. Selecione um modelo. A interface adapta o campo de mensagem e o botão de envio.
2. Use **Conectar e baixar** e confira a máquina, o orçamento e a confirmação de uso de CCUs. Se já houver uma sessão, use **Baixar e ativar**. O download e a geração usam a GPU temporária, inclusive durante a preparação.
3. Escreva sua mensagem e pressione Enter. Para mídia, descreva a cena. A imagem PNG ou o vídeo MP4 aparece no chat com um botão para salvar. A geração recebe a descrição atual e, nos modelos com o ícone 👁, uma imagem opcional. As conversas de código continuam usando o Ollama.
4. **Ajustes** é opcional. Altere os parâmetros por modelo ou restaure os padrões. Para vídeo, prefira dimensões e quantidades de quadros dos padrões. Encerre a sessão ao terminar.

O Studio configura o Diffusers na VM Colab, usa versões fixadas dos pesos e executa uma tarefa por vez. Não requer instalação manual de ComfyUI ou importação de fluxos. Pesos em cache na VM são reutilizados enquanto ela existir. Todos os perfis de mídia aceitam texto. Os que têm o ícone 👁 aceitam também uma imagem. O limite por resultado é 48 MiB. O botão de parar encerra a geração na VM em até um minuto.

**A geração vai até o fim.** O Studio não interrompe uma imagem ou um vídeo por prazo da sessão, teto de CCUs ou reserva. Assim que houver tempo estimado, o andamento mostra também o gasto aproximado em CCUs, e parar é decisão sua. Se a conexão cair, a geração continua na VM e o Studio volta a acompanhá-la. Os limites da sessão voltam a valer quando a geração termina. O Studio precisa ficar aberto. Se o saldo acabar ou o Colab desligar a máquina, a geração se perde.

 Encerrar a VM interrompe o consumo após a liberação confirmada.

A disponibilidade depende de GPU, RAM, disco, tempo e licença. O FLUX.1 Dev exige acesso no Hugging Face (veja **Modelos com acesso restrito**). Para começar, use o FLUX.2 Klein em imagem e o LTX 13B em vídeo. Não há garantia de que modelos grandes caibam em qualquer L4. O arquivo config/media.json identifica o repositório de execução quando diferente da fonte original, a revisão, a licença e os padrões.

### Z-Image Turbo no Colab

Selecione **Z-Image Turbo** e confira o orçamento antes de conectar. O Studio prepara um ambiente separado com o instalador de pacotes do runtime, preserva o PyTorch CUDA da máquina e verifica o espaço antes de baixar os pesos. Reserve cerca de 33 GB para o download, além da margem de instalação. A geração usa nove passos por padrão. O Studio processa o texto, carrega os pesos do transformer por tensor e libera a memória da GPU antes de decodificar o PNG. Cada pedido recarrega componentes do cache local da VM.

- Para transformar uma imagem, clique em **Anexar**, cole no campo de texto ou escolha **Usar como referência** em um PNG do chat. Descreva a mudança e clique em **Gerar imagem**. Use uma imagem por vez em PNG, JPEG ou WebP de até 16 MiB. A prévia permite remover ou substituir o arquivo antes de enviar.
- Escolha um dos dois modos em **Uso da referência**. **Preservar a pessoa** mantém o sujeito e a composição e muda o que você descrever, como cenário ou roupa. **Nova composição** usa a pessoa ou a imagem como base para uma cena nova, no mesmo cenário ou em outro. O enquadramento é recortado ao centro conforme a proporção de saída. Não há garantia de preservar detalhes ou identidade.
- O Studio redimensiona a referência para até 1536 pixels no lado maior e envia ao Colab uma cópia JPEG sem metadados. O histórico local guarda o resultado, a descrição e os ajustes. Para repetir o pedido com o original, anexe-o novamente. No chat de código, **Anexar** inclui o texto de um arquivo de até 32 KiB na mensagem. Evite enviar arquivos com segredos.
- Uma falha de geração aparece na conversa com **Recuperar descrição**. Para um arquivo já recebido, **Carregar novamente** repete apenas a leitura local.

- **HTTP 503 na alocação** indica que o Colab recusou a máquina naquela tentativa. Tente mais tarde ou confira o custo da alternativa sugerida. A troca preserva o modelo de imagem.
- **Kernel sem resposta** indica que o Colab alocou a GPU, mas ainda não confirmou o hardware. O Studio repete a consulta uma vez na mesma sessão e tenta liberar a VM se a inspeção continuar falhando.
- **venv** identifica a criação do ambiente. **pip** identifica a instalação de pacotes. Uma falha nessa fase pode ocorrer antes de qualquer download do modelo.
- **Memória insuficiente** pode envolver RAM ou VRAM. Reduza as dimensões em Ajustes ou escolha uma máquina compatível. A VM precisa de disco para os pesos independentemente da resolução.
- **Estado desconhecido** exige conferir as sessões no Colab e encerrar a VM do Studio se ainda estiver ativa. Verifique o saldo antes de tentar de novo.

### Referência em outros modelos

Aceitam referência: Z-Image Turbo, FLUX.2 Klein, Qwen-Image 2.1 e 2.1 Turbo, FLUX.1 Dev, FLUX.1 Schnell, SDXL Base 1.0 e Qwen-Image para imagem; Wan 2.2 TI2V 5B, LTX-2.3, LTX 13B e LTX-Video para vídeo. Nos modelos de vídeo a foto vira o primeiro quadro. Os demais são apenas texto e não mostram o botão. Os modos usam o pipeline img2img ou de edição de cada modelo. Onde não existe controle de força, o modo muda só a instrução enviada ao modelo. LTX-2.3, LTX 13B e Qwen-Image 2.1 Turbo foram testados com referência e pesos reais na L4. Nos demais, a compatibilidade foi conferida contra as assinaturas do Diffusers 0.43 e com Colab simulado, sem GPU.

### Modelos com acesso restrito (Hugging Face)

Ao selecionar um modelo marcado com **Acesso HF**, o painel mostra o estado do acesso antes de qualquer alocação.

1. **Aceitar licença** abre a página oficial do modelo. Entre com a sua conta e aceite os termos lá.
2. **Criar token de leitura** abre a página de tokens. Crie um token do tipo *Read*, cole no campo e clique em **Salvar**.
3. **Verificar acesso** consulta o Hugging Face pelo PC. Estados possíveis: Aprovado, Sem login, Token recusado, Licença pendente, Sem permissão e Sem conexão.

O token fica cifrado com DPAPI para o seu usuário do Windows em state\hf_token.dpapi e nunca volta ao navegador. Ele segue para a VM dentro do pedido de execução, só quando o modelo ativo é restrito, e lá vira variável de ambiente do processo que baixa e gera. O texto é mascarado nos logs do Studio. Conectar ou trocar para um modelo restrito sem acesso aprovado é recusado antes de alocar GPU ou baixar pesos. **Remover token** apaga a cópia local; revogue-o também no site se não for mais usar.

### Progresso do download

Durante a preparação, o cartão de conexão mostra quanto já foi transferido e o total em GB, a porcentagem, a velocidade em MB/s e o tempo estimado restante. Os números vêm da VM a cada 2 segundos: bytes gravados no cache do modelo, média móvel de 20 s para a velocidade e restante ÷ velocidade para o tempo. O total considera só os arquivos que faltam. Sem velocidade medida, aparece “Sem previsão nesta etapa”. O app Android mostra os mesmos dados.

### Pesos e máquinas temporárias

O [Colab encerra VMs temporárias](https://research.google.com/colaboratory/faq.html). Use **Desconectar** para liberar a máquina e confira o saldo e a lista de sessões. Manter uma GPU alocada pode consumir CCUs.

Os pesos são baixados do Hugging Face a cada máquina nova. O cache de pesos no Google Drive, presente até a versão 1.5.1, foi removido: numa L4, em 22/12/2026, o Hugging Face entregou de 362 a 381 MB/s e a primeira leitura do Drive ficou entre 67 e 98 MB/s, sem contar a autorização. A pasta **Meu Drive / SmellsLikeTech-AIHub-Modelos**, criada por versões anteriores, não é mais usada e pode ser excluída.

### App Android (SLT Studio)

O APK espelha o Studio do PC pela rede Wi-Fi local. Ele mostra saldo e taxa, conecta GPUs e troca modelos com o mesmo plano e confirmação do PC, acompanha cada etapa dos trabalhos, conversa com os modelos de código, gera imagens e vídeos com referência e salva o resultado na galeria. Ficam só no PC: senhas, tokens e chaves, cadastro 18+, contas Google, edição livre de arquivos, pareamento e atualização do Studio. Use as duas pontas na versão 1.6.5. Mínimo Android 10; testado no emulador Android 16 com a tela do POCO X7 Pro (1220 × 2712, 446 dpi).

1. No PC, abra **Vínculos → Celular** e clique em **Ligar ponte**. Se o Windows perguntar, permita apenas em **redes privadas**.
2. Clique em **Parear celular**. O PC mostra o endereço, um código de 10 caracteres válido por 3 minutos e o início da impressão digital do certificado.
3. Instale dist\SLT-Studio-1.6.5.apk no celular (permita a instalação de fontes desconhecidas para o app usado para abrir o arquivo). Abra **SLT Studio**, digite endereço, porta e código e toque em **Parear**.

**Chats.** A aba **Chats** mostra os mesmos chats do Studio do PC, do mais recente para o mais antigo, e se atualiza sozinha a cada 3 s. Um chat criado ou continuado no celular aparece no PC em até 5 s, e o que o PC gera aparece no celular. **＋ Novo** abre um chat comum. **🔒 Privado** abre um chat que fica só na memória do PC, ligado a este aparelho: não aparece no Studio do PC nem em outro celular e é descartado ao fechar o app, ao tocar em **Descartar**, ao desparear, ao desligar a ponte ou ao fechar o Studio. **Salvar** transforma o privado em chat comum, que passa a sincronizar. O botão **⋯** renomeia, troca o projeto, cria um subchat ou exclui o chat, com efeito também no PC. O chat privado exige o Studio do PC 1.3.1 ou mais novo; com um PC mais antigo o app avisa e não cria o chat.

A ponte é um servidor separado do painel. Ela escuta só no IP privado do PC, por HTTPS com certificado próprio, aceita apenas clientes de redes privadas e expõe somente as rotas /m/ do celular, com uma lista fechada das funções do painel. O código vale uma vez; o app prova que o conhece com HMAC sobre a impressão digital do certificado recebido, o que impede outro computador no meio de se passar pelo PC. Depois disso o app fixa o certificado e guarda um token próprio cifrado no Android Keystore. O painel do PC continua só em 127.0.0.1. Para desconectar um aparelho use **Revogar** no PC ou **Desparear** no app. **Desligar ponte** fecha a porta. Se o IP do PC mudar, informe o novo em **Ajustes** no app; o certificado continua o mesmo.

Para gerar o APK, use PowerShell 7, JDK 17, Gradle 8.14.3 e Android SDK com build-tools 35.0.0 e plataforma 35. O parâmetro opcional `-Gradle` indica o caminho do gradle.bat.

~~~powershell
.\scripts\build-apk.ps1
~~~

A chave de assinatura é criada na primeira execução em state\android, com senha cifrada por DPAPI. Guarde uma cópia dessa pasta: sem ela, atualizações exigem desinstalar o app antes.

### Build e verificação

No PowerShell 7 na raiz do checkout, com Git, Node, uv local e Inno Setup 6 disponíveis,

~~~powershell
.\scripts\ci.ps1 -Uv "$PWD\tools\bin\uv.exe"
.\scripts\build-installer.ps1
.\start-hub.ps1 -Desktop
~~~

O instalador sai em dist. A CI executa testes offline com Colab simulado. Se outro programa ocupar a porta 8765 do painel, o Studio percebe que a resposta não é dele e sobe o painel na próxima porta livre (até 8785), registrando o aviso no histórico. Atualizar dependências exige internet.

## 3. Instalação e Bootstrap

No PowerShell 7 (`pwsh`):

```powershell
cd D:\SLT-Studio
pwsh -ExecutionPolicy Bypass -File .\bootstrap.ps1
pwsh -ExecutionPolicy Bypass -File .\scripts\install-agents.ps1 -IncludeP1
```

Diagnóstico completo sem alocar GPU:

```powershell
.\.venv\Scripts\aihub.exe doctor
```

---

## 3. Procedimento de Login OAuth2 no Google Colab (Sem Alocar GPU)

O login utiliza exclusivamente o fluxo oficial OAuth2 do `google-colab-cli` com o seu navegador Google Chrome já autenticado na conta **Google AI Pro**:

```powershell
pwsh -ExecutionPolicy Bypass -File .\scripts\verify-colab.ps1 -OpenBrowser -InteractiveLogin
```

1. Confirme no navegador (`https://one.google.com/` e `https://colab.research.google.com/`) que a conta ativa é a sua conta **Google AI Pro**.
2. Abra a URL OAuth impressa pelo `colab usage` no terminal, aprove o consentimento oficial do Google e cole o código de autorização no terminal.
3. Consulte seu saldo e sessões ativas (operação somente leitura, custo zero):
   ```powershell
   .\.venv\Scripts\aihub.exe usage
   .\.venv\Scripts\aihub.exe session status
   ```

> **Nota:** Nunca execute `colab auth` para login do CLI — `colab auth` serve apenas para injetar credenciais GCP dentro de uma VM já aberta.

---

## 4. Comandos Diários da CLI (`aihub`)

```powershell
# 1. Diagnóstico do host, portas e armazenamento em D: (sem criar VM)
.\.venv\Scripts\aihub.exe doctor

# 2. Consultar saldo oficial, taxa CCU/h, reserva protegida e histórico
.\.venv\Scripts\aihub.exe usage

# 3. Listar catálogo de modelos verificados (filtrando por VRAM livre opcional)
.\.venv\Scripts\aihub.exe models list
.\.venv\Scripts\aihub.exe models list --vram-gib 15

# 4. Listar agentes instalados, versões e perfis isolados em D:
.\.venv\Scripts\aihub.exe agents list

# 5. Simular custo e viabilidade de sessão SEM alocar GPU
.\.venv\Scripts\aihub.exe session plan --profile economico --gpu T4 --model qwen3.5:9b --minutes 30 --smoke
.\.venv\Scripts\aihub.exe session plan --gpu L4 --model qwen3.8:27b

# 6. Iniciar sessão supervisionada (exibe preflight de saldo e pede confirmação humana)
.\.venv\Scripts\aihub.exe session start --profile balanced

# 7. Inspecionar sessão ativa e reconciliar eventuais órfãs
.\.venv\Scripts\aihub.exe session status --reconcile

# 8. Iniciar agente no workspace desejado via gateway loopback (127.0.0.1:11435)
.\.venv\Scripts\aihub.exe launch opencode --workspace D:\SLT-Studio\tests\fixtures\sample_workspace
.\.venv\Scripts\aihub.exe launch codex --workspace D:\SLT-Studio\tests\fixtures\sample_workspace

# 9. Encerrar sessão e confirmar liberação da VM em `colab sessions`
.\.venv\Scripts\aihub.exe session stop

# 10. Exportar relatório de auditoria sanitizado (JSON ou CSV)
.\.venv\Scripts\aihub.exe report --format json --output .\reports\audit.json
.\.venv\Scripts\aihub.exe report --format csv --output .\reports\audit.csv

# 11. Abrir Painel Web em Português (http://127.0.0.1:8765) + Gateway (http://127.0.0.1:11435)
pwsh -ExecutionPolicy Bypass -File .\start-hub.ps1
```

---

## 5. Como Trocar Modelo, Ajustar Limites, Atualizar e Recuperar

- **Trocar modelo ou perfil:** Edite `config\settings.toml` (seções `[profiles.*]`) ou passe `--gpu <GPU> --model <TAG>` em `aihub session plan` / `aihub session start`. Tags `:cloud` são proibidas.
- **Ajustar orçamento e reserva:** Edite `config\budget.toml`. A reserva padrão (`reserve_ccu = 20.0`) impede novas sessões e novos pedidos. Uma imagem ou um vídeo já em geração vai até o fim e pode usar parte dela.
- **Parada de emergência (funciona mesmo sem o painel/servidor Python):**
  ```powershell
  pwsh -ExecutionPolicy Bypass -File .\scripts\emergency-stop.ps1
  ```
- **Atualizar `google-colab-cli` e agentes no disco `D:`:**
  ```powershell
  $env:UV_TOOL_DIR="D:\SLT-Studio\tools\uv-tools"
  $env:UV_TOOL_BIN_DIR="D:\SLT-Studio\tools\bin"
  $env:UV_CACHE_DIR="D:\SLT-Studio\cache\uv"
  D:\SLT-Studio\tools\bin\uv.exe tool upgrade google-colab-cli
  pwsh -ExecutionPolicy Bypass -File .\scripts\install-agents.ps1 -IncludeP1
  ```
- **Recuperação manual e desinstalação:** Consulte [docs/RECOVERY.md](file:///D:/SLT-Studio/docs/RECOVERY.md), [docs/ARCHITECTURE.md](file:///D:/SLT-Studio/docs/ARCHITECTURE.md) e [docs/SECURITY.md](file:///D:/SLT-Studio/docs/SECURITY.md).

## Uso das imagens e dos vídeos

Os vídeos gerados são para **uso não comercial** e servem de base para criação de conteúdo. Cada modelo tem a própria licença, e as informações dele no catálogo mostram se ela permite uso comercial. Usar o resultado fora da licença do modelo, inclusive em canal monetizado, é **por conta e risco de quem usa**. Este aviso não autoriza o que a licença do modelo proíbe.

## Licença

MIT. Veja o arquivo `LICENSE`.
