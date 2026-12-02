"""Camada analítica: agrega o fato em tabelas derivadas (``agg_*`` e ``kpi_*``).

A fonte é o próprio SQLite do projeto (esquema estrela criado por
``database.py``). A cada execução o conjunto é **recalculado por inteiro**
(replace): as tabelas analíticas são recriadas e regravadas dentro de uma
única transação, o que torna a etapa idempotente e sempre coerente com o
fato atual. Antes de gravar, os agregados são **validados** contra o fato
(contagens e totais de ovos precisam bater) — se algo divergir, nada é
escrito.

Uso avulso (também executado ao final de ``python main.py``):

    python src/ingestao.py
"""

import pandas as pd

if __package__:
    from .database import BancoSQLite
    from .load import registros_para_insert
else:
    from src.database import BancoSQLite
    from src.load import registros_para_insert

FATO = "monitoramento_ovitrampa"

TABELAS_ANALITICAS = ("agg_bairro_ciclo", "agg_agente", "kpi_ciclo")

# Grão (chave primária) de cada tabela analítica — validado antes da carga.
GRAOS = {
    "agg_bairro_ciclo": ["id_bairro", "ano", "ciclo"],
    "agg_agente": ["id_agente"],
    "kpi_ciclo": ["ano", "ciclo"],
}

DDL_ANALITICO = """
CREATE TABLE IF NOT EXISTS agg_bairro_ciclo (
    id_bairro      INTEGER NOT NULL REFERENCES bairro (id_bairro),
    ano            INTEGER NOT NULL,
    ciclo          INTEGER NOT NULL,
    registros      INTEGER NOT NULL,
    ovitrampas     INTEGER NOT NULL,
    leituras       INTEGER NOT NULL,
    sem_leitura    INTEGER NOT NULL,
    n_ovos_total   INTEGER,
    n_ovos_medio   REAL,
    n_ovos_max     INTEGER,
    PRIMARY KEY (id_bairro, ano, ciclo)
);

CREATE TABLE IF NOT EXISTS agg_agente (
    id_agente      INTEGER NOT NULL REFERENCES agente (id_agente),
    registros      INTEGER NOT NULL,
    ovitrampas     INTEGER NOT NULL,
    leituras       INTEGER NOT NULL,
    bairros        INTEGER NOT NULL,
    n_ovos_total   INTEGER,
    n_ovos_medio   REAL,
    PRIMARY KEY (id_agente)
);

CREATE TABLE IF NOT EXISTS kpi_ciclo (
    ano                INTEGER NOT NULL,
    ciclo              INTEGER NOT NULL,
    registros          INTEGER NOT NULL,
    ovitrampas         INTEGER NOT NULL,
    leituras           INTEGER NOT NULL,
    sem_leitura        INTEGER NOT NULL,
    pct_com_leitura    REAL NOT NULL,
    n_ovos_total       INTEGER,
    n_ovos_medio       REAL,
    dias_coleta_leitura REAL,
    PRIMARY KEY (ano, ciclo)
);
"""

# Agregações sobre o fato (a chave natural do bairro vem da ovitrampa).
CONSULTAS = {
    "agg_bairro_ciclo": """
SELECT o.id_bairro,
       m.ano,
       m.ciclo,
       COUNT(*)                                   AS registros,
       COUNT(DISTINCT m.id_ovt)                   AS ovitrampas,
       COUNT(m.n_ovos)                            AS leituras,
       COUNT(*) - COUNT(m.n_ovos)                 AS sem_leitura,
       SUM(m.n_ovos)                              AS n_ovos_total,
       ROUND(AVG(m.n_ovos), 2)                    AS n_ovos_medio,
       MAX(m.n_ovos)                              AS n_ovos_max
FROM monitoramento_ovitrampa m
JOIN ovitrampa o ON o.id_ovt = m.id_ovt
GROUP BY o.id_bairro, m.ano, m.ciclo
ORDER BY o.id_bairro, m.ano, m.ciclo
""",
    "agg_agente": """
SELECT m.id_agente,
       COUNT(*)                                   AS registros,
       COUNT(DISTINCT m.id_ovt)                   AS ovitrampas,
       COUNT(m.n_ovos)                            AS leituras,
       COUNT(DISTINCT o.id_bairro)                AS bairros,
       SUM(m.n_ovos)                              AS n_ovos_total,
       ROUND(AVG(m.n_ovos), 2)                    AS n_ovos_medio
FROM monitoramento_ovitrampa m
JOIN ovitrampa o ON o.id_ovt = m.id_ovt
WHERE m.id_agente IS NOT NULL
GROUP BY m.id_agente
ORDER BY m.id_agente
""",
    "kpi_ciclo": """
SELECT m.ano,
       m.ciclo,
       COUNT(*)                                   AS registros,
       COUNT(DISTINCT m.id_ovt)                   AS ovitrampas,
       COUNT(m.n_ovos)                            AS leituras,
       COUNT(*) - COUNT(m.n_ovos)                 AS sem_leitura,
       ROUND(100.0 * COUNT(m.n_ovos) / COUNT(*), 1) AS pct_com_leitura,
       SUM(m.n_ovos)                              AS n_ovos_total,
       ROUND(AVG(m.n_ovos), 2)                    AS n_ovos_medio,
       ROUND(AVG(CASE
                   WHEN m.dt_leitura IS NOT NULL AND m.dt_coleta IS NOT NULL
                   THEN julianday(m.dt_leitura) - julianday(m.dt_coleta)
                 END), 1)                         AS dias_coleta_leitura
FROM monitoramento_ovitrampa m
GROUP BY m.ano, m.ciclo
ORDER BY m.ano, m.ciclo
""",
}


