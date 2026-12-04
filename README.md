# cdp

Helper Python (zero dependências externas) para controlar a janela principal autenticada do Google Chrome via **Chrome DevTools Protocol (CDP)** usando `DevToolsActivePort` (Chrome 144+), com:
- **Sessão persistente** em background (pede permissão apenas 1 vez por sessão)
- **Acesso nativo a iframes cross-origin** (como o `EmbeddedStudio` do Power Apps Studio)
- **Cliques, teclado/atalhos e clipboard reais** (`Input.dispatchMouseEvent`, `Input.dispatchKeyEvent`, `Browser.grantPermissions`)
- **Servidor MCP integrado** (`python cdp.py mcp`)

## Comandos Principais

```powershell
# Listar abas (use --all para incluir iframes cross-origin/OOPIF)
python cdp.py list
python cdp.py list --all

# Listar a árvore completa de iframes de uma aba (ex.: Power Apps Studio)
python cdp.py frames "make.powerapps.com"

# Executar JS direto dentro de um iframe isolado (ex.: EmbeddedStudio do Power Apps)
python cdp.py eval "make.powerapps.com" "location.href" --frame "EmbeddedStudio"

# Cliques e atalhos nativos (isTrusted: true — funciona em React, FluentUI e Monaco)
python cdp.py click "make.powerapps.com" 300 200
python cdp.py click "make.powerapps.com" 150 320 --button right
python cdp.py type "make.powerapps.com" --key "Ctrl+A"
python cdp.py type "make.powerapps.com" --text "Notify(\"Salvo com sucesso!\")"

# Liberar leitura/escrita de área de transferência (para Colar código YAML no Power Apps)
python cdp.py grant-clipboard "https://authoring.us-il109.gateway.prod.island.powerapps.com"

# Executar qualquer método bruto do protocolo CDP
python cdp.py raw "Target.getTargets"

# Gerenciar sessão persistente
python cdp.py daemon
python cdp.py status
python cdp.py stop
```
