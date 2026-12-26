# Status da Implementação — Smells Like Tech AI Hub

## Studio 1.6.5 · A geração vai até o fim · 26/12/2026

**Problema.** Um vídeo de 3 s no HunyuanVideo 1.5, na T4, foi interrompido no meio com "A operação ultrapassou o prazo disponível". O Studio limitava todo vídeo a 60 minutos, mesmo quando a própria estimativa passava disso. O prazo da sessão, o máximo de 120 minutos e o teto de CCUs também podiam cortar uma geração em andamento.

**Mudança.** Imagem e vídeo não têm mais prazo. Durante a geração, nenhum limite automático encerra a máquina: o prazo da sessão é estendido, e os limites voltam a valer quando o arquivo chega. Um pedido novo feito com o limite já atingido é recusado sem derrubar o que está gerando. A pessoa continua podendo parar, desconectar ou usar a emergência.

**Queda de conexão.** A geração roda num processo próprio na VM, e o Studio acompanha em trechos de 30 segundos. Se a conexão cair, ele volta ao mesmo trabalho, sem recomeçar. Parar agora encerra o processo na VM em até um minuto; antes, a VM terminava o vídeo descartado. O PC não entra em suspensão automática enquanto gera, e fechar o Studio com uma geração em andamento mostra um aviso.

**Gasto em CCUs.** O andamento mostra o gasto estimado e o que já foi usado, no PC e no celular. Antes de gerar, a estimativa aparece junto do tempo quando a combinação já foi medida. O cálculo usa a taxa lida da conta quando só há esta máquina ligada, ou a taxa indicativa da GPU. Se o saldo não bastar até o fim, a tela avisa.

**Validação.** Testes automáticos e tela do PC conferida com o Colab simulado: vídeo concluído com o prazo vencido no meio e duas quedas de conexão. **Pendente:** observar uma geração com mais de 60 minutos no Colab real. Se o saldo acabar ou o Colab desligar a máquina, a geração ainda se perde.

## Studio 1.6.4 · Espera ajustada · 24/12/2026

**Problema.** No Colab real, a espera da 1.6.3 parou aos 19 e aos 10 minutos. Nas duas vezes a resposta mudou de "sem vaga" (HTTP 503) para recusa por limite da conta (HTTP 412), que encerrava na hora. Os registros indicam outra máquina ligada na mesma conta. A recusa por cota (HTTP 400) também pode ser passageira: na G4, o pedido seguinte recebeu 503.

**Mudança.** O Studio continua esperando no 412 e avisa quando há outra máquina ligada na conta, sem mexer nela. O 400 só é definitivo depois de quatro recusas seguidas. Falha desconhecida ainda encerra na primeira resposta. A confirmação de conexão permite escolher não esperar, 30 min, 1 h, 2 h ou 4 h, no PC, no celular pelo Wi-Fi e pela conta Google. O padrão continua em `gpu_wait_minutes`. Depois de 30 minutos, a pausa entre pedidos passa de 30 para 60 segundos. A cada 10 minutos o saldo é relido: sem leitura confiável nenhum pedido novo é feito, e a espera encerra se o saldo não permitir a sessão.

**Parada durante a espera.** Na 1.6.3, a parada de emergência e o botão Desconectar não interrompiam a espera, e a GPU podia ligar depois. Agora qualquer parada encerra os pedidos. O botão Cancelar já funcionava.

**Validação.** Testes automáticos e telas do PC e do celular conferidas com o Colab simulado. Falta observar no Colab real.

## Studio 1.6.3 · Espera por vaga e escolhas prontas no chat · 24/12/2026

**Espera por vaga.** Com a GPU sem vaga no Colab (HTTP 503), o Studio desistia depois de duas tentativas, em cerca de um minuto. Agora repete o pedido por até 30 minutos, com pausa de 30 segundos, e mostra a tentativa e o tempo. Nenhuma máquina fica ligada durante a espera. O botão de cancelar interrompe na hora, e o prazo da sessão só começa quando a GPU é entregue. Recusa por cota ou permissão, limite de sessões e falha desconhecida encerram na primeira resposta. Antes de repetir, o Studio lista as sessões: se surgiu uma máquina da mesma GPU que ele não reconhece, para e avisa, para não ligar duas. O tempo fica em `gpu_wait_minutes`, na seção `[colab]`; 0 volta a uma tentativa.

