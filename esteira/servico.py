"""App, Runner e as operações da API sobre o workflow.

- Uma sessão do ADK por pedido (`session_id = pedido_id`), persistida em
  SQLite (`var/esteira-sessoes.db`). Depois de um reinício, a resposta a uma
  pendência cria a mensagem de retomada e o Runner continua do ponto da pausa;
  os nós já concluídos não rodam de novo.
- A pendência é o `RequestInput` do nó: `pendencia.id = interrupt_id`. A
  retomada é uma `function_response` com esse id.
- O 409 é decidido aqui, numa troca atômica no banco próprio, antes de tocar
  no Runner (o Runner aceita em silêncio uma resposta repetida).
"""

import asyncio
import logging
from typing import Any

from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from esteira import dependencias
from esteira.armazenamento import Armazenamento, novo_id
from esteira.config import Config
from esteira.diretorio import Diretorio
from esteira.sistemas import ClienteSistemas
from esteira.trilha import TrilhaPlugin
from esteira.workflow import criar_workflow

logger = logging.getLogger("esteira")

NOME_APP = "esteira"
USUARIO = "rh"
NOME_PAUSA = "adk_request_input"


class PedidoNaoEncontrado(Exception):
    pass


class PendenciaInexistente(Exception):
    pass


class RespostaInvalida(Exception):
    pass


class Servico:
    def __init__(self, config: Config) -> None:
        self.banco = Armazenamento(config.banco)
        self.sistemas = ClienteSistemas(config.sistemas_url, self.banco)
        self.diretorio = Diretorio(config.diretorio_url, self.banco)
        dependencias.definir(dependencias.Dependencias(self.banco, self.sistemas, self.diretorio))
        config.banco_sessoes.parent.mkdir(parents=True, exist_ok=True)
        self.sessoes = SqliteSessionService(db_path=str(config.banco_sessoes))
        self.app = App(name=NOME_APP, root_agent=criar_workflow(), plugins=[TrilhaPlugin(self.banco)])
        self.runner = Runner(app=self.app, session_service=self.sessoes)
        # O avaliador abre um pedido por vez; o lock impede duas execuções simultâneas.
        self._lock = asyncio.Lock()
        self._marcar_interrompidos()

    def _marcar_interrompidos(self) -> None:
        """Pedido que ficou no meio da execução quando a API caiu (fora do escopo) vira `falhou`."""
        for pedido_id in self.banco.pedidos_processando():
            self.banco.atualizar_pedido(pedido_id, situacao="falhou")
            self.banco.registrar_trilha(pedido_id, "pedido_falhou", {"erro": "API reiniciada durante a execução"})

    async def fechar(self) -> None:
        await self.sistemas.fechar()
        await self.runner.close()

    async def abrir_pedido(self, texto: str) -> dict[str, Any]:
        async with self._lock:
            pedido_id = novo_id()
            self.banco.criar_pedido(pedido_id, texto)
            await self.sessoes.create_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id, state={})
            mensagem = types.Content(role="user", parts=[types.Part(text=texto)])
            await self._executar(pedido_id, mensagem)
            return self.objeto(pedido_id)

    async def responder(self, pedido_id: str, pendencia_id: Any, resposta: Any) -> dict[str, Any]:
        async with self._lock:
            pedido = self.banco.pedido(pedido_id)
            if pedido is None:
                raise PedidoNaoEncontrado(pedido_id)
            pendencia = self.banco.pendencia(pedido_id, pendencia_id) if isinstance(pendencia_id, str) else None
            # Pedido encerrado (concluído ou falhou) não aceita mais resposta.
            if pendencia is None or pendencia["_estado"] != "aberta" or pedido["situacao"] in ("concluido", "falhou"):
                raise PendenciaInexistente(pendencia_id)
            if not isinstance(resposta, dict):
                raise RespostaInvalida("resposta precisa ser um objeto JSON")
            resposta = _validar_resposta(pendencia["tipo"], resposta)
            if not self.banco.marcar_respondida(pedido_id, pendencia_id, resposta):
                raise PendenciaInexistente(pendencia_id)
            if pendencia["tipo"] == "aprovacao":
                self.banco.registrar_trilha(
                    pedido_id,
                    "decisao_gestor",
                    {"pendencia_id": pendencia_id, "gestor": pendencia.get("gestor"), "aprovado": resposta["aprovado"],
                     "acessos": pendencia.get("acessos")},
                )
            else:
                self.banco.registrar_trilha(
                    pedido_id, "resposta_rh", {"pendencia_id": pendencia_id, "pergunta": pendencia["mensagem"], **resposta}
                )
            mensagem = types.Content(
                role="user",
                parts=[types.Part(function_response=types.FunctionResponse(id=pendencia_id, name=NOME_PAUSA, response=resposta))],
            )
            await self._executar(pedido_id, mensagem)
            return self.objeto(pedido_id)

    async def _executar(self, pedido_id: str, mensagem: types.Content) -> None:
        """Roda o workflow até concluir ou até todos os ramos vivos pararem numa pendência."""
        self.banco.atualizar_pedido(pedido_id, situacao="processando")
        try:
            async for _ in self.runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
                pass
        except Exception as erro:  # modelo sem cota, diretório fora do ar, erro inesperado
            logger.exception("pedido %s falhou", pedido_id)
            self.banco.registrar_trilha(pedido_id, "pedido_falhou", {"erro": repr(erro)})
            self.banco.atualizar_pedido(pedido_id, situacao="falhou")
            return
        pedido = self.banco.pedido(pedido_id)
        if self.banco.pendencia_aberta(pedido_id) is not None:
            if pedido["situacao"] == "processando":
                self.banco.atualizar_pedido(pedido_id, situacao="aguardando_resposta")
        elif pedido["situacao"] == "processando":
            self.banco.registrar_trilha(pedido_id, "pedido_falhou", {"erro": "workflow terminou sem concluir"})
            self.banco.atualizar_pedido(pedido_id, situacao="falhou")

    def objeto(self, pedido_id: str) -> dict[str, Any]:
        pedido = self.banco.pedido(pedido_id)
        if pedido is None:
            raise PedidoNaoEncontrado(pedido_id)
        pendencia = self.banco.pendencia_aberta(pedido_id)
        situacao = pedido["situacao"]
        if situacao == "processando":  # só visível durante a execução; o contrato tem três valores
            situacao = "aguardando_resposta"
        if pendencia is not None and situacao != "falhou":
            situacao = "aguardando_resposta"
        return {
            "pedido_id": pedido_id,
            "situacao": situacao,
            "pendencia": pendencia if situacao == "aguardando_resposta" else None,
            "pedido": pedido["pedido"],
            "acessos": self.banco.acessos(pedido_id),
        }

    def trilha(self, pedido_id: str) -> list[dict[str, Any]]:
        if self.banco.pedido(pedido_id) is None:
            raise PedidoNaoEncontrado(pedido_id)
        return self.banco.trilha(pedido_id)


def _validar_resposta(tipo: str, resposta: dict[str, Any]) -> dict[str, Any]:
    if tipo == "aprovacao":
        if not isinstance(resposta.get("aprovado"), bool):
            raise RespostaInvalida('a resposta de aprovação é {"aprovado": true} ou {"aprovado": false}')
        return {"aprovado": resposta["aprovado"]}
    texto = resposta.get("texto")
    if not isinstance(texto, str) or not texto.strip():
        raise RespostaInvalida('a resposta ao RH é {"texto": "..."}')
    return {"texto": texto.strip()}
