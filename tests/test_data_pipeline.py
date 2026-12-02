import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))

from src.config import Config
from src.database import BancoSQLite
from src.extract import COLUNAS_ORIGEM, Extrator
from src.load import Carregador
from src.load_neon import _url_psycopg
from src.transform import Transformador


def dataframe_de_teste() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "ano": 2026,
                "ciclo": 1,
                "ds": "I",
                "bairro": "Bairro A",
                "bairro_area": None,
                "agente_matricula": "Agente Teste/12.345-6",
                "qt": "1",
                "id_ovt": "OVT-1",
                "dt_coleta": "2026-01-10",
                "dt_entrega_apoio": None,
                "dt_entrega_lab": None,
                "dt_leitura": None,
                "nm_tecnico_lab": None,
                "dt_digitacao": None,
                "dt_envio_ds": None,
                "n_ovos": "10",
                "obs": None,
            }
        ]
    )


class TransformadorTests(unittest.TestCase):
    def test_same_trap_and_cycle_in_different_years_are_valid(self):
        bruto = dataframe_de_teste()
        segundo_ano = bruto.iloc[0].copy()
        segundo_ano["ano"] = 2027
        segundo_ano["ciclo"] = 1
        bruto = pd.concat([bruto, segundo_ano.to_frame().T], ignore_index=True)

        tabelas = Transformador(bruto).executar()

        self.assertEqual(len(tabelas["monitoramento_ovitrampa"]), 2)

    def test_duplicate_trap_year_cycle_is_rejected(self):
        bruto = pd.concat(
            [dataframe_de_teste(), dataframe_de_teste()],
            ignore_index=True,
        )

        with self.assertRaisesRegex(ValueError, "id_ovt, ano, ciclo"):
            Transformador(bruto).executar()

    def test_unknown_district_is_rejected(self):
        bruto = dataframe_de_teste()
        bruto.loc[0, "ds"] = "IX"

        with self.assertRaisesRegex(ValueError, "fora do mapeamento"):
            Transformador(bruto).executar()

    def test_ambiguous_neighborhood_mapping_is_rejected(self):
        bruto = dataframe_de_teste()
        outro = bruto.iloc[0].copy()
        outro["ds"] = "II"
        outro["id_ovt"] = "OVT-2"
        outro["ciclo"] = 2
        bruto = pd.concat([bruto, outro.to_frame().T], ignore_index=True)

        with self.assertRaisesRegex(ValueError, "bairro\\(s\\) associado"):
            Transformador(bruto).executar()

    def test_ambiguous_trap_mapping_is_rejected(self):
        bruto = dataframe_de_teste()
        outro = bruto.iloc[0].copy()
        outro["bairro"] = "Bairro B"
        outro["ciclo"] = 2
        bruto = pd.concat([bruto, outro.to_frame().T], ignore_index=True)

        with self.assertRaisesRegex(ValueError, "ovitrampa\\(s\\) associada"):
            Transformador(bruto).executar()

    def test_unparseable_nonblank_date_is_reported(self):
        bruto = dataframe_de_teste()
        bruto.loc[0, "dt_coleta"] = "data inválida"
        transformador = Transformador(bruto)

        transformador.executar()

        self.assertEqual(transformador.diagnostico["datas_invalidas"], 1)


