"""Plugin de auditoria do ADK.

Grava na trilha do pedido o que passa pelo Runner: a mensagem do RH, cada
chamada ao modelo, erros e a saída de cada nó. O plugin do ADK não tem
callback de nó e a saída de um agente nem sempre chega a ele como saída de nó;
por isso os fatos que a correção exige (pedido extraído, perguntas, decisão do
gestor, chamadas aos sistemas) são gravados explicitamente no código dos nós,
do serviço e do cliente dos sistemas. Este plugin é o complemento.
"""

from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from esteira.armazenamento import Armazenamento


def _resumir(valor: Any, limite: int = 600) -> Any:
    texto = str(valor)
    return valor if len(texto) <= limite else texto[:limite] + "…"


class TrilhaPlugin(BasePlugin):
    def __init__(self, banco: Armazenamento) -> None:
        super().__init__(name="trilha")
        self._banco = banco

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> types.Content | None:
        textos = [p.text for p in (user_message.parts or []) if p.text]
        if textos:
            self._banco.registrar_trilha(invocation_context.session.id, "pedido_recebido", {"texto": "\n".join(textos)})
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        uso = llm_response.usage_metadata
        self._banco.registrar_trilha(
            callback_context.session.id,
            "modelo",
            {
                "agente": callback_context.agent_name,
                "modelo": llm_response.model_version,
                "tokens_entrada": getattr(uso, "prompt_token_count", None),
                "tokens_saida": getattr(uso, "candidates_token_count", None),
                "erro": llm_response.error_code,
            },
        )
        return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        self._banco.registrar_trilha(
            callback_context.session.id, "modelo_erro", {"agente": callback_context.agent_name, "erro": repr(error)}
        )
        return None

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        caminho = event.node_info.path if event.node_info else ""
        if event.error_code:
            self._banco.registrar_trilha(
                invocation_context.session.id,
                "tentativa_falhou",
                {"no": caminho, "codigo": event.error_code, "mensagem": event.error_message},
            )
        elif event.output is not None and caminho:
            self._banco.registrar_trilha(
                invocation_context.session.id, "no_concluido", {"no": caminho, "saida": _resumir(event.output)}
            )
        return None