**Escolhas prontas de imagem e vídeo.** O chat do PC e do celular ganhou botões com lista para duração, formato (com desenho), qualidade, resolução, taxa de quadros e passos. As opções ficam em `quick`, no catálogo `config/media.json`, e cada modelo mostra só o que aceita; o que é fixo aparece em texto. O ajuste fino continua no mesmo lugar e aceita vídeos com mais de 161 quadros, que o formulário do PC recusava. A estimativa de tempo só aparece para resolução e passos já medidos.

Conferido no PC e no celular com Colab simulado. Os testes percorrem todas as combinações oferecidas nos 18 modelos. **Pendente:** as resoluções maiores e menores que o padrão ainda não foram geradas numa GPU real, e a espera por vaga ainda não foi observada no Colab real.

## Studio 1.6.2 · Memória da L4 e tela sem máquina ligada · 23/12/2026

**High-RAM na L4.** O Colab só oferece a L4 com memória alta. O painel desmarcava High-RAM e mostrava "RAM Padrão" sem explicar. Agora o PC e o celular mostram "High-RAM · 53 GiB" fixo na L4, com o motivo na dica do PC. As outras GPUs mostram a memória de cada opção, e a escolha volta ao trocar de GPU. O pedido enviado ao Colab não mudou.

**Erro sem máquina ligada.** Desde a 1.6.0, um modelo de código selecionado sem máquina ligada interrompia a atualização do painel com "Cannot read properties of null". O aviso de conexão e a aba CCUs ficavam sem atualizar. A GPU usada na estimativa de duração agora trata esse caso.

Conferido no painel e na tela do celular com Colab simulado. Testes Python e 15 testes de JavaScript aprovados. O APK 1.6.2 ainda não foi testado em celular físico.

## Studio 1.6.1 · LTX-2.3 até 20 segundos com som · 23/12/2026

O LTX-2.3 da versão 1.6.0 publicada gerou três vídeos completos na L4, com o leitor de texto do repositório da Lightricks em 16 bits. A pendência registrada na 1.6.0 está resolvida e o catálogo passa a oferecer 15 e 20 segundos. O motor de geração é o mesmo da 1.6.0; mudam o catálogo e os textos.

| Vídeo | Tempo | Pico de VRAM | Resultado |
|---|---|---|---|
| 5 s, 768 × 512 | 200 s | 13,9 GiB | Cachorro de frente, patas corretas, trote em vez de corrida. Som fraco: ruído grave contínuo, sem latido reconhecido. |
| 15 s, 512 × 768 | 358 s | 15,7 GiB | Mesma personagem do começo ao fim. Fala exata na transcrição e grito no final. A mão pedida não apareceu e o pico do som chegou a 0,8 dB acima do limite. |
| 20 s, 768 × 512 | 424 s | 16,8 GiB | Cabana e silhueta estáveis num plano só. A luz da janela não apagou como pedido. |

Os tempos incluem carregar o modelo. O download levou 495 s. Cada duração nova tem uma única medição.

**Pendente.** Qwen-Image e Wan 2.2 A14B exigem A100 e não foram testados. O APK 1.6.1 ainda não foi testado em celular físico.

## Studio 1.6.0 · Modelos de mídia testados, vídeo com som e duração · 23/12/2026

A versão revisa o catálogo de imagem e vídeo com gerações reais nas GPUs L4 e T4 com RAM alta, troca os ajustes que faziam os modelos falhar e acrescenta duração, nota e vídeo com som.

**Por que os modelos falhavam**

- **Memória recusada sem motivo.** O Studio somava o tamanho dos arquivos em FP32 e contava duas vezes os pesos publicados em duas pastas. Agora lê o cabeçalho de cada arquivo e calcula o uso em 16 bits.
- **Pedido ignorado.** Vários modelos só entendem inglês. A própria VM traduz o pedido na CPU, sem enviar o texto a outro serviço, e o texto entre aspas chega intacto.
- **Ajustes errados.** Passos, orientação e quadros seguem agora os valores do fabricante de cada modelo.
- **Disco cheio.** O cache novo do Hugging Face guarda os pesos numa pasta comum. A troca de modelo passou a liberar essa pasta e a contar os bytes dela no andamento.
- **Emendas verticais nas imagens.** A decodificação em blocos ficou restrita a vídeo, a imagens grandes e à segunda tentativa por falta de memória.

**Novidades**

