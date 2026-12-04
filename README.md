# cdp

Helper Python (zero dependências externas) para controlar uma instância já aberta do Google Chrome via **Chrome DevTools Protocol (CDP)** usando `DevToolsActivePort` (Chrome 144+).

## Recursos

- **Aprovação única (`daemon`):** mantém uma única conexão WebSocket persistente com o Chrome em segundo plano, evitando o diálogo *"Allow remote debugging?"* a cada comando.
- **Ponteiro visual do agente (`cursor`, `click`, `type`):** injeta um cursor SVG animado + borda discreta + etiqueta da tarefa (compatível com CSP / Trusted Types, como Power Apps) para indicar visualmente que o agente está operando na tela.
- **Agrupamento de abas por tarefa (`group`, `ungroup`, `groups`):** organiza as abas usadas pelo agente em *Tab Groups* do Chrome com nome e cor baseados no trabalho atual (ex.: `"PowerApps Dev"`), via mini-extensão Manifest V3 incluída em `extension/`.

## Requisitos

1. **Python 3.10+**
2. **Google Chrome 144+** com depuração remota habilitada:
   - Abra `chrome://inspect/#remote-debugging`
   - Marque **Enable remote debugging**
3. **Para agrupamento de abas (carregar 1 vez):**
   - Abra `chrome://extensions`
   - Ative o **Modo do desenvolvedor**
   - Clique em **Carregar sem compactação** e selecione a pasta `extension/` deste repositório

## Uso

### 1. Iniciar o daemon (aprovação única no Chrome)

```bash
# Inicia o daemon em segundo plano — clique em "Permitir / Allow" apenas 1 vez no Chrome
python cdp.py daemon start

# Verificar status / encerrar
python cdp.py daemon status
python cdp.py daemon stop
```

Enquanto o daemon estiver rodando, todos os comandos abaixo reutilizam a mesma conexão sem pedir permissão novamente.

### 2. Abrir abas com grupo de tarefa e ponteiro visual

```bash
# Abre (ou foca) o Power Apps, coloca no grupo "PowerApps Dev" e ativa o ponteiro do agente
python cdp.py open https://make.powerapps.com --group "PowerApps Dev" --color blue --cursor

# Listar abas abertas
python cdp.py list

# Navegar uma aba existente mantendo o ponteiro
python cdp.py navigate "powerapps" https://make.powerapps.com --cursor --label "PowerApps Dev"
```

### 3. Controlar o ponteiro visual e interagir com a página

```bash
# Exibir, mover ou ocultar o ponteiro manualmente
python cdp.py cursor show "powerapps" --label "PowerApps Dev" --persist
python cdp.py cursor move "powerapps" 420 260
python cdp.py cursor hide "powerapps"

# Clicar por seletor CSS ou coordenadas (move o ponteiro + anima clique + dispara evento real)
python cdp.py click "powerapps" --selector "button[aria-label='Create']" --label "PowerApps Dev"
python cdp.py click "powerapps" --x 320 --y 180

# Digitar texto (opcionalmente clicando no campo antes)
python cdp.py type "powerapps" "Meu App" --selector "input[type='text']"
```

### 4. Gerenciar grupos de abas

```bash
# Agrupar uma aba existente em um grupo nomeado
python cdp.py group "powerapps" "PowerApps Dev" --color blue

# Listar todos os grupos de abas
python cdp.py groups

# Renomear / mudar cor de um grupo
python cdp.py rename-group "PowerApps Dev" "PowerApps Prod" --color green

# Remover aba do grupo
python cdp.py ungroup "powerapps"
```

### 5. Outros utilitários

```bash
# Executar JavaScript em uma aba
python cdp.py eval "powerapps" "document.title"

# Tirar screenshot de uma aba
python cdp.py screenshot "powerapps" tela.png
```
