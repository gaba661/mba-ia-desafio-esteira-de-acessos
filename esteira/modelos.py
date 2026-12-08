"""Modelos de dados: saída do agente, plano de acessos e corpos da API."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class PedidoExtraido(BaseModel):
    """O que o agente lê do texto do RH. Não contém nenhum acesso."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="'admissao' ou 'desligamento'; nulo se o texto não deixar claro."
    )
    pessoa: str | None = Field(default=None, description="Nome completo da pessoa, como escrito no texto.")
    time: str | None = Field(
        default=None,
        description="Nome do time exatamente como o RH escreveu, sem 'time de'. Nunca trocar por outro time.",
    )
    cargo: str | None = Field(default=None, description="Id do cargo, escolhido da lista de cargos fornecida.")
    nivel: str | None = Field(default=None, description="Id do nível, escolhido da lista de níveis fornecida.")
    cargo_citado: str | None = Field(default=None, description="Cargo como escrito no texto, se houver.")
    nivel_citado: str | None = Field(default=None, description="Nível como escrito no texto, se houver.")


class Acesso(BaseModel):
    sistema: Literal["email", "github", "chat", "nuvem"]
    recurso: str
    sensivel: bool = False

    def item(self) -> dict[str, str]:
        return {"sistema": self.sistema, "recurso": self.recurso}


class Plano(BaseModel):
    email: str
    nao_sensiveis: list[Acesso]
    sensiveis: list[Acesso]

    def do_sistema(self, sistema: str, sensiveis: bool = False) -> list[Acesso]:
        lista = self.sensiveis if sensiveis else self.nao_sensiveis
        return [a for a in lista if a.sistema == sistema]


class CorpoPedido(BaseModel):
    texto: str = Field(min_length=1)


class PedidoEstruturado(BaseModel):
    tipo: str | None = None
    pessoa: str | None = None
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None


class Acessos(BaseModel):
    criados: list[dict[str, Any]] = []
    revogados: list[dict[str, Any]] = []


class ObjetoPedido(BaseModel):
    pedido_id: str
    situacao: Literal["aguardando_resposta", "concluido", "falhou"]
    pendencia: dict[str, Any] | None
    pedido: PedidoEstruturado
    acessos: Acessos
