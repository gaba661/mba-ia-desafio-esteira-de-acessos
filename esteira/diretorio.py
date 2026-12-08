"""Cliente MCP do diretório da Nimbus (somente leitura, streamable HTTP).

O diretório só é consultado por aqui, pelo servidor MCP, nunca pelo arquivo de dados.
Cada consulta vira um item `consulta_diretorio` na trilha do pedido, e o
próprio servidor deixa uma linha em `var/diretorio-consultas.log`.

Usa o SDK `mcp` direto (a mesma dependência que o `McpToolset` do ADK usa por
baixo), porque a conferência é feita por código no workflow e não por um
agente: assim nenhum modelo decide se um time existe.
"""

import json
from datetime import timedelta
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from esteira.armazenamento import Armazenamento


class DiretorioIndisponivel(Exception):
    pass


class Diretorio:
    def __init__(self, url: str, armazenamento: Armazenamento) -> None:
        self._url = url
        self._banco = armazenamento

    async def _chamar(self, pedido_id: str, ferramenta: str, argumentos: dict[str, Any]) -> dict[str, Any]:
        try:
            async with streamablehttp_client(self._url, timeout=timedelta(seconds=10)) as (leitura, escrita, _):
                async with ClientSession(leitura, escrita) as sessao:
                    await sessao.initialize()
                    resultado = await sessao.call_tool(ferramenta, argumentos)
        except Exception as erro:  # conexão recusada, timeout, protocolo
            self._banco.registrar_trilha(
                pedido_id, "consulta_diretorio", {"ferramenta": ferramenta, "argumentos": argumentos, "erro": repr(erro)}
            )
            raise DiretorioIndisponivel(f"diretório MCP em {self._url}: {erro!r}") from erro
        if resultado.isError:
            raise DiretorioIndisponivel(f"{ferramenta}: {resultado.content}")
        dados = resultado.structuredContent
        if dados is None:
            dados = json.loads(resultado.content[0].text)
        # FastMCP embrulha retornos que não são dict em {"result": ...}.
        if set(dados) == {"result"} and isinstance(dados["result"], dict):
            dados = dados["result"]
        self._banco.registrar_trilha(
            pedido_id,
            "consulta_diretorio",
            {"ferramenta": ferramenta, "argumentos": argumentos, "resultado": dados},
        )
        return dados

    async def consultar_time(self, pedido_id: str, nome_ou_id: str) -> dict[str, Any]:
        return await self._chamar(pedido_id, "consultar_time", {"nome_ou_id": nome_ou_id})

    async def listar_cargos(self, pedido_id: str) -> dict[str, Any]:
        return await self._chamar(pedido_id, "listar_cargos", {})

    async def consultar_colaborador(self, pedido_id: str, nome_ou_email: str) -> dict[str, Any]:
        return await self._chamar(pedido_id, "consultar_colaborador", {"nome_ou_email": nome_ou_email})
