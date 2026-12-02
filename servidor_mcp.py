"""Servidor MCP que expõe o banco de dados do projeto como tools de leitura.

Qualquer cliente MCP (transporte stdio) pode se conectar executando:

    python servidor_mcp.py     # transporte stdio

Todas as tools são somente leitura:

- a conexão é aberta com ``PRAGMA query_only`` (o SQLite recusa escrita);
- o SQL passa por um filtro que aceita apenas uma instrução ``SELECT``/``WITH``,
  sem ponto e vírgula e sem ``PRAGMA``/``ATTACH``/``DETACH``/``VACUUM``.

Os caminhos são resolvidos a partir de ``src/config.py`` (``__file__``), então o
servidor funciona com qualquer diretório de trabalho.
"""

import csv
import os
import re
import sys
from pathlib import Path
from typing import Any

# o script pode ser iniciado de qualquer diretório de trabalho
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer

from src.config import Config
from src.database import BancoSQLite

FATO = "monitoramento_ovitrampa"
MAX_LINHAS = 1000
MAX_EXPORTACAO = 100_000

# construções que não são escrita, mas também não devem passar pelo filtro
_PROIBIDAS = re.compile(r"\b(PRAGMA|ATTACH|DETACH|VACUUM)\b", re.IGNORECASE)

mcp = MCPServer(
    name="ovitrampas",
    description="Banco de dados do monitoramento de ovitrampas do Recife",
    instructions=(
        "Somente leitura. Use listar_tabelas e esquema_tabela para entender o "
        "modelo (esquema estrela + camada analítica), metricas_* para agregados "
        "prontos, consultar_sql para consultas SELECT/WITH livres e "
        "exportar_csv para materializar uma consulta em dados/saida/. Se o "
        "banco ainda não existir, oriente rodar: python main.py"
    ),
    version="1.0.0",
)


# --------------------------------------------------------------- utilitários

def _sql_somente_leitura(sql: str) -> str:
    """Valida uma instrução de leitura e devolve o SQL normalizado."""
    texto = (sql or "").strip()
    if not texto:
        raise ValueError("SQL vazio.")
    if ";" in texto:
        raise ValueError("Envie uma única instrução, sem ponto e vírgula.")
    if texto.split(None, 1)[0].upper() not in ("SELECT", "WITH"):
        raise ValueError("Apenas consultas SELECT ou WITH são permitidas.")
    if _PROIBIDAS.search(texto):
        raise ValueError("Construção não permitida (PRAGMA/ATTACH/DETACH/VACUUM).")
    return texto


def _validar_limite(limite: int) -> int:
    if not 1 <= limite <= MAX_LINHAS:
        raise ValueError(f"limite deve estar entre 1 e {MAX_LINHAS}.")
    return limite


def _banco_leitura(exigir_fato: bool = True) -> BancoSQLite:
    """Conexão aberta em modo ``query_only`` (qualquer escrita é recusada)."""
    if not Config.DB_PATH.exists():
        raise ValueError(
            "Banco inexistente (banco/ovitrampas.db) — execute "
            "`python main.py` para gerá-lo."
        )
    banco = BancoSQLite(Config.DB_PATH)
    banco.conectar()
    if exigir_fato and not banco.consultar(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (FATO,)
    ):
        banco.fechar()
        raise ValueError(
            "Banco sem o esquema do pipeline — execute "
            "`python main.py` para gerá-lo."
        )
    banco.conexao.execute("PRAGMA query_only = ON")
    return banco


def _credencial_configurada(chave: str) -> str:
    """Presença da variável no .env ou no ambiente — o valor nunca é retornado."""
    env = Config.ROOT_DIR / ".env"
    if env.exists():
        for linha in env.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" not in linha:
                continue
            nome, valor = linha.split("=", 1)
            if nome.strip() == chave and valor.strip():
                return "configurada"
    return "configurada" if os.getenv(chave) else "ausente"


