"""O único agente LLM da esteira: lê o texto do RH e devolve o pedido estruturado.

Ele não tem ferramentas e não vê a política: não escolhe, acrescenta nem remove
acesso. Cargo e nível vêm de uma lista de ids que o nó `preparar` busca no
diretório (MCP) e coloca na entrada; o time é copiado como escrito, para que um
time inexistente ("Jurídico") chegue ao `conferir` e vire pergunta ao RH, em vez
de ser aproximado para um time real.
"""

import os

from google.adk.agents import LlmAgent
from google.adk.models import Gemini
from google.adk.models.base_llm import BaseLlm
from google.genai import types

from esteira.modelos import PedidoExtraido

# Sem chaves na instrução: o ADK trata trechos entre chaves como variáveis de estado.
INSTRUCAO = """Você lê pedidos do RH da Nimbus, escritos em português, e extrai os dados do pedido.
Você não decide acessos e não inventa nada. Campo que o texto não informa fica nulo.

Regras:
- tipo: admissao (entrada, contratação, admissão) ou desligamento (saída, demissão, último dia).
- pessoa: nome completo exatamente como escrito.
- time: o nome do time exatamente como o RH escreveu, sem as palavras "time" e "de". Nunca troque por
  outro time parecido e não corrija: se o RH escreveu Jurídico, devolva Jurídico.
- cargo e nivel: escolha o id da lista de cargos e da lista de níveis que vêm na entrada. Aceite feminino,
  plural, acento e abreviação. Se não houver correspondência clara, devolva nulo e copie o texto em
  cargo_citado ou nivel_citado.
- Datas e outros detalhes são ignorados.
- Se a entrada trouxer perguntas do sistema e respostas do RH, as respostas completam ou corrigem o
  pedido original; a resposta mais recente vale.
- No desligamento, só tipo e pessoa importam; time, cargo e nível ficam nulos.

Exemplos:
- "engenheira de software plena" → cargo engenheiro-de-software, nivel pleno.
- "analista de produto júnior" → cargo analista-de-produto, nivel junior.
- "engenheiro de dados sênior" → cargo engenheiro-de-dados, nivel senior.
- "Desligamento do Marcos Vieira, último dia 30/04." → tipo desligamento, pessoa Marcos Vieira.
"""


def criar_modelo() -> BaseLlm | str:
    """Modelo Gemini do `.env` (ESTEIRA_MODELO), com retentativa para 429 e 5xx."""
    return Gemini(
        model=os.environ.get("ESTEIRA_MODELO", "gemini-3.5-flash-lite"),
        retry_options=types.HttpRetryOptions(attempts=4, initial_delay=2, max_delay=30, exp_base=2),
    )


def criar_extrator() -> LlmAgent:
    return LlmAgent(
        name="extrator",
        model=criar_modelo(),
        description="Transforma o texto livre do RH em pedido estruturado.",
        instruction=INSTRUCAO,
        output_schema=PedidoExtraido,
        generate_content_config=types.GenerateContentConfig(temperature=0),
    )
