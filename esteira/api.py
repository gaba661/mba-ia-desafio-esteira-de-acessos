"""API HTTP da esteira (contrato do enunciado). Sobe com `uv run esteira-api`."""

import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Body, FastAPI
from fastapi.responses import JSONResponse

from esteira import config as modulo_config
from esteira.modelos import CorpoPedido, ObjetoPedido
from esteira.servico import PedidoNaoEncontrado, PendenciaInexistente, RespostaInvalida, Servico


def criar_app() -> FastAPI:
    cfg = modulo_config.carregar()

    @asynccontextmanager
    async def ciclo(app: FastAPI):
        app.state.servico = Servico(cfg)
        yield
        await app.state.servico.fechar()

    app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo)

    @app.exception_handler(PedidoNaoEncontrado)
    async def _nao_encontrado(_, erro):
        return JSONResponse(status_code=404, content={"erro": "pedido não encontrado"})

    @app.exception_handler(PendenciaInexistente)
    async def _sem_pendencia(_, erro):
        return JSONResponse(status_code=409, content={"erro": "não existe pendência aberta com esse id nesse pedido"})

    @app.exception_handler(RespostaInvalida)
    async def _resposta_invalida(_, erro):
        return JSONResponse(status_code=422, content={"erro": str(erro)})

    @app.post("/pedidos", status_code=201, response_model=ObjetoPedido)
    async def abrir_pedido(corpo: CorpoPedido):
        return await app.state.servico.abrir_pedido(corpo.texto)

    @app.post("/pedidos/{pedido_id}/respostas", response_model=ObjetoPedido)
    async def responder(pedido_id: str, corpo: dict = Body(...)):
        # Corpo validado no serviço, depois do 404 (pedido) e do 409 (pendência).
        return await app.state.servico.responder(pedido_id, corpo.get("pendencia_id"), corpo.get("resposta"))

    @app.get("/pedidos/{pedido_id}", response_model=ObjetoPedido)
    async def consultar(pedido_id: str):
        return app.state.servico.objeto(pedido_id)

    @app.get("/pedidos/{pedido_id}/trilha")
    async def trilha(pedido_id: str):
        return app.state.servico.trilha(pedido_id)

    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = modulo_config.carregar()
    print(f"Esteira de acessos da Nimbus em http://localhost:{cfg.porta}")
    uvicorn.run(criar_app(), host=cfg.host, port=cfg.porta)


if __name__ == "__main__":
    main()
