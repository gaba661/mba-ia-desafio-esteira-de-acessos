"""Dependências compartilhadas pelos nós (criadas no início da API)."""

from dataclasses import dataclass

from esteira.armazenamento import Armazenamento
from esteira.diretorio import Diretorio
from esteira.sistemas import ClienteSistemas


@dataclass
class Dependencias:
    banco: Armazenamento
    sistemas: ClienteSistemas
    diretorio: Diretorio


_atual: Dependencias | None = None


def definir(dependencias: Dependencias) -> None:
    global _atual
    _atual = dependencias


def obter() -> Dependencias:
    if _atual is None:
        raise RuntimeError("dependências da esteira não inicializadas")
    return _atual
