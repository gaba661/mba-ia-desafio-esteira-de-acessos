"""Banco próprio da esteira (SQLite em `var/esteira.db`).

É o modelo de leitura da API: pedidos, pendências, acessos confirmados e a
trilha de auditoria. Tudo é gravado antes de a chamada HTTP devolver, então
sobrevive a um reinício da API. A sessão do ADK fica em outro arquivo.
"""

import json
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    id TEXT PRIMARY KEY,
    texto TEXT NOT NULL,
    situacao TEXT NOT NULL,
    pedido TEXT NOT NULL,
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pendencias (
    id TEXT PRIMARY KEY,
    pedido_id TEXT NOT NULL,
    tipo TEXT NOT NULL,
    corpo TEXT NOT NULL,
    estado TEXT NOT NULL,
    resposta TEXT,
    criada_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS acessos (
    pedido_id TEXT NOT NULL,
    sistema TEXT NOT NULL,
    recurso TEXT NOT NULL,
    acao TEXT NOT NULL,
    sensivel INTEGER NOT NULL,
    quando TEXT NOT NULL,
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    UNIQUE (pedido_id, sistema, recurso, acao)
);
CREATE TABLE IF NOT EXISTS trilha (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, id);
"""

PEDIDO_VAZIO = {"tipo": None, "pessoa": None, "time": None, "cargo": None, "nivel": None}


def agora() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def novo_id() -> str:
    return uuid.uuid4().hex


class Armazenamento:
    def __init__(self, caminho: Path) -> None:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._con = sqlite3.connect(caminho, check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(ESQUEMA)

    def fechar(self) -> None:
        self._con.close()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._con.execute(sql, params)

    def _todos(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._con.execute(sql, params).fetchall()

    # Pedidos

    def criar_pedido(self, pedido_id: str, texto: str) -> None:
        momento = agora()
        self._exec(
            "INSERT INTO pedidos VALUES (?, ?, 'processando', ?, ?, ?)",
            (pedido_id, texto, json.dumps(PEDIDO_VAZIO), momento, momento),
        )

    def pedido(self, pedido_id: str) -> dict[str, Any] | None:
        linhas = self._todos("SELECT * FROM pedidos WHERE id = ?", (pedido_id,))
        if not linhas:
            return None
        linha = dict(linhas[0])
        linha["pedido"] = json.loads(linha["pedido"])
        return linha

    def atualizar_pedido(self, pedido_id: str, **campos: Any) -> None:
        if "pedido" in campos:
            campos["pedido"] = json.dumps({**PEDIDO_VAZIO, **campos["pedido"]}, ensure_ascii=False)
        campos["atualizado_em"] = agora()
        colunas = ", ".join(f"{c} = ?" for c in campos)
        self._exec(f"UPDATE pedidos SET {colunas} WHERE id = ?", (*campos.values(), pedido_id))

    def pedidos_processando(self) -> list[str]:
        return [r["id"] for r in self._todos("SELECT id FROM pedidos WHERE situacao = 'processando'")]

    # Pendências

    def criar_pendencia(self, pedido_id: str, corpo: dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO pendencias VALUES (?, ?, ?, ?, 'aberta', NULL, ?)",
            (corpo["id"], pedido_id, corpo["tipo"], json.dumps(corpo, ensure_ascii=False), agora()),
        )

    def pendencia_aberta(self, pedido_id: str) -> dict[str, Any] | None:
        linhas = self._todos(
            "SELECT corpo FROM pendencias WHERE pedido_id = ? AND estado = 'aberta' ORDER BY criada_em LIMIT 1",
            (pedido_id,),
        )
        return json.loads(linhas[0]["corpo"]) if linhas else None

    def pendencia(self, pedido_id: str, pendencia_id: str) -> dict[str, Any] | None:
        linhas = self._todos(
            "SELECT corpo, estado FROM pendencias WHERE id = ? AND pedido_id = ?", (pendencia_id, pedido_id)
        )
        if not linhas:
            return None
        return {**json.loads(linhas[0]["corpo"]), "_estado": linhas[0]["estado"]}

    def marcar_respondida(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> bool:
        """Troca atômica de aberta para respondida. Falso se já não estava aberta (409)."""
        cursor = self._exec(
            "UPDATE pendencias SET estado = 'respondida', resposta = ? "
            "WHERE id = ? AND pedido_id = ? AND estado = 'aberta'",
            (json.dumps(resposta, ensure_ascii=False), pendencia_id, pedido_id),
        )
        return cursor.rowcount == 1

    def historico_perguntas(self, pedido_id: str) -> list[tuple[str, str]]:
        """Perguntas ao RH já respondidas, em ordem, para remontar a entrada do extrator."""
        linhas = self._todos(
            "SELECT corpo, resposta FROM pendencias WHERE pedido_id = ? AND tipo = 'dado_faltante' "
            "AND estado = 'respondida' ORDER BY criada_em",
            (pedido_id,),
        )
        return [(json.loads(r["corpo"])["mensagem"], json.loads(r["resposta"]).get("texto", "")) for r in linhas]

    # Acessos confirmados

    def registrar_acesso(self, pedido_id: str, sistema: str, recurso: str, acao: str, sensivel: bool) -> None:
        self._exec(
            "INSERT OR IGNORE INTO acessos (pedido_id, sistema, recurso, acao, sensivel, quando) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pedido_id, sistema, recurso, acao, int(sensivel), agora()),
        )

    def acessos(self, pedido_id: str) -> dict[str, list[dict[str, Any]]]:
        linhas = self._todos("SELECT * FROM acessos WHERE pedido_id = ? ORDER BY seq", (pedido_id,))
        resultado: dict[str, list[dict[str, Any]]] = {"criados": [], "revogados": []}
        for linha in linhas:
            item = {"sistema": linha["sistema"], "recurso": linha["recurso"]}
            if linha["sensivel"]:
                item["sensivel"] = True
            resultado["criados" if linha["acao"] == "criado" else "revogados"].append(item)
        return resultado

    # Trilha

    def registrar_trilha(self, pedido_id: str, etapa: str, detalhe: Any) -> None:
        self._exec(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )

    def trilha(self, pedido_id: str) -> list[dict[str, Any]]:
        linhas = self._todos("SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY id", (pedido_id,))
        return [{"horario": r["horario"], "etapa": r["etapa"], "detalhe": json.loads(r["detalhe"])} for r in linhas]
