# Monitor Portuário — Lineup → AIS

Acompanhamento de navios por porto combinando o **lineup oficial** da autoridade portuária com posições **AIS em tempo real (Open Waters AIS)**, rodando 100% em **GitHub Actions + GitHub Pages** (sem VM 24h e sem proxy).

## Arquitetura

```text
config/ports.json          # Cadastro modular dos portos (coords, fator costeiro, aliases AIS, coletor)
collectors/
  imbituba_scpar.py        # Coletor oficial SCPar (RDO PDF SisTrafegus + fallback HTML)
data/
  mmsi_cache.json          # Cache permanente Nome/IMO -> MMSI (versionado no repositório)
  state_<porto>.json       # Estado persistente de rastreio (was_berthed, último AIS)
  <porto>.json             # Payload final consumido pelo frontend
update_lineup.py           # Motor Lineup -> AIS (janela 5 dias, unidades BR, saída/limpeza)
index.html                 # Frontend standalone para GitHub Pages (com seletor de porto)
.github/workflows/update.yml # Agendamento a cada 30 min + workflow_dispatch
```

## Como rodar localmente

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python update_lineup.py
```

Para visualizar o frontend localmente:

```bash
python3 -m http.server 8000
```

Abra `http://localhost:8000` no navegador.

> **Fontes AIS e secrets opcionais:**
> * A **Open Waters AIS** funciona sem token para uso pessoal (opcionalmente aceita `OPENWATERS_TOKEN`).
> * Para aumentar a cobertura costeira no Brasil, você pode criar uma chave gratuita em [aisstream.io](https://aisstream.io) e cadastrá-la como secret **`AISSTREAM_API_KEY`** em **Settings → Secrets and variables → Actions** no GitHub (nunca grave chaves no código). Quando configurada, o motor consulta o `aisstream.io` automaticamente para navios sem sinal recente (< 3h) na Open Waters.

## Publicação no GitHub Pages

1. Faça push deste repositório para `ccgmariano/<nome-do-repo>`.
2. Em **Settings → Pages**, selecione **Deploy from a branch**, branch `main` e pasta `/ (root)`.
3. Em **Actions**, habilite o workflow **Atualizar Lineup e AIS** (ele roda automaticamente a cada 30 minutos e só faz commit quando `data/` mudar).

## Como adicionar um novo porto (ex.: Santos)

1. Crie um novo módulo em `collectors/<porto>_<fonte>.py` implementando `collect(port_cfg) -> {"emitted_at": ..., "source_used": ..., "vessels": [...]}` no mesmo formato padronizado de `collectors/imbituba_scpar.py`.
2. Adicione a entrada do novo porto em `config/ports.json` com `code`, `name`, `coords`, `coastal_factor`, `destination_aliases` (ex.: `["BRSSZ", "SANTOS"]`), `collector` e `active: true`.
3. Rode `python update_lineup.py`. O arquivo `data/<porto>.json` será gerado automaticamente e o seletor de porto em `index.html` passará a exibir o novo porto sem alterar o frontend.
