# ETL Ovitrampas – Recife 2026

**Apresentação final — Engenharia de Dados**

📦 Repositório: [github.com/pedropereiras/Engenharia-de-dados---Ovitrampas](https://github.com/pedropereiras/Engenharia-de-dados---Ovitrampas)

Pipeline ETL que **extrai, trata e carrega os dados do monitoramento de ovitrampas (armadilhas de dengue) do Recife em 2026** — 31.455 registros de 12 ciclos — em **SQLite**, com carga opcional para **MongoDB Atlas** (dado bruto) e **Neon (Postgres)** (dado tratado). Como produtos da pipeline há uma **camada analítica** pronta para BI, dois **notebooks** de análise, exportação **CSV** e um **servidor MCP** que expõe o banco como tools de consulta.

Sumário: [1. O caminho do dado](#1-o-caminho-do-dado) · [2. Fonte de dados](#2-fonte-de-dados) · [3. Etapas da pipeline](#3-etapas-da-pipeline) · [4. O código](#4-o-código) · [5. Bancos de dados](#5-bancos-de-dados) · [6. Frameworks](#6-frameworks-e-bibliotecas) · [7. Produtos](#7-produtos-obtidos) · [8. Como executar](#8-como-executar) · [9. Modelo dimensional](#9-modelo-dimensional) · [10. Qualidade dos dados](#10-qualidade-dos-dados--pontos-conhecidos) · [11. Segurança](#11-segurança-do-repositório)

## 1. O caminho do dado

```text
FONTE PÚBLICA
arquivo ovitrampas_2026.xlsx/.csv — 31.455 registros × 17 colunas
        │
        │  ① extração ............ src/extract.py   (xlsx/csv → DataFrame)
        ▼
dado bruto (cabeçalhos originais, datas como texto, nomes com matrícula colada)
        │
        │  ② transformação ...... src/transform.py (limpeza + chaves surrogate)
        ▼
6 dimensões + 1 fato (31.455 linhas)
        │
        │  ③ carga ............... src/load.py      (SQLite em transação única,
        ▼                                          incremental e idempotente)
banco/ovitrampas.db
        │
        │  ④ camada analítica ... src/ingestao.py  (agg_*/kpi_* reconciliados
        ▼                                          com o fato)
PRODUTOS ──┬── dados/saida/ovitrampas_limpo.csv ....... Excel / Power BI
           ├── notebook de limpeza (didático) ......... demonstração das etapas
           ├── notebook analítico (KPIs, mapas) ....... análise e estatística
           ├── servidor MCP (servidor_mcp.py) ......... consulta por tools
           ├── MongoDB Atlas — opcional (dado bruto) .. src/carregar_mongodb.py
           └── Neon Postgres — opcional (dado tratado)  carregar_neon.py
```

> **Nota sobre a origem:** o dado chega como **arquivo público** exportado do
> sistema municipal de monitoramento — este programa **não expõe API REST**
> disponível. O ponto de entrada da pipeline é `src/extract.py`, exatamente a
> camada que evoluiria caso uma API seja publicada — o restante do fluxo
> (transformação → carga → produtos) não mudaria.

**Números do dado:** 31.455 registros · 12 ciclos · 8 distritos sanitários ·
86 bairros · 2.871 ovitrampas · 678 agentes · 5.907.811 ovos contados ·
leituras entre 26/01 e 03/08/2026.

## 2. Fonte de dados

- `dados/entrada/ovitrampas_2026.xlsx` — arquivo original (aba `CICLO 1`);
- `dados/entrada/ovitrampas_2026.csv` — versão convertida do xlsx (mesmo conteúdo).

O dataset conta com **31.455 registros × 17 colunas** cobrindo **12 ciclos** de
coleta e **8 distritos sanitários** (DS). Cada linha representa o monitoramento
de uma ovitrampa em um ciclo, com datas de coleta → apoio → laboratório →
leitura → digitação/envio ao DS, quantidade de armadilhas (`qt`), contagem de
ovos (`n_ovos`), agente responsável, técnico de laboratório e observações.

Esses arquivos são ignorados pelo Git por poderem conter dados operacionais e
identificáveis — copie-os para `dados/entrada/` antes de executar (§8).

## 3. Etapas da pipeline

### 3.1 Extração — `src/extract.py`

Le o `.xlsx` (aba `CICLO 1`) ou o `.csv` e seleciona as 17 colunas de origem
(`ANO`, `CICLOS`, `DS`, `BAIRRO`, `AGENTE / MATRICULA`, `DT_*`, `N_OVOS`…).
É aqui que, no futuro, uma API pública seria integrada sem tocar nas demais
etapas.

### 3.2 Transformação e limpeza — `src/transform.py`

| Etapa | Ação |
|---|---|
| **Cabeçalhos** | Nomes padronizados (`ANO → ano`, `CICLOS → ciclo`, `NM_TEC_LAB → nm_tecnico_lab`, etc.). |
| **Texto** | `strip`, colapso de espaços duplicados e células vazias → `NULL`. |
| **Distrito sanitário** | Numeração romana (`I…VIII`) → inteiro `1…8`. |
| **Datas** | 6 colunas de data convertidas para `datetime`; valores em branco/inválidos → `NULL`. |
| **Números** | `qt` e `n_ovos` para numérico; `ano` e `ciclo` para inteiro. |
| **Agente/matrícula** | Separação de `AGENTE / MATRICULA`: extrai matrículas "coladas" ao nome (ex.: `ANGÉLICA BRITO79.718-0`), trata `S/M` e unifica grafias do mesmo agente com/sem acento (ex.: `JOSÉ ROBERTO`/`JOSE ROBERTO`) mantendo a grafia mais frequente. |
| **Áreas sem agente** | Placeholders `DESCOBERTA`/`ÁREA DESCOBERTA` → `NULL` (não são pessoas). |

**Impacto medido** (relatório exibido ao rodar o pipeline):

| Ajuste | Quantidade |
|---|---|
| Placeholders de área descoberta → nulo | 751 |
| Matrículas "coladas" ao nome extraídas | 18 |
| Registros sem matrícula (mantidos) | 538 |
| Datas em branco (células de data) | 22.734 |
| Datas não vazias inválidas (→ `NULL`) | 1 |
| Valores numéricos inválidos (→ `NULL`) | 0 |
| `n_ovos > 1000` (apenas sinalizado) | 507 |
| Grafias de agentes unificadas | 16 |
| Agentes após unificação | 678 |

### 3.3 Carga — `src/load.py`

Cria o schema apenas quando ele ainda não existe e carrega as tabelas em
**uma única transação**: se qualquer etapa falhar, nada é gravado (rollback).

A carga é **incremental e idempotente**: o que já está no banco não é
regravado e nada do que existe é deslocado. Chaves novas (bairro, agente,
técnico, registro) são atribuídas acima das já usadas, e registros já presentes
em `(id_ovt, ano, ciclo)` reutilizam o `id_registro` original e são ignorados
pela inserção — assim um segundo lote pode trazer agentes ou bairros que
ordenam *antes* dos existentes sem numerar nada por cima. Antes do commit,
`PRAGMA foreign_key_check` precisa retornar vazio.

O terminal mostra o relatório da limpeza, as contagens por tabela e as
contagens da camada analítica.

### 3.4 Camada analítica — `src/ingestao.py`

Recalcula por inteiro (replace) três tabelas de agregação a partir do fato:

| Tabela | Grão | Linhas |
|---|---|---|
| `agg_bairro_ciclo` | bairro × ano × ciclo | 924 |
| `agg_agente` | agente | 678 |
| `kpi_ciclo` | ano × ciclo | 12 |

Antes de gravar, **valida os agregados contra a origem**: soma de `registros`
e de `n_ovos` precisa bater com o fato e o grão de cada tabela precisa ser
único — se algo divergir, a transação inteira é revertida. Executado ao final
do `python main.py` ou avulso (`python src/ingestao.py`); é idempotente.
Registros sem agente ficam fora do `agg_agente` (o `kpi_ciclo` e o
`agg_bairro_ciclo` cobrem a fato inteiro).

### 3.5 Exportação — `src/exportar_csv.py`

Materializa o fato **enriquecido com as dimensões** (24 colunas) em
`dados/saida/ovitrampas_limpo.csv` — separador `;`, UTF-8 com BOM (abre direto
no Excel em português). É o mesmo dado do SQLite, apenas desnormalizado.

## 4. O código

```text
.                          # raiz do repositório
├── main.py                # executa o pipeline completo (+ camada analítica)
├── carregar_neon.py       # ponto de entrada da carga no Neon (Postgres)
├── servidor_mcp.py        # servidor MCP: expõe o banco como tools de leitura
├── requirements.txt       # todas as dependências (pipeline, notebooks, MCP)
├── .env.example           # modelo do .env — copiar e preencher localmente
├── .env                   # MONGODB_URI / DATABASE_URL (não versionado)
├── dados/
│   ├── entrada/           # ovitrampas_2026.xlsx / .csv   (não versionado)
│   ├── saida/             # ovitrampas_limpo.csv          (não versionado)
│   └── geograficos/       # opcional: coordenadas/GeoJSON dos bairros
├── banco/ovitrampas.db    # SQLite gerado pelo pipeline   (não versionado)
├── notebook/
│   ├── tratamento_dados_ovitrampas.ipynb   # didático: limpeza e modelagem
│   ├── VIGIAEDL_reestruturado (1).ipynb    # analítico: KPIs, mapas, estatística
│   └── saidas/            # tabelas geradas pelo notebook analítico
├── src/
│   ├── config.py            # caminhos e constantes (DS, observações, colunas)
│   ├── extract.py           # leitura do arquivo de origem (xlsx/csv)
│   ├── transform.py         # limpeza, tratamento e organização em tabelas
│   ├── database.py          # schema (DDL) do SQLite
│   ├── load.py              # carga no SQLite (com reconciliação de chaves)
│   ├── pipeline.py          # orquestra a execução completa
│   ├── ingestao.py          # camada analítica: agg_*/kpi_* recalculados
│   ├── load_neon.py         # carga das tabelas tratadas no Neon (Postgres)
│   ├── carregar_mongodb.py  # carga opcional (dado bruto) no MongoDB Atlas
│   └── exportar_csv.py      # exporta o dado tratado para CSV
└── tests/                   # testes automatizados (31)
```

`pipeline.py` orquestra as etapas na ordem **extract → transform → load →
ingestão → exportação**; cada módulo tem responsabilidade única e é testável
isoladamente (`tests/`). Os caminhos são resolvidos por `src/config.py`, de
modo que todos os comandos funcionam a partir da raiz.

O `.gitignore` na raiz mantém fora do versionamento `.env`, `__pycache__/`,
`*.db`, `dados/entrada`, `dados/saida` e `notebook/saidas` — todos gerados ou
de uso local. `dados/geograficos/` não é ignorado: os arquivos de referência
geográfica podem ser versionados.

## 5. Bancos de dados

| Banco | Papel | Como é carregado |
|---|---|---|
| **SQLite** (`banco/ovitrampas.db`) | **Principal** — esquema estrela (6 dimensões + 1 fato) + camada analítica (3 tabelas de agregação) | `python main.py` (carga incremental em transação) |
| **Neon / PostgreSQL** (opcional) | Réplica relacional do **esquema estrela** com os dados **tratados** (7 tabelas) para consultas SQL na nuvem | `python carregar_neon.py` — cria só o que falta e insere apenas registros novos (`ON CONFLICT DO NOTHING`, lotes de 1.000, uma transação) |
| **MongoDB Atlas** (opcional, plano M0) | Coleção única `ovitrampas.monitoramento` (~31.455 documentos) com os dados **brutos** da origem (sem tratamento) | `python src/carregar_mongodb.py` — substitui a coleção por completo (idempotente); lê direto o CSV de entrada, sem depender do SQLite |

As credenciais dos dois destinos ficam **apenas** no `.env` (não versionado) —
ver [§11 Segurança](#11-segurança-do-repositório).

## 6. Frameworks e bibliotecas

| Camada | Tecnologia |
|---|---|
| Linguagem | **Python 3.14** |
| Manipulação de dados | **pandas 3.x** + NumPy |
| Leitura de Excel | openpyxl |
| Banco local | **SQLite** (biboteca padrão `sqlite3`) |
| Postgres (Neon) | **SQLAlchemy** + **psycopg** v3 |
| MongoDB | **pymongo** |
| Variáveis de ambiente | python-dotenv |
| Análise / notebooks | **Jupyter**, matplotlib, plotly, seaborn, scipy |
| Servidor MCP | SDK oficial **mcp** 2.x (transporte stdio) |
| Testes | `unittest` (biblioteca padrão) |

Tudo está em `requirements.txt` (`pip install -r requirements.txt`).

## 7. Produtos obtidos

1. **Camada analítica** — `kpi_ciclo`, `agg_bairro_ciclo` e `agg_agente`
   prontos para consumo direto em dashboards/BI, com garantia de reconciliação
   com o fato.
2. **CSV tratado** — `dados/saida/ovitrampas_limpo.csv` (31.455 × 24), abre
   no Excel/Power BI sem tratamento adicional.
3. **Notebooks** — o didático (`tratamento_dados_ovitrampas.ipynb`) demonstra
   as etapas de limpeza; o analítico (`VIGIAEDL_reestruturado (1).ipynb`)
   entrega KPIs, evolução entre ciclos, estatística da distribuição de ovos,
   tempos do fluxo operacional, correlações e **mapas geográficos** dos bairros.
4. **Servidor MCP** — `servidor_mcp.py` expõe o SQLite como **servidor MCP**
   (protocolo aberto, transporte stdio): qualquer cliente MCP — incluindo
   assistentes de IA — consulta o banco pelas tools abaixo, sempre em modo
   somente leitura.

   | Tool | O que faz |
   |---|---|
   | `status_fontes` | situação do SQLite, do CSV tratado e das credenciais (só a presença, nunca os valores) |
   | `listar_tabelas` / `esquema_tabela` | modelo, contagens, colunas, tipos e chaves estrangeiras |
   | `metricas_gerais` / `metricas_por_bairro` / `metricas_por_ciclo` / `metricas_por_agente` | agregados prontos |
   | `consultar_sql` | consulta `SELECT`/`WITH` livre (limite de 1.000 linhas) |
   | `exportar_csv` | materializa a consulta em `dados/saida/<nome>.csv` |

   Duas camadas de proteção: a conexão abre com `PRAGMA query_only` (o SQLite
   recusa escrita) e o SQL passa por um filtro que aceita apenas **uma**
   instrução `SELECT`/`WITH` (sem `;`, `PRAGMA`, `ATTACH` etc.).

## 8. Como executar

> Todos os comandos rodam **na raiz do repositório** (onde este README está).
> O arquivo `.env` também fica na raiz.

### 8.1 Pré-requisitos

```bash
python -m venv .venv
.venv\Scripts\activate           # Windows (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
```

Copie os dados de entrada para `dados/entrada/` (`ovitrampas_2026.xlsx` ou
`.csv`) e, se for usar os destinos nuvem, copie o modelo de credenciais:

```powershell
copy .env.example .env           # preencher com as próprias credenciais (não versionar)
```

### 8.2 Pipeline completa (SQLite + camada analítica)

```bash
python main.py
```

Cria o schema, carrega as tabelas (incremental/idempotente), recalcula a
camada analítica e gera o relatório de limpeza no terminal.

### 8.3 Notebooks

```bash
jupyter notebook notebook/tratamento_dados_ovitrampas.ipynb
```

Execute com **Kernel → Restart & Run All**. Os outputs não são versionados (o
teste `test_notebook_has_no_saved_outputs` garante isso) — rode o notebook
para gerá-los. O notebook analítico (§7.3) precisa antes do CSV tratado:

```bash
python src/exportar_csv.py      # gera dados/saida/ovitrampas_limpo.csv
jupyter notebook "notebook/VIGIAEDL_reestruturado (1).ipynb"
```

Dois arquivos são **opcionais** e ficam em `dados/geograficos/`:

| Arquivo | Uso | Sem o arquivo |
|---|---|---|
| `coordenadas_bairros_recife.csv` (`bairro`, `latitude`, `longitude`) | mapa de pontos | apenas informa que o mapa está indisponível |
| `bairros.geojson` (limites oficiais) | mapa coroplético | apenas informa; nenhum polígono é simulado |

Nenhuma coordenada é inventada: bairros ausentes do arquivo são listados e
ficam de fora do mapa.

### 8.4 MongoDB Atlas (opcional)

Envia os dados **brutos** da origem para o **MongoDB Atlas** (nuvem, plano
gratuito M0). A carga lê `dados/entrada/ovitrampas_2026.csv` **sem aplicar
tratamento** — datas e números ficam como texto, sem limpeza e sem modelo
dimensional — e **não** precisa do SQLite. O tratamento é responsabilidade
do SQLite/Neon (§8.5).

**1. Instale as dependências** (uma vez):

```bash
pip install -r requirements.txt        # pymongo e python-dotenv já entram
```

**2. Crie o cluster e pegue a connection string:**

1. Conta em [cloud.mongodb.com](https://cloud.mongodb.com) → **Build a Database** →
   plano **M0 (Free)** → Create.
2. **Database Access** → crie um usuário de banco (nome e senha).
3. **Network Access** → libere seu IP (ou `0.0.0.0/0` só para testar).
4. **Connect → Connect your application** → copie a connection string.

**3. Configure o `.env`** (na raiz do repositório):

```
MONGODB_URI=mongodb+srv://USUARIO:SENHA@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority
```

> Troque `USUARIO`/`SENHA` pelos criados no passo 2. Senha com caractere
> especial precisa ser codificada na URL (ex.: `@` → `%40`). O `.env` é
> ignorado pelo Git e **nunca** deve ser versionado.

**4. Rode a carga:**

```bash
python src/carregar_mongodb.py
```

O script **substitui** a coleção `ovitrampas.monitoramento` (apaga os
documentos antigos e insere os **brutos**, com os valores exatamente como
no arquivo de origem — datas e números como texto; nomes de banco/coleta em
`src/config.py`) e imprime a contagem e uma amostra. É seguro rodar de novo:
o resultado é sempre o mesmo.

**5. Conferindo:** no Atlas, **Browse Collections → ovitrampas.monitoramento**
(~31.455 documentos), ou a penúltima linha do terminal:
`Inseridos: 31455 documentos.`

**Erros comuns**

| Mensagem | Causa / correção |
|---|---|
| `Variável MONGODB_URI não encontrada...` | `.env` em outra pasta ou sem a variável (confira o passo 3) |
| `Arquivo de entrada não encontrado: ...ovitrampas_2026.csv` | falta o CSV em `dados/entrada/` (converta do `.xlsx`; esta carga usa só o CSV) |
| `Authentication failed` | usuário/senha errados, ou senha com especial não codificado na URL |
| `IP not allowed` ou timeout na conexão | libere seu IP em **Network Access** |

### 8.5 Neon / Postgres (opcional)

Envia os **dados tratados** — as **7 tabelas do esquema estrela** — para um
Postgres gerenciado do [Neon](https://neon.tech), via SQLAlchemy + psycopg v3.
A carga parte do `banco/ovitrampas.db` gerado pelo pipeline.

**1. Pré-requisitos** (uma vez):

```bash
pip install -r requirements.txt
python main.py                      # gera banco/ovitrampas.db, se ainda não existir
```

**2. Crie o projeto e pegue a connection string:**

1. Conta em [console.neon.tech](https://console.neon.tech) → **New Project**.
2. Na tela do projeto, copie a **Connection string** (formato
   `postgresql://usuario:senha@ep-xxxx...neondb?sslmode=require`).

**3. Configure o `.env`** (o mesmo arquivo do MongoDB — pode conter as duas
variáveis):

```
DATABASE_URL=postgresql://USUARIO:SENHA@ep-xxxx.us-east-2.aws.neon.tech/neondb?sslmode=require
```

**4. Rode a carga:**

```bash
python carregar_neon.py
```

O que acontece, tudo em **uma única transação**:

- cria apenas as tabelas que ainda não existem (`CREATE TABLE IF NOT EXISTS`,
  com chaves primárias, estrangeiras e `UNIQUE`);
- insere somente registros **novos** (`ON CONFLICT DO NOTHING`, em lotes de
  1.000) — o que já existe no Neon é preservado;
- se qualquer etapa falhar, nada é gravado (rollback).

> A camada analítica (`agg_*`/`kpi_*`) fica só no SQLite; o Neon recebe o
> esquema estrela (7 tabelas).

**5. Conferindo:** no console do Neon → **SQL Editor**:

```sql
SELECT COUNT(*) FROM monitoramento_ovitrampa;   -- 31455
SELECT COUNT(*) FROM bairro;                    -- 86
```

**Erros comuns**

| Mensagem | Causa / correção |
|---|---|
| `Variável DATABASE_URL não encontrada no arquivo .env` | `.env` em outra pasta ou sem a variável (passo 3) |
| `DATABASE_URL deve usar o driver PostgreSQL` | URL fora do formato `postgres://`/`postgresql://` |
| `password authentication failed` | senha errada; confira também o `?sslmode=require` no fim da URL |
| `no such table: ...` ao rodar | faltou o `python main.py` do passo 1 (SQLite vazio) |

> A criação condicional do schema não altera tabelas antigas já existentes.
> Mudanças futuras de estrutura devem ser aplicadas por migrações explícitas.

> **Windows (Smart App Control):** o Windows 11 pode bloquear as extensões C
> (`*.pyd`) do SQLAlchemy com o erro `DLL load failed while importing
> _processors_cy / _row_cy`. Caso ocorra, remova os binários compilados para
> forçar o fallback em Python puro:
>
> ```powershell
> Get-ChildItem -Recurse .venv\Lib\site-packages\sqlalchemy -Include *.pyd | Remove-Item -Force
> ```

### 8.6 Servidor MCP

```bash
python servidor_mcp.py            # sobe o servidor (transporte stdio)
```

O servidor **não é um serviço web**: ele conversa com um cliente MCP pelo
stdio (por isso é iniciado automaticamente por clientes como OpenCode,
Claude Desktop ou Cursor a partir da configuração do próprio cliente — ver as
tools na [seção 7](#7-produtos-obtidos)). Teste de fogo: `status_fontes` deve
retornar o caminho do banco e `metricas_gerais` os totais (31.455 registros).

### 8.7 Testes

```bash
python -m unittest discover -s tests
```

**31 testes**, sem conectar em serviços externos: transformação, extração,
carga idempotente **e incremental**, chaves estáveis, configuração dos
destinos (**MongoDB com dado bruto, Neon com dado tratado**),
**camada analítica** e **servidor MCP**. Cobrem também a garantia de
que um segundo lote com chaves novas não desloca nem perde registros já
carregados, a reconciliação da camada analítica com o fato e o filtro de
somente-leitura do MCP — escrita, múltiplas instruções e `PRAGMA` precisam ser
recusados.

## 9. Modelo dimensional

```text
dim distrito_sanitario   (id_ds        : 8)
dim bairro               (id_bairro    : 86)      bairro → distrito
dim agente               (id_agente    : 678)
dim ovitrampa            (id_ovt       : 2.871)   ovitrampa → bairro
dim tecnico_laboratorio  (id_tecnico   : 11)
dim observacao           (codigo, descricao: 6)   F/E/R/D/REC-2025/REC-2026

fato monitoramento_ovitrampa (id_registro : 31.455)
  ano, ciclo, id_ovt, id_agente, id_tecnico, codigo_obs,
  bairro_area, qt, dt_coleta, dt_entrega_apoio, dt_entrega_lab,
  dt_leitura, dt_digitacao, dt_envio_ds, n_ovos

camada analítica (recalculada por inteiro a cada execução)
  agg_bairro_ciclo (924)  bairro × ano × ciclo: registros, ovitrampas,
                          leituras, sem_leitura, n_ovos total/médio/máx
  agg_agente       (678)  agente: registros, ovitrampas, leituras,
                          bairros distintos, n_ovos total/médio
  kpi_ciclo        (12)   ano × ciclo: registros, % com leitura,
                          n_ovos total/médio, dias coleta → leitura
```

`(id_ovt, ano, ciclo)` é único na fato; todas as chaves estrangeiras são
checadas antes do commit (`PRAGMA foreign_key_check` retorna vazio).

## 10. Qualidade dos dados — pontos conhecidos (não alterados)

O dado bruto tem padrões esperados de um registro operacional que **não são
"erros" a corrigir**, mas devem ser conhecidos:

- **993 registros sem técnico de laboratório** (`nm_tecnico_lab` vazio); **464
  deles** têm todo o bloco de datas em branco — armadilha prevista no ciclo sem
  visita registrada.
- **1.993 registros sem leitura** (`n_ovos` ausente): a armadilha não foi lida.
  `NULL` é diferente de zero e **não entra em médias nem somas**.
- **`n_ovos` até 4.420** (~507 valores acima de 1.000) — faixa geralmente acima
  do esperado para leitura de ovitrampa; sinalizado, não removido.
- **Datas fora de ordem** (383 com entrega ao laboratório posterior à leitura,
  17 com leitura posterior à digitação) — atrasos de fluxo real; mantidos.
- **538 registros sem matrícula** do agente (479 sem barra e sem matrícula + 59
  com `S/M`) — mantidos com `id_agente` válido.
- Datas e valores numéricos não vazios que não puderem ser convertidos são
  contabilizados no relatório; datas inválidas viram `NULL`, enquanto valores
  obrigatórios inválidos interrompem a carga.
- DS desconhecido, bairro associado a mais de um DS, ovitrampa associada a mais
  de um bairro ou chave duplicada interrompem a carga antes de gravar dados.
- `bairro → DS` é consistente e `(id_ovt, ano, ciclo)` não tem duplicatas.

## 11. Segurança do repositório

- **Nenhuma senha ou chave vai para o GitHub.** As credenciais do MongoDB e do
  Neon ficam **apenas** no `.env`, que está no `.gitignore` e é ignorado pelo
  Git desde o primeiro commit.
- O repositório publica apenas o **modelo** `.env.example`, com variáveis
  vazias e valores de exemplo (`cluster.xxxxx`) — nunca reais.
- O servidor MCP **não expõe credenciais**: a tool `status_fontes` informa
  apenas se a variável está configurada (presença), nunca o valor.
- Se uma credencial for acidentalmente versionada, **rotacione-a
  imediatamente** no provedor (senha/URL nova) — apagar o arquivo do histórico
  depois do push não basta.
- Os dados de entrada/saída (`dados/entrada`, `dados/saida`, `banco/*.db`)
  também são ignorados por poderem conter dados operacionais e identificáveis.
