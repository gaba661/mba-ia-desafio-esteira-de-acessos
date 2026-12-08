"""Garantias 3 e 5: cada acesso acontece uma vez só, e o desligamento não deixa sobra.

Regra única para os quatro sistemas: **ler antes de escrever**. Cada recurso
é conferido por GET (as falhas injetadas não afetam leituras) e só recebe uma
escrita se ainda não existe. Uma escrita que falha (503, 504, timeout) nunca é
repetida dentro da mesma tentativa: levanta `SistemaInstavel`, e o nó do
workflow é reexecutado pelo `RetryConfig`. Na nova tentativa a leitura mostra
o que ficou gravado, inclusive o caso "gravou e respondeu 504".

- e-mail: 409 na criação = já existe = sucesso.
- GitHub: PUT idempotente por natureza.
- chat: `Idempotency-Key` calculada de pedido + canal + e-mail, igual em toda tentativa.
- nuvem: sem chave de idempotência; nunca há POST sem um GET imediatamente antes.

Toda requisição, inclusive as leituras, vira um item `chamada_sistema` na trilha.
"""

import hashlib
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from esteira.armazenamento import Armazenamento


class SistemaInstavel(Exception):
    """Falha transitória (503, 5xx, timeout, conexão). O nó deve tentar de novo."""


class ErroDefinitivo(Exception):
    """Resposta inesperada que repetir não resolve (por exemplo 422)."""


@dataclass(frozen=True)
class Chamada:
    """Contexto de uma tentativa de nó: de qual pedido e qual tentativa."""

    pedido_id: str
    tentativa: int


def chave_idempotencia_chat(pedido_id: str, canal: str, email: str) -> str:
    return hashlib.sha256(f"{pedido_id}|{canal}|{email}".encode()).hexdigest()


