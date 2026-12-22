# Arquitetura — Smells Like Tech AI Hub

## 1. Visão Geral

O **Smells Like Tech AI Hub** é uma central local de agentes de desenvolvimento operando no Windows (`D:\SLT-Studio`) que delega a inferência pesada de modelos de pesos abertos para GPUs temporárias do **Google Colab**, sob rigorosa supervisão de orçamento de Compute Units (CCUs).

O host local detectado (`Intel Core i5-6500`, 16 GB RAM, iGPU `Intel HD Graphics 530` sem GPU NVIDIA dedicada) mantém apenas o código-fonte, os agentes de desenvolvimento, o banco de auditoria SQLite, o painel de controle e o gateway loopback.

```text
PC Local (Windows — D:\SLT-Studio)
  ├── Agentes (OpenCode P0, Codex CLI P0, Aider P1, Goose P1, Cline P1)
  │     └── Perfis isolados em D:\SLT-Studio\state\agents\<agente>
  │     └── Conectam SOMENTE em http://127.0.0.1:11435/v1 (Token Local)
  ├── Gateway Loopback + Budget Guard (FastAPI — 127.0.0.1:11435)
  │     ├── Semáforo serial (concorrência = 1)
  │     ├── Validação de modelo (proibido :cloud), contexto e tokens de saída
  │     ├── Tradutor oficial /v1/responses <-> /v1/chat/completions (suporte Codex CLI)
  │     └── Nenhum armazenamento de prompts ou código por padrão
  ├── Supervisor + Painel Web PT-BR (FastAPI — 127.0.0.1:8765)
  │     ├── Motor de CCUs (Decimal exato, reserva protegida de 20 CCU, margem de parada)
  │     ├── Leases persistentes em D:\SLT-Studio\state\leases\*.lease.json
  │     ├── SQLite WAL + migrações (D:\SLT-Studio\state\db\aihub.sqlite3)
  │     └── Monitor periódico (60s apenas com sessão ativa) + Auto-Stop
  └── Backend Google Colab (D:\SLT-Studio\tools\bin\colab.exe v0.8.1)
        ├── Transporte Primário: SSH Loopback Oficial via ssh_proxy_guard (sem auto-create)
        ├── Transporte Fallback Oficial: Ponte serializada `colab exec -s <sessao>`
        └── Runtime Remoto Temporário (slt-aihub-<id>)
              ├── colab/probe.py (GPU real, VRAM em MiB por dispositivo, CUDA, RAM, disco)
              ├── colab/install_engine.py (Ollama oficial em 127.0.0.1:11434, 1 modelo/sessão)
              └── Parada confirmada via `colab stop -s <sessao>` + `colab sessions`
```

### Andamento de um pedido

O worker na VM emite `STUDIO_PROGRESS` a cada etapa que começa: abertura do processo, bibliotecas, leitura dos pesos por componente, distribuição na GPU, leitura do texto, passos, conversão e gravação. O processo pai envia um sinal com uso de GPU e RAM a cada 3 s enquanto houver um pedido, inclusive com o worker ocupado. Não há sondagem fora de um pedido.

`aihub.progress.StageTracker` transforma as linhas em etapas, porcentagem e previsão. A porcentagem existe só com bytes ou passos medidos. A previsão usa o ritmo dos últimos passos e a mediana de até cinco execuções iguais na tabela `generation_timings`, que guarda modelo, GPU, passos, pixels e durações, sem prompts. `web/shared.js` contém as regras de tela do painel e do app Android.

## 2. Diretriz de Armazenamento no Disco `D:`

Toda a infraestrutura local instalada pelo projeto reside em `D:\SLT-Studio`:

| Componente | Caminho em `D:` | Variável de Ambiente |
|---|---|---|
| Ambiente Virtual Python do Hub | `D:\SLT-Studio\.venv` | `VIRTUAL_ENV` |
| Binários Isolados (`uv`, `colab`, `aider`) | `D:\SLT-Studio\tools\bin` | `UV_TOOL_BIN_DIR` |
| Ambientes de Ferramentas `uv` | `D:\SLT-Studio\tools\uv-tools` | `UV_TOOL_DIR` |
| Pacotes Node Locais (`opencode-ai`) | `D:\SLT-Studio\tools\npm-global` | `NPM_CONFIG_PREFIX` |
| Extensões VS Code Isoladas (`Cline`) | `D:\SLT-Studio\tools\vscode-extensions` | `--extensions-dir` |
| Cache `uv` / `pip` / `npm` | `D:\SLT-Studio\cache\{uv,pip,npm}` | `UV_CACHE_DIR`, `PIP_CACHE_DIR`, `NPM_CONFIG_CACHE` |
| Cache Hugging Face | `D:\SLT-Studio\cache\huggingface` | `HF_HOME`, `HUGGINGFACE_HUB_CACHE` |
| Modelos Ollama Locais (quando aplicável) | `D:\SLT-Studio\models\ollama` | `OLLAMA_MODELS` |
| Temporários de Execução | `D:\SLT-Studio\state\tmp` | `TEMP`, `TMP` |
| SQLite, Logs, Leases e Chaves SSH | `D:\SLT-Studio\state\{db,logs,leases,ssh}` | `AIHUB_ROOT` |
| Estado de Sessões do Colab CLI | `D:\SLT-Studio\state\colab\sessions.json` | `--config` |

### Exceções Documentadas no Disco `C:`
1. **Windows Credential Manager (`keyring` do SO):** O `google-colab-cli 0.8.1` armazena o refresh token OAuth2 criptografado no cofre nativo de credenciais do Windows (`service_name="google-colab-cli"`), evitando arquivos de credenciais em texto claro.
2. **Configuração global leve do `google-colab-cli`:** O arquivo de preferências/avisos `~/.config/colab-cli/settings.json` (< 4 KB) usa o diretório padrão do usuário, enquanto o estado de sessões ativas é redirecionado para `D:\SLT-Studio\state\colab\sessions.json` via `--config`.
3. **Ferramentas pré-existentes reutilizadas:** Instalações já presentes no host (`Python 3.11/3.14`, `Git`, `OpenSSH`, `Node.js`, `VS Code` e `Codex CLI`) são reutilizadas in-place sem movimentação, preservando outros projetos do usuário.

## 3. Integração Opcional com `googlecolab/colab-mcp`

Quando utilizado em clientes MCP compatíveis pelo operador humano, o servidor oficial `googlecolab/colab-mcp` deve ser executado via `D:\SLT-Studio\tools\bin\uvx.exe` com caches em `D:`, **nunca** concedendo ferramentas diretas de criação de runtime a agentes secundários sem passar pelo `HubSupervisor`:

```json
{
  "mcpServers": {
    "colab-mcp": {
      "command": "D:\\SLT-Studio\\tools\\bin\\uvx.exe",
      "args": ["git+https://github.com/googlecolab/colab-mcp"],
      "env": {
        "UV_CACHE_DIR": "D:\\SLT-Studio\\cache\\uv",
        "TEMP": "D:\\SLT-Studio\\state\\tmp"
      }
    }
  }
}
```
