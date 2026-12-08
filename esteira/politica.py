"""Garantia 1: a lista de acessos sai de `dados/politica.json`, aplicada em código.

O modelo não participa daqui: recebe-se time e nível já conferidos no
diretório e devolve-se o plano, separado em não sensíveis e sensíveis.
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from esteira.config import CAMINHO_POLITICA
from esteira.modelos import Acesso, Plano

# Chave da política → sistema que a atende.
CHAVES = {"times_github": "github", "canais": "chat", "papeis_nuvem": "nuvem"}


@lru_cache(maxsize=1)
def carregar_politica(caminho: Path = CAMINHO_POLITICA) -> dict[str, Any]:
    with caminho.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sem_repetir(itens: list[str]) -> list[str]:
    return list(dict.fromkeys(itens))


def calcular_plano(politica: dict[str, Any], time: str, nivel: str, email: str) -> Plano:
    """Soma `todos`, o bloco do time e o bloco do nível; marca o que é sensível."""
    camadas = (
        politica.get("todos", {}),
        politica.get("por_time", {}).get(time, {}),
        politica.get("por_nivel", {}).get(nivel, {}),
    )
    sensiveis = politica.get("sensiveis", {})
    acessos: list[Acesso] = []
    if any(camada.get("email", False) for camada in camadas):
        acessos.append(Acesso(sistema="email", recurso=email, sensivel=bool(sensiveis.get("email", False))))
    for chave, sistema in CHAVES.items():
        for recurso in _sem_repetir([r for camada in camadas for r in camada.get(chave, [])]):
            acessos.append(Acesso(sistema=sistema, recurso=recurso, sensivel=recurso in sensiveis.get(chave, [])))
    return Plano(
        email=email,
        nao_sensiveis=[a for a in acessos if not a.sensivel],
        sensiveis=[a for a in acessos if a.sensivel],
    )


def universo_de_recursos(politica: dict[str, Any]) -> dict[str, list[str]]:
    """Todos os times do GitHub e canais citados em qualquer bloco da política (desligamento)."""
    blocos = [politica.get("todos", {}), politica.get("sensiveis", {})]
    blocos += list(politica.get("por_time", {}).values())
    blocos += list(politica.get("por_nivel", {}).values())
    return {
        "times_github": _sem_repetir([r for b in blocos for r in b.get("times_github", [])]),
        "canais": _sem_repetir([r for b in blocos for r in b.get("canais", [])]),
    }
