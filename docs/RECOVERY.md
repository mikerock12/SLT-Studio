# Recuperação de Falhas e Contingência — Smells Like Tech AI Hub

## 1. Parada de Emergência (Sem Servidor Python/Painel)

Se o painel local não estiver aberto ou se o processo Python tiver sido encerrado abruptamente, execute diretamente no PowerShell:

```powershell
pwsh -ExecutionPolicy Bypass -File D:\SLT-Studio\scripts\emergency-stop.ps1
```

Este script:
1. Consulta `D:\SLT-Studio\tools\bin\colab.exe --config D:\SLT-Studio\state\colab\sessions.json sessions`;
2. Inspeciona os arquivos de lease persistentes em `D:\SLT-Studio\state\leases\*.lease.json`;
3. Encerra **somente** as sessões pertencentes ao Hub (`slt-aihub-*`), preservando eventuais notebooks externos do usuário;
4. Confirma o encerramento em `colab sessions` e exibe o saldo final em `colab usage`.

## 2. Desconexão Manual pelo Navegador (Queda de CLI ou Estado Desconhecido)

Quando uma falha de rede impede a confirmação de `colab stop`, o Hub marca o lease como `ESTADO DESCONHECIDO` (`status = "unknown"`) e **bloqueia novas alocações** até reconciliação. Para garantir imediatamente que nenhuma VM continue consumindo CCUs:

1. No Google Chrome autenticado com sua conta Google AI Pro, acesse: `https://colab.research.google.com/`
2. No menu superior de qualquer notebook (ou tela inicial), clique em **Ambiente de execução** (*Runtime*) → **Gerenciar sessões** (*Manage sessions*).
3. Verifique todas as sessões ativas listadas.
4. Clique em **Encerrar** (*Terminate*) ao lado da sessão ativa e confirme.
5. Após restabelecer a rede no PC, reconcilie o estado local com:
   ```powershell
   D:\SLT-Studio\.venv\Scripts\aihub.exe session status --reconcile
   ```

## 3. Recuperação Após Reinício do Windows / Queda de Energia

Os leases de sessão são gravados em disco (`D:\SLT-Studio\state\leases\`) **antes** de `colab new`. Ao reiniciar o PC:
- Executar `aihub session status --reconcile` ou `aihub session stop` compara automaticamente os leases locais com `colab sessions` no servidor, encerrando sessões expiradas e limpando leases cujas VMs já foram recicladas pelo backend do Colab.
- **Nota:** O supervisor local não consegue encerrar uma VM remota enquanto o PC estiver desligado ou sem internet; por isso, mantenha sessões curtas e nunca desative `auto_stop = true`.

## 4. Limpeza de Histórico Local e Desinstalação Segura

- **Apagar apenas histórico local SQLite e logs (sem afetar conta Google):**
  ```powershell
  D:\SLT-Studio\.venv\Scripts\aihub.exe history purge --yes
  ```
- **Desinstalação completa do AI Hub:**
  1. Garanta que não há sessão ativa: `pwsh -File D:\SLT-Studio\scripts\emergency-stop.ps1`
  2. Pare o servidor local: `pwsh -File D:\SLT-Studio\stop-hub.ps1`
  3. (Opcional) Limpe o token OAuth2 do Colab CLI no keyring do Windows: `D:\SLT-Studio\tools\bin\colab.exe logout`
  4. Remova a pasta `D:\SLT-Studio`. Nenhuma ferramenta global pré-existente (`Python`, `Node`, `Git`, `VS Code`, `Codex CLI`) será afetada.
