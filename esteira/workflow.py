"""Grafo do workflow da esteira (garantias 2 e 4).

    START → preparar → extrator → conferir ─perguntar→ perguntar_rh → preparar (laço)
                                          ├─repetir→ preparar (saída vazia do modelo, até 2 vezes)
                                          ├─admissao→ planejar_admissao ─┬→ prov_email ──────────────┐
                                          │                              ├→ prov_github ─────────────┤
                                          │                              ├→ prov_chat ───────────────┼→ juntar_admissao → concluir
                                          │                              ├→ prov_nuvem ──────────────┤
                                          │                              └→ aprovacao_gestor → prov_sensiveis
                                          └─desligamento→ levantar_acessos ─┬→ rev_email/github/chat/nuvem ─→ juntar_desligamento → concluir

- Os quatro sistemas são ramos irmãos: o ADK dispara cada um como uma tarefa
  asyncio, e o JoinNode só libera `concluir` quando todos terminam.
- `aprovacao_gestor` é um quinto ramo: o RequestInput pausa só ele, e os
  `prov_*` seguem até o fim. Os sensíveis só existem dentro de `prov_sensiveis`.
- Uma junção por rota: o JoinNode espera todos os predecessores, e um ramo de
  rota não tomada nunca concluiria.
"""

from google.adk.workflow import START, JoinNode, RetryConfig, Workflow, node

from esteira import nos
from esteira.agentes import criar_extrator
from esteira.sistemas import SistemaInstavel


def _retentativa(tentativas: int) -> RetryConfig:
    return RetryConfig(
        max_attempts=tentativas,
        initial_delay=0.5,
        backoff_factor=2.0,
        max_delay=5.0,
        jitter=0.2,
        exceptions=[SistemaInstavel],
    )


def criar_workflow() -> Workflow:
    provisionar = _retentativa(nos.TENTATIVAS_PROVISIONAR)
    revogar = _retentativa(nos.TENTATIVAS_REVOGAR)

    preparar = node(nos.preparar, name="preparar")
    extrator = node(criar_extrator(), name="extrator", retry_config=RetryConfig(max_attempts=2, initial_delay=1.0))
    conferir = node(nos.conferir, name="conferir")
    perguntar_rh = node(nos.perguntar_rh, name="perguntar_rh", rerun_on_resume=False)

    planejar = node(nos.planejar_admissao, name="planejar_admissao")
    prov_email = node(nos.prov_email, name="prov_email", retry_config=provisionar)
    prov_github = node(nos.prov_github, name="prov_github", retry_config=provisionar)
    prov_chat = node(nos.prov_chat, name="prov_chat", retry_config=provisionar)
    prov_nuvem = node(nos.prov_nuvem, name="prov_nuvem", retry_config=provisionar)
    aprovacao = node(nos.aprovacao_gestor, name="aprovacao_gestor", rerun_on_resume=False)
    prov_sensiveis = node(nos.prov_sensiveis, name="prov_sensiveis", retry_config=provisionar)
    juntar_admissao = JoinNode(name="juntar_admissao")

    levantar = node(nos.levantar_acessos, name="levantar_acessos", retry_config=revogar)
    rev_email = node(nos.rev_email, name="rev_email", retry_config=revogar)
    rev_github = node(nos.rev_github, name="rev_github", retry_config=revogar)
    rev_chat = node(nos.rev_chat, name="rev_chat", retry_config=revogar)
    rev_nuvem = node(nos.rev_nuvem, name="rev_nuvem", retry_config=revogar)
    juntar_desligamento = JoinNode(name="juntar_desligamento")

    concluir = node(nos.concluir, name="concluir")

    return Workflow(
        name="esteira",
        edges=[
            (START, preparar, extrator, conferir),
            (conferir, {"perguntar": perguntar_rh, "repetir": preparar, "admissao": planejar, "desligamento": levantar}),
            (perguntar_rh, preparar),
            (planejar, (prov_email, prov_github, prov_chat, prov_nuvem, aprovacao)),
            (aprovacao, prov_sensiveis),
            ((prov_email, prov_github, prov_chat, prov_nuvem, prov_sensiveis), juntar_admissao, concluir),
            (levantar, (rev_email, rev_github, rev_chat, rev_nuvem)),
            ((rev_email, rev_github, rev_chat, rev_nuvem), juntar_desligamento, concluir),
        ],
    )