- **Vídeo com som.** O LTX-2.3 gera imagem, ambiente, efeitos e fala no mesmo pedido, na L4. O codificador de texto roda em processo separado e devolve a RAM antes da geração.
- **Duração no chat.** Cada modelo de vídeo mostra as durações que consegue gerar e o tempo estimado na GPU ligada, no PC e no celular.
- **Benchmark no catálogo e nota de 1 a 10.** O registro local guarda só dia, GPU, RAM, modelo, resolução, duração, tempo e nota.
- **Modelos novos.** LTX-2.3, LTX 13B, Wan 2.2 5B Turbo, Wan 2.2 Rapid 14B e Qwen-Image 2.1 Turbo. O FLUX.1 Schnell passou a usar um espelho aberto com arquivos de SHA-256 idêntico e deixou de pedir token.
- **Modelos avaliados e deixados de fora.** Wan 2.1 1.3B e SANA-Video, lentos ou fracos nos testes.
- **Cache de pesos no Google Drive removido.** Na L4, o Hugging Face entregou de 362 a 381 MB/s e o Drive, de 67 a 98 MB/s na primeira leitura.
- **Uso dos vídeos.** O catálogo, o aplicativo e o README avisam que os vídeos são para uso não comercial, mostram a licença de cada modelo e dizem que o uso fora dela é por conta e risco de quem usa.

**Medições na L4 (pelo mesmo motor do Studio, pedidos em português)**

| Modelo | Saída | Tempo |
|---|---|---|
| LTX-2.3 com som | 5 s, 512 × 768 | cerca de 4 min |
| LTX-2.3 com som | 10 s, 512 × 768 | 283 s |
| LTX 13B | 10 s e 15 s | 358 s e 506 s |
| Qwen-Image 2.1 Turbo | 1024 × 1024, com e sem referência | 134 s |
| FLUX.1 Schnell, sem token | 1024 × 1024 | 84 a 139 s |

Os tempos incluem carregar o modelo e não incluem o download. A fala em português do LTX-2.3 foi conferida por transcrição automática. O volume medido ficou entre -10,8 e -14,3 LUFS, sem picos acima de 0 dB.

**Leitor de texto do LTX-2.3.** Vem do repositório da Lightricks em 16 bits, com 24,4 GB em vez de 48,8 GB. Foram comparados trechos de 160 partes sorteadas: 159 são idênticas às do pacote original e uma ficou sem resposta da rede. A configuração carregada é equivalente. Na T4 com RAM alta ele baixou e codificou o pedido com pesos reais. A geração seguinte parou por falta de VRAM, mesmo com 65 quadros: o LTX-2.3 precisa da L4 ou maior. Os vídeos da L4 foram gerados com a cópia convertida do pacote original; a geração completa na L4 com o novo repositório está pendente.

**Testes sem GPU.** Bateria completa de Python e 13 testes de JavaScript aprovados.

**Pendente.** Qwen-Image e Wan 2.2 A14B exigem A100 e não foram testados. O LTX-2.3 está limitado a 10 segundos porque durações maiores não foram testadas. FLUX.1 Dev exige aceite de termos. O APK 1.6.0 ainda não foi testado em celular físico.

## Studio 1.5.1 · Rolagem da lista de modelos · 22/12/2026

Na 1.5.0, a lista de modelos do PC crescia além da própria janela. A roda do mouse não alcançava os últimos modelos e o painel de detalhes saía da vista. Agora só a lista rola e os detalhes ficam visíveis. A medição no WebView2, em janelas larga e estreita, reproduziu o problema na 1.5.0 e confirmou a correção. O app Android não tinha o defeito e recebe apenas a nova versão.

## Studio 1.5.0 · Andamento real, anexos e celular como espelho · 22/12/2026

A versão troca a porcentagem fixa em 0% por etapas medidas na VM, mantém **Anexar** visível em todos os modelos, mostra o que cada um lê e dá ao celular as funções do PC. Inclui a correção de saldo descrita abaixo.