class ClienteSistemas:
    def __init__(self, base_url: str, armazenamento: Armazenamento, timeout: float = 15.0) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(timeout, connect=3.0))
        self._banco = armazenamento

    async def fechar(self) -> None:
        await self._http.aclose()

    async def _chamar(
        self,
        chamada: Chamada,
        sistema: str,
        operacao: str,
        metodo: str,
        caminho: str,
        resultados: dict[int, str],
        **kwargs: Any,
    ) -> httpx.Response:
        """Faz uma requisição, registra na trilha e traduz falha em exceção."""
        inicio = time.monotonic()
        detalhe: dict[str, Any] = {
            "sistema": sistema,
            "operacao": operacao,
            "metodo": metodo,
            "caminho": caminho,
            "tentativa": chamada.tentativa,
        }
        if "json" in kwargs:
            detalhe["corpo"] = kwargs["json"]
        try:
            resposta = await self._http.request(metodo, caminho, **kwargs)
        except httpx.TimeoutException:
            # Numa escrita, timeout = talvez gravou. A próxima tentativa reconcilia lendo.
            self._registrar(chamada, detalhe, None, "incerto", inicio)
            raise SistemaInstavel(f"{sistema} {operacao}: tempo esgotado")
        except httpx.TransportError as erro:
            self._registrar(chamada, detalhe, None, "indisponivel", inicio)
            raise SistemaInstavel(f"{sistema} {operacao}: {erro.__class__.__name__}")
        status = resposta.status_code
        if status in resultados:
            self._registrar(chamada, detalhe, status, resultados[status], inicio)
            return resposta
        if status == 503:
            self._registrar(chamada, detalhe, status, "indisponivel", inicio)
            raise SistemaInstavel(f"{sistema} {operacao}: 503")
        if status >= 500:
            # 504 e afins: o efeito pode ter sido aplicado. Nada de repetir às cegas.
            self._registrar(chamada, detalhe, status, "incerto", inicio)
            raise SistemaInstavel(f"{sistema} {operacao}: {status}")
        self._registrar(chamada, detalhe, status, "erro", inicio)
        raise ErroDefinitivo(f"{sistema} {operacao}: {status} {resposta.text[:200]}")

    def _registrar(self, chamada: Chamada, detalhe: dict, status: int | None, resultado: str, inicio: float) -> None:
        detalhe = {**detalhe, "status": status, "resultado": resultado}
        detalhe["duracao_ms"] = round((time.monotonic() - inicio) * 1000)
        self._banco.registrar_trilha(chamada.pedido_id, "chamada_sistema", detalhe)

    # Leituras

    async def contas_email(self, chamada: Chamada) -> list[str]:
        r = await self._chamar(chamada, "email", "listar_contas", "GET", "/email/contas", {200: "lido"})
        return r.json()["contas"]

    async def membros_github(self, chamada: Chamada, time_: str) -> list[str]:
        caminho = f"/github/times/{quote(time_, safe='')}/membros"
        r = await self._chamar(chamada, "github", "listar_membros", "GET", caminho, {200: "lido"})
        return r.json()["membros"]

    async def registros_chat(self, chamada: Chamada, canal: str) -> list[dict[str, Any]]:
        caminho = f"/chat/canais/{quote(canal, safe='')}/membros"
        r = await self._chamar(chamada, "chat", "listar_membros", "GET", caminho, {200: "lido"})
        return r.json()["registros"]

    async def atribuicoes_nuvem(self, chamada: Chamada, email: str) -> list[dict[str, Any]]:
        r = await self._chamar(
            chamada, "nuvem", "listar_atribuicoes", "GET", "/nuvem/papeis", {200: "lido"}, params={"email": email}
        )
        return [a for a in r.json()["atribuicoes"] if a["email"] == email]

    # Criação (admissão)

    async def garantir_conta(self, chamada: Chamada, email: str) -> str:
        if email in await self.contas_email(chamada):
            return "ja_existia"
        await self._chamar(
            chamada, "email", "criar_conta", "POST", "/email/contas",
            {201: "criado", 409: "ja_existia"}, json={"email": email},
        )
        return "criado"

    async def garantir_time_github(self, chamada: Chamada, time_: str, email: str) -> str:
        if email in await self.membros_github(chamada, time_):
            return "ja_existia"
        caminho = f"/github/times/{quote(time_, safe='')}/membros/{quote(email, safe='')}"
        await self._chamar(chamada, "github", "adicionar_membro", "PUT", caminho, {200: "criado"})
        return "criado"

    async def garantir_canal(self, chamada: Chamada, canal: str, email: str) -> str:
        # A leitura cobre o caso de a pessoa já estar no canal por outra via
        # (uma chave diferente geraria registro duplicado).
        if any(r["email"] == email for r in await self.registros_chat(chamada, canal)):
            return "ja_existia"
        caminho = f"/chat/canais/{quote(canal, safe='')}/membros"
        chave = chave_idempotencia_chat(chamada.pedido_id, canal, email)
        await self._chamar(
            chamada, "chat", "adicionar_membro", "POST", caminho,
            {201: "criado", 200: "ja_existia"}, json={"email": email}, headers={"Idempotency-Key": chave},
        )
        return "criado"

    async def garantir_papel(self, chamada: Chamada, papel: str, email: str) -> str:
        # A nuvem não tem chave de idempotência: o GET logo antes do POST é a única
        # proteção contra a atribuição duplicada depois de um 504 que gravou.
        if any(a["papel"] == papel for a in await self.atribuicoes_nuvem(chamada, email)):
            return "ja_existia"
        await self._chamar(
            chamada, "nuvem", "atribuir_papel", "POST", "/nuvem/papeis",
            {201: "criado"}, json={"email": email, "papel": papel},
        )
        return "criado"

    async def garantir(self, chamada: Chamada, sistema: str, recurso: str, email: str) -> str:
        if sistema == "email":
            return await self.garantir_conta(chamada, recurso)
        if sistema == "github":
            return await self.garantir_time_github(chamada, recurso, email)
        if sistema == "chat":
            return await self.garantir_canal(chamada, recurso, email)
        if sistema == "nuvem":
            return await self.garantir_papel(chamada, recurso, email)
        raise ErroDefinitivo(f"sistema desconhecido: {sistema}")

    # Levantamento e revogação (desligamento)

    async def levantar(self, chamada: Chamada, email: str, times: list[str], canais: list[str]) -> dict[str, list]:
        """O que a pessoa tem hoje nos quatro sistemas, só pelo e-mail dela."""
        return {
            "email": [email] if email in await self.contas_email(chamada) else [],
            "github": [t for t in times if email in await self.membros_github(chamada, t)],
            "chat": [c for c in canais if any(r["email"] == email for r in await self.registros_chat(chamada, c))],
            "nuvem": await self.atribuicoes_nuvem(chamada, email),
        }

    async def revogar_conta(self, chamada: Chamada, email: str) -> None:
        if email in await self.contas_email(chamada):
            await self._chamar(
                chamada, "email", "remover_conta", "DELETE", f"/email/contas/{quote(email, safe='')}",
                {204: "removido", 404: "nao_encontrado"},
            )
        if email in await self.contas_email(chamada):
            raise SistemaInstavel("email: a conta continua ativa depois da remoção")

    async def revogar_time_github(self, chamada: Chamada, time_: str, email: str) -> None:
        if email in await self.membros_github(chamada, time_):
            caminho = f"/github/times/{quote(time_, safe='')}/membros/{quote(email, safe='')}"
            await self._chamar(chamada, "github", "remover_membro", "DELETE", caminho, {204: "removido"})
        if email in await self.membros_github(chamada, time_):
            raise SistemaInstavel(f"github: {email} continua em {time_}")

    async def revogar_canal(self, chamada: Chamada, canal: str, email: str) -> None:
        if any(r["email"] == email for r in await self.registros_chat(chamada, canal)):
            caminho = f"/chat/canais/{quote(canal, safe='')}/membros/{quote(email, safe='')}"
            await self._chamar(chamada, "chat", "remover_membro", "DELETE", caminho, {204: "removido"})
        if any(r["email"] == email for r in await self.registros_chat(chamada, canal)):
            raise SistemaInstavel(f"chat: {email} continua em {canal}")

    async def revogar_papeis(self, chamada: Chamada, email: str) -> None:
        # Só ids devolvidos por ?email= da própria pessoa: ninguém mais é tocado.
        for atribuicao in await self.atribuicoes_nuvem(chamada, email):
            await self._chamar(
                chamada, "nuvem", "remover_atribuicao", "DELETE", f"/nuvem/papeis/{quote(atribuicao['id'], safe='')}",
                {204: "removido", 404: "nao_encontrado"},
            )
        if await self.atribuicoes_nuvem(chamada, email):
            raise SistemaInstavel("nuvem: ainda há atribuições depois da remoção")