class IncrementalLoadTests(unittest.TestCase):
    """A carga incremental não pode deslocar nem perder registros já existentes."""

    @staticmethod
    def _segundo_lote() -> pd.DataFrame:
        """Lote em que agente e bairro novos vêm *antes* na ordem alfabética.

        O ``Transformador`` atribui ids posicionais (``range(1, n+1)``), então
        este lote inverteria a numeração se fosse aplicada sem reconciliação.
        """
        extra = dataframe_de_teste()
        extra.loc[0, "agente_matricula"] = "AAA AGENTE/99.999-9"
        extra.loc[0, "bairro"] = "Bairro 0"
        extra.loc[0, "id_ovt"] = "OVT-0"
        return pd.concat([extra, dataframe_de_teste()], ignore_index=True)

    def test_new_records_are_appended_without_displacing_existing_keys(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = BancoSQLite(Path(temp_dir) / "test.db")
            banco.criar_esquema()
            carregador = Carregador(banco)

            carregador.carregar(Transformador(dataframe_de_teste()).executar())
            banco.conexao.commit()

            carregador.carregar(Transformador(self._segundo_lote()).executar())
            banco.conexao.commit()

            # dimensões: o id original foi preservado, o novo entra acima
            self.assertEqual(
                banco.consultar("SELECT id_agente FROM agente ORDER BY id_agente"),
                [(1,), (2,)],
            )
            self.assertEqual(
                banco.consultar("SELECT id_agente FROM agente WHERE nome = 'Agente Teste'"),
                [(1,)],
            )
            self.assertEqual(
                banco.consultar("SELECT id_agente FROM agente WHERE nome = 'AAA AGENTE'"),
                [(2,)],
            )
            self.assertEqual(
                banco.consultar("SELECT id_bairro FROM bairro WHERE nome = 'Bairro A'"),
                [(1,)],
            )
            self.assertEqual(
                banco.consultar("SELECT id_bairro FROM bairro WHERE nome = 'Bairro 0'"),
                [(2,)],
            )
            self.assertEqual(
                banco.consultar("SELECT id_bairro FROM ovitrampa WHERE id_ovt = 'OVT-1'"),
                [(1,)],
            )

            # fato: o registro antigo mantém o id_registro, o novo é acrescentado
            self.assertEqual(
                banco.consultar(
                    "SELECT id_ovt, id_registro FROM monitoramento_ovitrampa "
                    "ORDER BY id_ovt"
                ),
                [("OVT-0", 2), ("OVT-1", 1)],
            )
            self.assertEqual(banco.consultar("PRAGMA foreign_key_check"), [])

            banco.fechar()

    def test_dimension_keys_are_stable_across_repeated_loads(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = BancoSQLite(Path(temp_dir) / "test.db")
            banco.criar_esquema()
            carregador = Carregador(banco)

            for _ in range(3):
                carregador.carregar(Transformador(dataframe_de_teste()).executar())
                banco.conexao.commit()

            self.assertEqual(
                banco.consultar("SELECT COUNT(*) FROM agente"), [(1,)]
            )
            self.assertEqual(
                banco.consultar("SELECT COUNT(*) FROM monitoramento_ovitrampa"), [(1,)]
            )
            self.assertEqual(banco.consultar("PRAGMA foreign_key_check"), [])
            banco.fechar()


class PersistenceTests(unittest.TestCase):
    def test_extractor_falls_back_to_csv_when_xlsx_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "source.csv"
            csv_path.write_text(";".join((*COLUNAS_ORIGEM, "OBS")) + "\n", encoding="utf-8")
            with (
                patch.object(Config, "ARQUIVO_ENTRADA", Path(temp_dir) / "missing.xlsx"),
                patch.object(Config, "ARQUIVO_CSV", csv_path),
            ):
                frame = Extrator().ler()

        self.assertEqual(list(frame.columns), Config.COLUNAS_PADRAO)
        self.assertEqual(len(frame), 0)

    def test_extractor_rejects_reordered_headers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "source.csv"
            headers = list(COLUNAS_ORIGEM) + ["OBS"]
            headers[0], headers[1] = headers[1], headers[0]
            csv_path.write_text(";".join(headers) + "\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Cabeçalho inesperado"):
                Extrator(csv_path).ler()

    def test_sqlite_schema_creation_preserves_existing_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = BancoSQLite(Path(temp_dir) / "test.db")
            banco.criar_esquema()
            banco.conexao.execute(
                "INSERT INTO distrito_sanitario (id_ds, descricao) VALUES (1, 'original')"
            )
            banco.conexao.commit()

            banco.criar_esquema()

            self.assertEqual(
                banco.consultar("SELECT descricao FROM distrito_sanitario"),
                [("original",)],
            )
            banco.fechar()

    def test_sqlite_load_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            banco = BancoSQLite(Path(temp_dir) / "test.db")
            banco.criar_esquema()
            tabelas = Transformador(dataframe_de_teste()).executar()
            carregador = Carregador(banco)

            carregador.carregar(tabelas)
            banco.conexao.commit()
            carregador.carregar(tabelas)
            banco.conexao.commit()

            self.assertEqual(
                banco.consultar("SELECT COUNT(*) FROM monitoramento_ovitrampa"),
                [(1,)],
            )
            self.assertEqual(
                banco.consultar("SELECT COUNT(*) FROM distrito_sanitario"),
                [(8,)],
            )
            banco.fechar()

    def test_mongo_collection_configuration_exists(self):
        self.assertTrue(Config.MONGO_BANCO)
        self.assertTrue(Config.MONGO_COLECAO)

    def test_mongodb_receives_raw_source_rows(self):
        """O MongoDB deve receber os dados brutos, sem tratamento."""
        from src.carregar_mongodb import ExportadorMongoDB

        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "source.csv"
            csv_path.write_text(
                ";".join((*COLUNAS_ORIGEM, "OBS"))
                + "\n"
                + "2026;1;I;RECIFE ANTIGO;RECIFE ANTIGO;EMERSON MELO/77.110-0;"
                + "1;REC1001;2026-01-29;;;;ANA CAROLINA;;;16;\n",
                encoding="utf-8",
            )
            documentos = ExportadorMongoDB(arquivo=csv_path).preparar_documentos()

        self.assertEqual(len(documentos), 1)
        registro = documentos[0]
        self.assertEqual(list(registro), Config.COLUNAS_PADRAO)
        # bruto: datas e números como texto, matrícula junto, DS em romano
        self.assertEqual(registro["dt_coleta"], "2026-01-29")
        self.assertEqual(registro["n_ovos"], "16")
        self.assertEqual(registro["agente_matricula"], "EMERSON MELO/77.110-0")
        self.assertEqual(registro["ds"], "I")
        self.assertNotIn("agente", registro)
        self.assertNotIn("matricula", registro)

    def test_mongodb_script_imports_when_run_directly(self):
        script = ROOT_DIR / "src" / "carregar_mongodb.py"
        code = (
            "import runpy, sys; from pathlib import Path; "
            "script = Path(sys.argv[1]).resolve(); root = script.parent.parent; "
            "sys.path[:] = [entry for entry in sys.path "
            "if Path(entry or '.').resolve() != root]; "
            "sys.path.insert(0, str(script.parent)); "
            "runpy.run_path(str(script), run_name='test_import')"
        )

        subprocess.run(
            [sys.executable, "-c", code, str(script)],
            cwd=ROOT_DIR,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_neon_urls_use_declared_psycopg_v3_driver(self):
        url = _url_psycopg(
            "postgresql://user:password@localhost/ovitrampas?sslmode=require"
        )
        self.assertEqual(url.drivername, "postgresql+psycopg")

    def test_notebook_has_no_saved_outputs_and_uses_current_key(self):
        notebook = ROOT_DIR / "notebook" / "tratamento_dados_ovitrampas.ipynb"
        document = json.loads(notebook.read_text(encoding="utf-8"))
        source = "\n".join(
            line
            for cell in document["cells"]
            for line in cell.get("source", [])
        )

        self.assertFalse(
            any(cell.get("outputs") for cell in document["cells"])
        )
        self.assertIn("UNIQUE (id_ovt, ano, ciclo)", source)

    def test_neon_ddl_does_not_drop_existing_tables(self):
        from src.load_neon import DDL_NEON

        self.assertTrue(all("DROP TABLE" not in command for command in DDL_NEON))
        self.assertTrue(
            all("CREATE TABLE IF NOT EXISTS" in command for command in DDL_NEON)
        )

    def test_neon_receives_treated_star_schema_tables(self):
        """O Neon deve receber as tabelas tratadas (modelo dimensional)."""
        from src.load_neon import TABELAS_NEON

        tabelas_tratadas = Transformador(dataframe_de_teste()).executar()

        self.assertEqual(set(TABELAS_NEON), set(tabelas_tratadas))


if __name__ == "__main__":
    unittest.main()
