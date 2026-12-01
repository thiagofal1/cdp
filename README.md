# cdp

Helper Python (zero dependências externas) para controlar uma instância já aberta do Google Chrome via **Chrome DevTools Protocol (CDP)** usando `DevToolsActivePort` (Chrome 144+).

## Requisitos

- Python 3.10+
- Google Chrome 144+ com depuração remota habilitada:
  1. Abra `chrome://inspect/#remote-debugging`
  2. Marque **Enable remote debugging**

## Uso

Ao rodar o primeiro comando, clique em **Permitir / Allow** no aviso que aparecer no Chrome.

```bash
# Listar abas abertas
python cdp.py list

# Abrir URL (ou focar aba já aberta)
python cdp.py open https://make.powerapps.com

# Navegar uma aba existente
python cdp.py navigate "powerapps" https://exemplo.com

# Executar JavaScript em uma aba
python cdp.py eval "powerapps" "document.title"

# Tirar screenshot de uma aba
python cdp.py screenshot "powerapps" tela.png
```
