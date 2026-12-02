import pandas as pd

if __package__:
    from .database import BancoSQLite
else:
    from src.database import BancoSQLite


# Dimensões com chave surrogada gerada pelo pipeline: (coluna PK, chave natural).
DIMENSOES = {
    "bairro": ("id_bairro", "nome"),
    "agente": ("id_agente", "nome"),
    "tecnico_laboratorio": ("id_tecnico", "nome"),
}

FATO = "monitoramento_ovitrampa"


def registros_para_insert(df: pd.DataFrame) -> list[tuple]:
    """Converte o DataFrame em tuplas com nulos tratados (NA/NaT -> None).

    Usado pela carga do fato e pela camada analítica (``src/ingestao.py``).
    """
    dados = df.astype("object").where(pd.notna(df), None)
    registros = []
    for linha in dados.itertuples(index=False, name=None):
        valores = []
        for valor in linha:
            if pd.isna(valor):
                valores.append(None)
            elif hasattr(valor, "date"):
                valores.append(valor.date().isoformat())
            elif isinstance(valor, float) and float(valor).is_integer():
                # inteiro representado como float (coluna com nulos) -> int
                valores.append(int(valor))
            else:
                valores.append(valor)
        registros.append(tuple(valores))
    return registros


class Carregador:
    """Insere as tabelas tratadas no SQLite sem duplicar nem deslocar chaves.

    A atribuição de chaves surrogadas (``id_bairro``, ``id_agente``,
    ``id_tecnico``, ``id_registro``) é feita pelo ``Transformador`` sobre o
    lote atual e, portanto, é posicional: o próximo lote pode receber outros
    números. Antes de inserir, esta classe **reconcilia as chaves com o que já
    existe no banco**:

    - chave natural já conhecida mantém o id original (nenhum registro antigo
      é deslocado ou reescrito);
    - chave natural nova recebe o próximo id livre (``max(id) + 1``);
    - registro já existente em ``(id_ovt, ano, ciclo)`` reutiliza o
      ``id_registro`` do banco e a inserção é ignorada pelo conflito;
    - registro novo recebe o próximo ``id_registro`` livre.

    Assim a carga é idempotente **e** incremental: acrescenta o que é novo
    sem alterar nada do que já foi carregado.
    """

    def __init__(self, banco: BancoSQLite):
        self.banco = banco

    # ----------------------------------------------------------- introspecção

    def _tabela_existe(self, nome: str) -> bool:
        return bool(
            self.banco.consultar(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (nome,),
            )
        )

    def _existentes(self, tabela: str, colunas: tuple[str, ...]) -> list[tuple]:
        """Linhas de ``tabela`` quando ela já existe (lista vazia caso contrário)."""
        if not self._tabela_existe(tabela):
            return []
        campos = ", ".join(colunas)
        return self.banco.consultar(f"SELECT {campos} FROM {tabela}")

    # ----------------------------------------------------------- reconciliação

    def _reconciliar(self, tabelas: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        """Reatribui as chaves surrogadas do lote para as já usadas no banco."""
        copias = {nome: df.copy() for nome, df in tabelas.items()}

        # 1) dimensões: preserva o id existente e aloca os novos acima do máximo
        remapes: dict[str, dict] = {}
        for nome, (pk, natural) in DIMENSOES.items():
            df = copias.get(nome)
            if df is None:
                continue

            existentes = dict(self._existentes(nome, (natural, pk)))
            proximo = max(existentes.values(), default=0) + 1

            originais = list(df[pk])
            novos = []
            for chave in df[natural]:
                if chave in existentes:
                    novos.append(existentes[chave])
                else:
                    novos.append(proximo)
                    proximo += 1
            df[pk] = novos

            # id original -> id definitivo (as chaves do lote são únicas)
            remapes[pk] = dict(zip(originais, novos))

        # 2) demais tabelas que referenciam essas dimensões (fato e ovitrampa)
        for pk, mapa in remapes.items():
            for nome, df in copias.items():
                if nome in DIMENSOES or pk not in df.columns:
                    continue
                df[pk] = df[pk].map(lambda valor, m=mapa: m.get(valor, valor))

        # 3) fato: id_registro preservado para o que já existe, novo para o resto
        fato = copias.get(FATO)
        if fato is not None:
            fato["id_registro"] = self._registros_id(fato)

        return copias

    def _registros_id(self, fato: pd.DataFrame) -> list[int]:
        existentes = {
            (id_ovt, int(ano), int(ciclo)): id_registro
            for id_ovt, ano, ciclo, id_registro in self._existentes(
                FATO, ("id_ovt", "ano", "ciclo", "id_registro")
            )
        }
        proximo = max(existentes.values(), default=0) + 1

        ids = []
        for id_ovt, ano, ciclo in zip(fato["id_ovt"], fato["ano"], fato["ciclo"]):
            chave = (id_ovt, int(ano), int(ciclo))
            if chave in existentes:
                ids.append(existentes[chave])
            else:
                ids.append(proximo)
                proximo += 1
        return ids

    # ------------------------------------------------------------------ carga

    def _registros_para_insert(self, df: pd.DataFrame) -> list[tuple]:
        return registros_para_insert(df)

    def carregar(self, tabelas: dict[str, pd.DataFrame]) -> None:
        cursor = self.banco.conexao.cursor()
        try:
            for nome, df in self._reconciliar(tabelas).items():
                if df.empty:
                    continue
                colunas = ", ".join(df.columns)
                marcadores = ", ".join("?" * len(df.columns))
                sql = (
                    f"INSERT INTO {nome} ({colunas}) VALUES ({marcadores}) "
                    "ON CONFLICT DO NOTHING"
                )
                cursor.executemany(sql, self._registros_para_insert(df))
        finally:
            cursor.close()
