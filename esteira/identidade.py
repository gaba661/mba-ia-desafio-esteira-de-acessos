"""Regra 3: e-mail corporativo a partir do nome."""

import re
import unicodedata

DOMINIO = "nimbus.dev"


def sem_acento(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def termos_do_nome(nome: str) -> list[str]:
    limpos = (re.sub(r"[^a-z0-9]", "", t) for t in sem_acento(nome).casefold().split())
    return [t for t in limpos if t]


def nome_completo(nome: str | None) -> bool:
    return bool(nome) and len(termos_do_nome(nome)) >= 2


def email_corporativo(nome: str) -> str:
    """Primeiro nome e último sobrenome, minúsculas, sem acento, separados por ponto."""
    termos = termos_do_nome(nome)
    if len(termos) < 2:
        raise ValueError(f"nome incompleto: {nome!r}")
    return f"{termos[0]}.{termos[-1]}@{DOMINIO}"
