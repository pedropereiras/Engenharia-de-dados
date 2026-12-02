"""Testes da camada analítica (src/ingestao.py) e do servidor MCP.

Os testes do MCP chamam as tools como funções comuns (o decorator do
``MCPServer`` devolve a própria função), apontando ``Config.DB_PATH`` para um
banco temporário.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))

from src.config import Config
from src.database import BancoSQLite
from src.ingestao import TABELAS_ANALITICAS, IngestorAnalitico
from src.load import Carregador
from src.transform import Transformador

import servidor_mcp

try:
    from tests.test_data_pipeline import dataframe_de_teste
except ImportError:  # execução como pacote: python -m unittest tests.test_...
    from tests.test_data_pipeline import dataframe_de_teste


def lote_de_teste():
    """Três registros: 2 leitidos (10 e 30 ovos) e 1 sem leitura, em 2 bairros,
    2 agentes e 2 ciclos."""
    base = dataframe_de_teste()
    segundo = base.iloc[0].copy()
    segundo["id_ovt"] = "OVT-2"
    segundo["ciclo"] = 2
    segundo["n_ovos"] = "30"
    segundo["dt_leitura"] = "2026-01-20"
    terceiro = base.iloc[0].copy()
    terceiro["id_ovt"] = "OVT-3"
    terceiro["bairro"] = "Bairro B"
    terceiro["agente_matricula"] = "Outro Agente/55.555-5"
    terceiro["n_ovos"] = None
    import pandas as pd

    return pd.concat([base, segundo.to_frame().T, terceiro.to_frame().T],
                     ignore_index=True)


def banco_com_dados(caminho: Path) -> BancoSQLite:
    banco = BancoSQLite(caminho)
    banco.criar_esquema()
    Carregador(banco).carregar(Transformador(lote_de_teste()).executar())
    banco.conexao.commit()
    return banco


class IngestaoAnaliticaTests(unittest.TestCase):
    def test_analytic_layer_reconciles_with_fact(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = banco_com_dados(Path(temp_dir) / "test.db")

            contagens = IngestorAnalitico(banco).executar()

            self.assertEqual(contagens, {
                "agg_bairro_ciclo": 3,   # (A,1), (A,2), (B,1)
                "agg_agente": 2,         # Agente Teste e Outro Agente
                "kpi_ciclo": 2,          # (2026,1) e (2026,2)
            })
            self.assertEqual(
                banco.consultar(
                    "SELECT COALESCE(SUM(registros), 0) FROM agg_bairro_ciclo"
                ),
                [(3,)],
            )
            self.assertEqual(
                banco.consultar("SELECT COALESCE(SUM(n_ovos_total), 0) FROM agg_bairro_ciclo"),
                [(40,)],
            )
            self.assertEqual(
                banco.consultar("SELECT sem_leitura FROM kpi_ciclo WHERE ciclo = 1"),
                [(1,)],
            )
            self.assertEqual(
                banco.consultar("SELECT pct_com_leitura FROM kpi_ciclo WHERE ciclo = 1"),
                [(50.0,)],
            )
            self.assertEqual(banco.consultar("PRAGMA foreign_key_check"), [])
            banco.fechar()

    def test_ingestion_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = banco_com_dados(Path(temp_dir) / "test.db")
            ingestor = IngestorAnalitico(banco)

            primeira = ingestor.executar()
            segunda = ingestor.executar()

            self.assertEqual(primeira, segunda)
            for tabela in TABELAS_ANALITICAS:
                (linhas,) = banco.consultar(f"SELECT COUNT(*) FROM {tabela}")[0]
                self.assertEqual(linhas, primeira[tabela])
            self.assertEqual(banco.consultar("PRAGMA foreign_key_check"), [])
            banco.fechar()

    def test_ingestion_rejects_empty_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = BancoSQLite(Path(temp_dir) / "test.db")
            banco.criar_esquema()

            with self.assertRaisesRegex(ValueError, "python main.py"):
                IngestorAnalitico(banco).executar()

            banco.fechar()

    def test_ingestion_refreshes_when_fact_grows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = banco_com_dados(Path(temp_dir) / "test.db")
            ingestor = IngestorAnalitico(banco)
            ingestor.executar()

            extra = dataframe_de_teste()
            extra.loc[0, "id_ovt"] = "OVT-9"
            extra.loc[0, "ciclo"] = 3
            import pandas as pd

            Carregador(banco).carregar(
                Transformador(pd.concat([extra], ignore_index=True)).executar()
            )
            banco.conexao.commit()

            contagens = ingestor.executar()

            self.assertEqual(
                banco.consultar("SELECT COALESCE(SUM(registros), 0) FROM kpi_ciclo"),
                [(4,)],
            )
            self.assertEqual(
                banco.consultar("SELECT COUNT(*) FROM kpi_ciclo WHERE ciclo = 3"),
                [(1,)],
            )
            self.assertEqual(contagens["kpi_ciclo"], 3)  # (2026,1), (2026,2), (2026,3)
            banco.fechar()


class ServidorMCPTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        caminho = Path(self.temp_dir.name) / "test.db"
        banco = banco_com_dados(caminho)
        IngestorAnalitico(banco).executar()
        banco.fechar()

        self.db_path = patch.object(Config, "DB_PATH", caminho)
        self.saida_dir = patch.object(Config, "SAIDA_DIR", Path(self.temp_dir.name) / "saida")
        self.db_path.start()
        self.saida_dir.start()
        self.addCleanup(self.db_path.stop)
        self.addCleanup(self.saida_dir.stop)

    def test_read_only_guard_rejects_writes(self):
        with self.assertRaisesRegex(ValueError, "SELECT ou WITH"):
            servidor_mcp.consultar_sql("DELETE FROM monitoramento_ovitrampa")
        with self.assertRaisesRegex(ValueError, "única instrução"):
            servidor_mcp.consultar_sql("SELECT 1; SELECT 2")
        with self.assertRaisesRegex(ValueError, "SELECT ou WITH"):
            servidor_mcp.consultar_sql("PRAGMA table_info(bairro)")
        with self.assertRaisesRegex(ValueError, "SQL vazio"):
            servidor_mcp.consultar_sql("   ")
        # construção proibida mesmo começando com WITH
        with self.assertRaisesRegex(ValueError, "não permitida"):
            servidor_mcp.consultar_sql(
                "WITH x AS (SELECT 1) ATTACH DATABASE 'outro.db' AS outro"
            )

    def test_consultar_sql_returns_columns_and_rows(self):
        resposta = servidor_mcp.consultar_sql(
            "SELECT ano, ciclo FROM monitoramento_ovitrampa ORDER BY id_registro"
        )

        self.assertEqual(resposta["colunas"], ["ano", "ciclo"])
        self.assertEqual(resposta["linhas"], [[2026, 1], [2026, 2], [2026, 1]])
        self.assertEqual(resposta["linhas_retornadas"], 3)
        self.assertFalse(resposta["truncado"])

    def test_consultar_sql_honors_limit(self):
        resposta = servidor_mcp.consultar_sql(
            "SELECT id_registro FROM monitoramento_ovitrampa", limite=2
        )

        self.assertEqual(resposta["linhas_retornadas"], 2)
        self.assertTrue(resposta["truncado"])
        with self.assertRaisesRegex(ValueError, "limite"):
            servidor_mcp.consultar_sql("SELECT 1", limite=0)

    def test_listar_tabelas_classifies_analytic_tables(self):
        tabelas = {item["tabela"]: item for item in servidor_mcp.listar_tabelas()}

        self.assertEqual(tabelas["monitoramento_ovitrampa"]["papel"], "fato")
        self.assertEqual(tabelas["bairro"]["papel"], "dimensão")
        self.assertEqual(tabelas["agg_bairro_ciclo"]["papel"], "camada analítica")
        self.assertEqual(tabelas["kpi_ciclo"]["linhas"], 2)

    def test_esquema_tabela_reports_columns_and_rejects_unknown(self):
        esquema = servidor_mcp.esquema_tabela("monitoramento_ovitrampa")
        nomes = [coluna["nome"] for coluna in esquema["colunas"]]

        self.assertIn("id_registro", nomes)
        self.assertIn("n_ovos", nomes)
        self.assertIn(
            "ovitrampa",
            [ref["tabela_referenciada"] for ref in esquema["referencias"]],
        )

        with self.assertRaisesRegex(ValueError, "inexistente"):
            servidor_mcp.esquema_tabela("tabela_que_nao_existe")

    def test_metricas_gerais_matches_fact(self):
        metricas = servidor_mcp.metricas_gerais()

        self.assertEqual(metricas["registros"], 3)
        self.assertEqual(metricas["bairros"], 2)
        self.assertEqual(metricas["ciclos"], 2)
        self.assertEqual(metricas["leituras"], 2)
        self.assertEqual(metricas["n_ovos_total"], 40)

    def test_exportar_csv_writes_semicolon_file(self):
        resposta = servidor_mcp.exportar_csv(
            "SELECT ano, ciclo FROM kpi_ciclo ORDER BY ciclo", "ciclos.csv"
        )

        caminho = Path(resposta["arquivo"])
        self.assertTrue(caminho.exists())
        self.assertEqual(resposta["linhas"], 2)
        conteudo = caminho.read_text(encoding="utf-8-sig")
        self.assertEqual(conteudo.splitlines()[0], "ano;ciclo")

        with self.assertRaisesRegex(ValueError, "nome de arquivo"):
            servidor_mcp.exportar_csv("SELECT 1", "../fora.csv")

    def test_status_fontes_reports_presence_without_values(self):
        status = servidor_mcp.status_fontes()

        self.assertTrue(status["banco_sqlite"]["existe"])
        self.assertEqual(status["banco_sqlite"]["registros"], 3)
        self.assertIn(status["credenciais"]["MONGODB_URI"], ("configurada", "ausente"))
        self.assertNotIn("mongodb+srv", str(status))


if __name__ == "__main__":
    unittest.main()