def _consulta(banco: BancoSQLite, sql: str, colunas: tuple[str, ...]) -> list[dict[str, Any]]:
    linhas = banco.consultar(sql)
    return [dict(zip(colunas, linha)) for linha in linhas]


# --------------------------------------------------------------------- tools

@mcp.tool()
def listar_tabelas() -> list[dict[str, Any]]:
    """Lista as tabelas do banco com a quantidade de linhas e o papel
    (dimensão, fato ou camada analítica)."""
    banco = _banco_leitura(exigir_fato=False)
    try:
        nomes = [
            linha[0]
            for linha in banco.consultar(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        resultado = []
        for nome in nomes:
            seguro = nome.replace('"', '""')
            (quantidade,) = banco.consultar(f'SELECT COUNT(*) FROM "{seguro}"')[0]
            if nome.startswith(("agg_", "kpi_")):
                papel = "camada analítica"
            elif nome == FATO:
                papel = "fato"
            else:
                papel = "dimensão"
            resultado.append({"tabela": nome, "linhas": quantidade, "papel": papel})
        return resultado
    finally:
        banco.fechar()


@mcp.tool()
def esquema_tabela(tabela: str) -> dict[str, Any]:
    """Devolve colunas, tipos, obrigatoriedade, chaves e referências de uma tabela.

    Args:
        tabela: nome exato da tabela (use listar_tabelas para descobrir).
    """
    nome = tabela.strip()
    banco = _banco_leitura(exigir_fato=False)
    try:
        if not banco.consultar(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (nome,)
        ):
            raise ValueError(f"Tabela inexistente: {tabela!r}. Use listar_tabelas.")
        seguro = nome.replace('"', '""')
        colunas = banco.consultar(f'PRAGMA table_info("{seguro}")')
        referencias = banco.consultar(f'PRAGMA foreign_key_list("{seguro}")')
    finally:
        banco.fechar()
    return {
        "tabela": nome,
        "colunas": [
            {
                "nome": col[1],
                "tipo": col[2],
                "obrigatoria": bool(col[3]),
                "padrao": col[4],
                "pk": bool(col[5]),
            }
            for col in colunas
        ],
        "referencias": [
            {
                "coluna": ref[3],
                "tabela_referenciada": ref[2],
                "coluna_referenciada": ref[4],
            }
            for ref in referencias
        ],
    }


@mcp.tool()
def consultar_sql(sql: str, limite: int = 100) -> dict[str, Any]:
    """Executa uma consulta SELECT no banco e devolve colunas e linhas.

    Args:
        sql: instrução SELECT ou WITH (uma única instrução, sem ponto e vírgula).
        limite: máximo de linhas retornadas (1 a 1000; padrão 100).
    """
    texto = _sql_somente_leitura(sql)
    _validar_limite(limite)
    banco = _banco_leitura()
    try:
        cursor = banco.conexao.execute(texto)
        colunas = [desc[0] for desc in cursor.description or []]
        linhas = cursor.fetchmany(limite)
        truncado = cursor.fetchone() is not None
        cursor.close()
    finally:
        banco.fechar()
    return {
        "colunas": colunas,
        "linhas": [list(linha) for linha in linhas],
        "linhas_retornadas": len(linhas),
        "truncado": truncado,
    }


@mcp.tool()
def metricas_gerais() -> dict[str, Any]:
    """Indicadores gerais: registros, ovitrampas, bairros, agentes, ciclos,
    leituras, totais de ovos e período coberto."""
    banco = _banco_leitura()
    try:
        geral = banco.consultar(
            f"SELECT COUNT(*), COUNT(DISTINCT id_ovt), COUNT(n_ovos), "
            f"SUM(n_ovos), ROUND(AVG(n_ovos), 2), MIN(dt_coleta), MAX(dt_leitura) "
            f"FROM {FATO}"
        )[0]
        dimensoes = banco.consultar(
            "SELECT (SELECT COUNT(*) FROM bairro), "
            "(SELECT COUNT(*) FROM agente), "
            "(SELECT COUNT(*) FROM ovitrampa)"
        )[0]
        (ciclos,) = banco.consultar(
            f"SELECT COUNT(*) FROM (SELECT DISTINCT ano, ciclo FROM {FATO})"
        )[0]
    finally:
        banco.fechar()

    registros, ovitrampas, leituras, total_ovos, media, primeira, ultima = geral
    bairros, agentes, _ovts = dimensoes
    return {
        "registros": registros,
        "ovitrampas": ovitrampas,
        "bairros": bairros,
        "agentes": agentes,
        "ciclos": ciclos,
        "leituras": leituras,
        "sem_leitura": registros - leituras,
        "pct_com_leitura": round(100.0 * leituras / registros, 1) if registros else None,
        "n_ovos_total": total_ovos,
        "n_ovos_medio": media,
        "primeira_coleta": primeira,
        "ultima_leitura": ultima,
    }


@mcp.tool()
def metricas_por_bairro(limite: int = 20) -> list[dict[str, Any]]:
    """Agregados por bairro (registros, ovitrampas, leituras e ovos), do maior
    total de ovos para o menor.

    Args:
        limite: quantidade de bairros retornados (1 a 1000; padrão 20).
    """
    _validar_limite(limite)
    banco = _banco_leitura()
    try:
        return _consulta(
            banco,
            "SELECT b.nome AS bairro, d.descricao AS distrito, "
            "COUNT(*) AS registros, COUNT(DISTINCT m.id_ovt) AS ovitrampas, "
            "COUNT(m.n_ovos) AS leituras, SUM(m.n_ovos) AS n_ovos_total, "
            "ROUND(AVG(m.n_ovos), 2) AS n_ovos_medio "
            f"FROM {FATO} m "
            "JOIN ovitrampa o ON o.id_ovt = m.id_ovt "
            "JOIN bairro b ON b.id_bairro = o.id_bairro "
            "JOIN distrito_sanitario d ON d.id_ds = b.id_ds "
            "GROUP BY b.id_bairro "
            "ORDER BY n_ovos_total DESC NULLS LAST, b.nome "
            f"LIMIT {limite}",
            ("bairro", "distrito", "registros", "ovitrampas", "leituras",
             "n_ovos_total", "n_ovos_medio"),
        )
    finally:
        banco.fechar()


@mcp.tool()
def metricas_por_ciclo() -> list[dict[str, Any]]:
    """Evolução por (ano, ciclo): registros, leituras, % com leitura, total e
    média de ovos e tempo médio de coleta até a leitura (dias)."""
    banco = _banco_leitura()
    try:
        return _consulta(
            banco,
            "SELECT ano, ciclo, COUNT(*) AS registros, "
            "COUNT(DISTINCT id_ovt) AS ovitrampas, COUNT(n_ovos) AS leituras, "
            "ROUND(100.0 * COUNT(n_ovos) / COUNT(*), 1) AS pct_com_leitura, "
            "SUM(n_ovos) AS n_ovos_total, ROUND(AVG(n_ovos), 2) AS n_ovos_medio, "
            "ROUND(AVG(CASE WHEN dt_leitura IS NOT NULL AND dt_coleta IS NOT NULL "
            "THEN julianday(dt_leitura) - julianday(dt_coleta) END), 1) "
            "AS dias_coleta_leitura "
            f"FROM {FATO} GROUP BY ano, ciclo ORDER BY ano, ciclo",
            ("ano", "ciclo", "registros", "ovitrampas", "leituras",
             "pct_com_leitura", "n_ovos_total", "n_ovos_medio",
             "dias_coleta_leitura"),
        )
    finally:
        banco.fechar()


@mcp.tool()
def metricas_por_agente(limite: int = 20) -> list[dict[str, Any]]:
    """Agregados por agente (registros, ovitrampas, leituras, bairros e ovos),
    do maior total de ovos para o menor. Registros sem agente ficam de fora.

    Args:
        limite: quantidade de agentes retornados (1 a 1000; padrão 20).
    """
    _validar_limite(limite)
    banco = _banco_leitura()
    try:
        return _consulta(
            banco,
            "SELECT a.nome AS agente, a.matricula, COUNT(*) AS registros, "
            "COUNT(DISTINCT m.id_ovt) AS ovitrampas, COUNT(m.n_ovos) AS leituras, "
            "COUNT(DISTINCT o.id_bairro) AS bairros, SUM(m.n_ovos) AS n_ovos_total, "
            "ROUND(AVG(m.n_ovos), 2) AS n_ovos_medio "
            f"FROM {FATO} m "
            "JOIN agente a ON a.id_agente = m.id_agente "
            "JOIN ovitrampa o ON o.id_ovt = m.id_ovt "
            "GROUP BY m.id_agente "
            "ORDER BY n_ovos_total DESC NULLS LAST, a.nome "
            f"LIMIT {limite}",
            ("agente", "matricula", "registros", "ovitrampas", "leituras",
             "bairros", "n_ovos_total", "n_ovos_medio"),
        )
    finally:
        banco.fechar()


@mcp.tool()
def exportar_csv(sql: str, arquivo: str = "consulta.csv") -> dict[str, Any]:
    """Executa um SELECT e grava o resultado em dados/saida/<arquivo> (CSV com
    ponto e vírgula, UTF-8 com BOM, como o resto do projeto).

    Args:
        sql: instrução SELECT ou WITH (uma única instrução, sem ponto e vírgula).
        arquivo: apenas o nome do arquivo .csv, sem pastas (padrão consulta.csv).
    """
    texto = _sql_somente_leitura(sql)
    nome = Path(arquivo).name
    if nome != arquivo or not nome.lower().endswith(".csv") or not nome:
        raise ValueError("Informe apenas um nome de arquivo .csv (sem pastas).")

    banco = _banco_leitura()
    try:
        cursor = banco.conexao.execute(texto)
        colunas = [desc[0] for desc in cursor.description or []]
        linhas = cursor.fetchmany(MAX_EXPORTACAO + 1)
        cursor.close()
    finally:
        banco.fechar()

    truncado = len(linhas) > MAX_EXPORTACAO
    linhas = linhas[:MAX_EXPORTACAO]
    destino = Config.SAIDA_DIR / nome
    destino.parent.mkdir(parents=True, exist_ok=True)
    with open(destino, "w", newline="", encoding="utf-8-sig") as arquivo_csv:
        escritor = csv.writer(arquivo_csv, delimiter=";")
        escritor.writerow(colunas)
        escritor.writerows(linhas)

    return {
        "arquivo": str(destino),
        "linhas": len(linhas),
        "colunas": colunas,
        "truncado": truncado,
    }


@mcp.tool()
def status_fontes() -> dict[str, Any]:
    """Situação das fontes do projeto: SQLite, CSV tratado e credenciais
    configuradas (apenas a presença — os valores nunca são retornados)."""
    db = Config.DB_PATH
    info: dict[str, Any] = {
        "banco_sqlite": {
            "caminho": str(db),
            "existe": db.exists(),
            "tamanho_bytes": db.stat().st_size if db.exists() else 0,
            "tabelas": 0,
            "registros": 0,
        },
        "csv_tratado": {
            "caminho": str(Config.SAIDA_CSV),
            "existe": Config.SAIDA_CSV.exists(),
        },
        "credenciais": {
            "MONGODB_URI": _credencial_configurada("MONGODB_URI"),
            "DATABASE_URL": _credencial_configurada("DATABASE_URL"),
        },
    }
    if db.exists():
        banco = BancoSQLite(db)
        banco.conectar()
        try:
            info["banco_sqlite"]["tabelas"] = banco.consultar(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            )[0][0]
            if banco.consultar(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (FATO,),
            ):
                info["banco_sqlite"]["registros"] = banco.consultar(
                    f"SELECT COUNT(*) FROM {FATO}"
                )[0][0]
        finally:
            banco.fechar()
    return info


if __name__ == "__main__":
    mcp.run(transport="stdio")