- **Origem do problema.** O worker só informava andamento após o primeiro passo da geração. Abrir bibliotecas, carregar pesos e ler o texto não apareciam. O registro da tentativa relatada não permite dizer em qual dessas etapas ela ficou.
- **Leitura de imagens.** Conferida em 22/12/2026 nas páginas do Ollama: Qwen3.5 9B, Qwen3.8 27B, Qwen4 e Devstral Small 2 aceitam imagens. Os outros modelos de chat do catálogo leem só texto.
- **Verificação.** A CI local passou com testes novos de etapas, sinal da VM, previsão, anexos, rotas negadas ao celular, conversas privadas e envio dos chats ao Drive. As telas do PC e do celular foram conferidas no navegador com um Colab simulado: geração, troca de modelo, renomeação e resposta de texto passaram nos dois sentidos.
- **Pendente.** Medir as etapas em uma GPU real, com autorização de uso de CCUs, e testar o APK em um aparelho.

## Reconciliação local de CCUs · 22/12/2026

Após um intervalo maior que o limite de uma sessão, o Studio separa uma queda de saldo do consumo do projeto quando as duas leituras oficiais da mesma conta indicam inatividade e não há evidência de uso pelo Studio. Se houver falha na consulta de sessões, trabalho em andamento ou dados insuficientes, o cálculo permanece conservador. O painel preserva a diferença sem atribuir sua causa e deixa de repetir a recusa anterior quando o único motivo era um teto já recomposto. O saldo oficial e a reserva continuam valendo.

A CI local passou com 210 testes Python e 4 JavaScript. Cinco casos novos cobrem a diferença sem atribuição, a reserva, sessões registradas, intervalos curtos, falha de consulta e a exibição do aviso. A validação não iniciou máquinas. Publicada na versão 1.5.0.

## Atualização de instalações 1.3 no Windows · 22/12/2026

A etapa de importação da versão 1.4.0 falhava quando o instalador encontrava o modelo antigo de settings.toml. O carregador agora reconhece os caminhos padrão das duas versões e mantém as pastas personalizadas. A correção não reescreve o arquivo local nem transfere o banco de dados.

A CI local passou com 205 testes Python e 4 JavaScript. O instalador de teste sobre a configuração antiga concluiu as etapas Studio, Colab e Import sem alterar o arquivo. A janela WebView2 carregou o painel e o banco foi criado na pasta de teste. A versão 1.4.1 inclui a correção no Windows e mantém o Android alinhado com a versão do portal.

## Studio 1.4.0 · Verificação no Windows · 21/12/2026

**CI local aprovada.** O Windows executou 202 testes Python e 4 JavaScript. O TestClient do Starlette ainda emite um aviso de descontinuação sobre o uso de httpx.

O projeto não foi vinculado a faturamento. Há dois clientes, de computador e Android, com `openid`, `userinfo.email` e `drive.appdata`. O Google confirmou o status **Em produção** após o cadastro das páginas de [apresentação](https://softwares.smellsliketech.com.br/slt-studio/), [privacidade](https://softwares.smellsliketech.com.br/slt-studio/privacidade/) e [termos](https://softwares.smellsliketech.com.br/slt-studio/termos/). A análise de acesso aos dados foi dispensada. A exibição da marca ainda depende da verificação pelo Google. A autorização obtida durante o teste pode precisar de renovação [após sete dias](https://support.google.com/cloud/answer/15549945).

- O Windows usa PKCE com retorno local. O login real passou com os três escopos, a leitura da pasta exclusiva do app funcionou e o acesso persistiu no PC. O Studio indica quando falta a permissão do Drive e limpa os parâmetros da barra de endereço ao terminar. O instalador foi executado em pasta de teste e reconheceu o cliente copiado para a configuração local protegida. O arquivo fica fora do Git e do instalador.
- O Android usa Google Play Services. A compilação do APK 1.4.0 com OAuth foi assinada com o mesmo certificado da versão 1.3.1. O pacote não inclui o JSON do computador. O ADB ainda não detectou o aparelho.
- Em simulação, a fila recuperou o trecho de código e repetiu a geração de mídia com os mesmos parâmetros, semente e referência. A nova tentativa depende de ação explícita e do modelo ativo. O celular recebe apenas o progresso resumido. A versão do Ollama para instalação em Linux x86-64 foi fixada com tamanho e SHA-256.
- O Colab retornou taxa zero e nenhuma sessão ativa com o arquivo de controle isolado. A leitura original do arquivo de bloqueio de sessões falhou por permissão no Windows. O planejamento da T4 recusou a alocação pelo teto móvel de 30 dias. O cálculo inclui a queda de saldo entre leituras distantes, sem evidência de atribuição ao Studio. A política não foi alterada.


O teste de campo no Android e a validação de vídeo em GPUs de maior capacidade continuam pendentes.
