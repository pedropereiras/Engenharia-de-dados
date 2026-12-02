import os
import sys
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from pymongo import MongoClient

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if __package__:
    from .config import Config
    from .extract import Extrator
else:
    from src.config import Config
    from src.extract import Extrator


class ExportadorMongoDB:
    """Envia os dados **brutos** da origem para o MongoDB Atlas.

    Diferente do SQLite e do Neon (dados tratados), o MongoDB recebe o
    arquivo como está: colunas padronizadas pelo extrator, valores em
    texto, sem limpeza e sem modelo dimensional.
    """

    def __init__(
        self,
        uri: str | None = None,
        arquivo: Path | str = Config.ARQUIVO_CSV,
    ):
        self.uri = uri
        self.arquivo = Path(arquivo)
        self.documentos: list[dict] = []

    # --------------------------------------------------------------- conversão

    def para_mongo(self, df: pd.DataFrame) -> list[dict]:
        
        documentos = []
        for registro in df.to_dict(orient="records"):
            doc = {}
            for chave, valor in registro.items():
                if pd.isna(valor):
                    doc[chave] = None
                elif isinstance(valor, pd.Timestamp):
                    doc[chave] = valor.to_pydatetime()
                elif isinstance(valor, float) and float(valor).is_integer():
                    doc[chave] = int(valor)
                else:
                    doc[chave] = valor
            documentos.append(doc)
        self.documentos = documentos
        return documentos

    # --------------------------------------------------------------- execução

    def preparar_documentos(self) -> list[dict]:
        """Lê a origem e monta os documentos **brutos** (sem tratamento)."""
        df = Extrator(self.arquivo).ler()
        return self.para_mongo(df)

    def executar(self) -> None:
        
        load_dotenv(Config.ROOT_DIR / ".env")
        uri = self.uri or os.getenv("MONGODB_URI")
        if not uri:
            raise RuntimeError(
                "Variável MONGODB_URI não encontrada. Crie o arquivo .env na raiz "
                "do projeto com a connection string do Atlas."
            )

        documentos = self.preparar_documentos()
        print(f"Arquivo lido com {len(documentos)} registros brutos.")

        with MongoClient(uri) as cliente:
            colecao = cliente[Config.MONGO_BANCO][Config.MONGO_COLECAO]
            colecao.delete_many({})
            colecao.insert_many(documentos, ordered=False)
            print(f"Inseridos: {colecao.count_documents({})} documentos.")
            print(f"Banco '{Config.MONGO_BANCO}' / coleção '{Config.MONGO_COLECAO}' "
                  "no MongoDB Atlas.")
            print("Amostra:", colecao.find_one({}, {"_id": 0}))


if __name__ == "__main__":
    ExportadorMongoDB().executar()