class IngestorAnalitico:
    """Recalcula e carrega as tabelas analíticas a partir do fato do SQLite."""

    def __init__(self, banco: BancoSQLite | None = None):
        self.banco = banco or BancoSQLite()

    # ------------------------------------------------------------------ fonte

    def _tabela_existe(self, nome: str) -> bool:
        return bool(
            self.banco.consultar(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (nome,),
            )
        )

    def _validar_fonte(self) -> int:
        """Confere se o banco existe e tem dados; retorna o total do fato."""
        if not self._tabela_existe(FATO):
            raise ValueError(
                "Banco sem o esquema do pipeline — execute `python main.py` "
                "antes da ingestão da camada analítica."
            )
        (total,) = self.banco.consultar(f"SELECT COUNT(*) FROM {FATO}")[0]
        if total == 0:
            raise ValueError(
                "Banco sem registros em `monitoramento_ovitrampa` — execute "
                "`python main.py` antes da ingestão da camada analítica."
            )
        return int(total)

    # ------------------------------------------------------------- cálculo

    def _calcular(self) -> dict[str, pd.DataFrame]:
        return {
            nome: pd.read_sql_query(sql, self.banco.conexao)
            for nome, sql in CONSULTAS.items()
        }

    # -------------------------------------------------------------- validação

    def _validar_agregados(self, agregados: dict[str, pd.DataFrame], total: int) -> None:
        """Confere grão único e reconciliação dos agregados com o fato."""
        for nome, df in agregados.items():
            duplicados = df.duplicated(subset=GRAOS[nome]).sum()
            if duplicados:
                raise RuntimeError(
                    f"{nome}: {duplicados} linhas com o grão {GRAOS[nome]} duplicado."
                )

        fato = self.banco.consultar(
            f"SELECT COUNT(*), COUNT(id_agente), COUNT(n_ovos), COALESCE(SUM(n_ovos), 0) "
            f"FROM {FATO}"
        )[0]
        total_fato, com_agente, leituras_fato, ovos_fato = fato

        bairro = agregados["agg_bairro_ciclo"]
        agente = agregados["agg_agente"]
        kpi = agregados["kpi_ciclo"]

        checagens = [
            ("agg_bairro_ciclo.registros", int(bairro["registros"].sum()), total_fato),
            ("kpi_ciclo.registros", int(kpi["registros"].sum()), total_fato),
            ("agg_agente.registros", int(agente["registros"].sum()), com_agente),
            ("agg_bairro_ciclo.leituras", int(bairro["leituras"].sum()), leituras_fato),
            ("kpi_ciclo.leituras", int(kpi["leituras"].sum()), leituras_fato),
        ]
        for rotulo, obtido, esperado in checagens:
            if obtido != esperado:
                raise RuntimeError(
                    f"Reconciliação falhou: {rotulo} = {obtido}, esperado {esperado}."
                )

        ovos_agregados = float(bairro["n_ovos_total"].sum(skipna=True))
        if abs(ovos_agregados - float(ovos_fato)) > 1e-6:
            raise RuntimeError(
                f"Reconciliação falhou: n_ovos em agg_bairro_ciclo = "
                f"{ovos_agregados}, esperado {ovos_fato}."
            )

    # ---------------------------------------------------------------- carga

    def _carregar(self, agregados: dict[str, pd.DataFrame]) -> dict[str, int]:
        conexao = self.banco.conectar()
        if conexao.in_transaction:
            raise RuntimeError(
                "Não é possível carregar a camada analítica dentro de outra transação."
            )
        conexao.execute("BEGIN")
        try:
            for comando in DDL_ANALITICO.split(";"):
                if comando.strip():
                    conexao.execute(comando)
            for nome in TABELAS_ANALITICAS:
                # replace: o que mudou no fato é recalculado por inteiro
                conexao.execute(f"DELETE FROM {nome}")
            for nome in TABELAS_ANALITICAS:
                df = agregados[nome]
                colunas = ", ".join(df.columns)
                marcadores = ", ".join("?" * len(df.columns))
                conexao.executemany(
                    f"INSERT INTO {nome} ({colunas}) VALUES ({marcadores})",
                    registros_para_insert(df),
                )
            violacoes = self.banco.consultar("PRAGMA foreign_key_check")
            if violacoes:
                raise RuntimeError(f"Violação de chave estrangeira: {violacoes[:5]}")
            conexao.commit()
        except Exception:
            conexao.rollback()
            raise
        return {nome: len(agregados[nome]) for nome in TABELAS_ANALITICAS}

    # ------------------------------------------------------------- execução

    def executar(self) -> dict[str, int]:
        """Valida a fonte, recalcula os agregados e grava as tabelas analíticas.

        Retorna a contagem de linhas de cada tabela carregada.
        """
        total = self._validar_fonte()
        agregados = self._calcular()
        self._validar_agregados(agregados, total)
        return self._carregar(agregados)


def main() -> None:
    banco = BancoSQLite()
    try:
        contagens = IngestorAnalitico(banco).executar()
        print("=== Camada analítica (recalculada) ===")
        for nome, quantidade in contagens.items():
            print(f"{nome:<22} {quantidade:>6}")
        print(f"\nBanco atualizado em: {banco.caminho}")
    finally:
        banco.fechar()


if __name__ == "__main__":
    main()
