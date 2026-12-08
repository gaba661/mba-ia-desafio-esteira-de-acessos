"""Configuração lida do ambiente (e do `.env` na raiz do projeto).

Todos os caminhos partem da raiz do projeto, não do diretório corrente.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
PASTA_VAR = RAIZ / "var"


@dataclass(frozen=True)
class Config:
    porta: int
    host: str
    sistemas_url: str
    diretorio_url: str
    banco: Path
    banco_sessoes: Path


def carregar() -> Config:
    return Config(
        porta=int(os.environ.get("ESTEIRA_PORTA", "8000")),
        host=os.environ.get("ESTEIRA_HOST", "127.0.0.1"),
        sistemas_url=os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100").rstrip("/"),
        diretorio_url=os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp"),
        banco=Path(os.environ.get("ESTEIRA_BANCO", PASTA_VAR / "esteira.db")),
        banco_sessoes=Path(os.environ.get("ESTEIRA_BANCO_SESSOES", PASTA_VAR / "esteira-sessoes.db")),
    )
