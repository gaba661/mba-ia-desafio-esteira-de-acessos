"""Nós de função do workflow. Só o `extrator` (em agentes.py) usa modelo.

Todos têm a assinatura `(ctx, node_input)`: no ADK 2.x, qualquer outro
parâmetro de um FunctionNode é ligado ao state da sessão.
"""

import asyncio
import re
from typing import Any

from google.adk.agents.context import Context
from google.adk.events import Event
from google.adk.events.request_input import RequestInput

from esteira import dependencias
from esteira.armazenamento import novo_id
from esteira.identidade import email_corporativo, sem_acento, nome_completo
from esteira.modelos import Plano
from esteira.politica import calcular_plano, carregar_politica, universo_de_recursos
from esteira.sistemas import Chamada, ErroDefinitivo, SistemaInstavel

# Tentativas por nó de sistema (a mesma conta vai no RetryConfig de workflow.py).
TENTATIVAS_PROVISIONAR = 10
TENTATIVAS_REVOGAR = 20

CAMPOS = ("tipo", "pessoa", "time", "cargo", "nivel")


def _pedido_id(ctx: Context) -> str:
    return ctx.session.id


# Entrada: preparar → extrator → conferir → (perguntar_rh → preparar)*


async def preparar(ctx: Context, node_input: Any) -> str:
    """Monta a entrada do extrator: pedido original, perguntas e respostas, cargos e níveis válidos.

    O LlmAgent dentro do workflow roda em modo single_turn e só enxerga o que
    recebe aqui, por isso o histórico é remontado a cada rodada.
    """
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    pedido = dep.banco.pedido(pedido_id)
    catalogo = await dep.diretorio.listar_cargos(pedido_id)
    ctx.state["cargos"] = catalogo["cargos"]
    ctx.state["niveis_validos"] = list(catalogo["niveis"])
    linhas = [f"Pedido do RH: {pedido['texto']}"]
    textos_rh = [pedido["texto"]]
    for pergunta, resposta in dep.banco.historico_perguntas(pedido_id):
        linhas.append(f"Pergunta do sistema: {pergunta}")
        linhas.append(f"Resposta do RH: {resposta}")
        textos_rh.append(resposta)
    ctx.state["texto_completo"] = "\n".join(textos_rh)
    linhas.append("Cargos válidos (id: nome): " + "; ".join(f"{c['id']}: {c['nome']}" for c in catalogo["cargos"]))
    linhas.append("Níveis válidos: " + ", ".join(catalogo["niveis"]))
    return "\n".join(linhas)


async def conferir(ctx: Context, node_input: Any) -> Event:
    """Confere o pedido extraído no diretório (MCP) e escolhe a rota. Determinístico.

    A cada rodada tudo é conferido de novo: a leitura mais recente do modelo (que já
    considera as respostas do RH) vale, e o que foi conferido antes só cobre um campo
    que o modelo deixou vazio. Só entra em `conferido` o que passou pelo diretório.
    """
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    extraido = {k: v for k, v in dict(node_input or {}).items() if v not in (None, "")}
    dep.banco.registrar_trilha(pedido_id, "pedido_extraido", extraido)

    # Saída vazia do modelo (acontece com modelos menores): ler de novo, até duas vezes.
    vazias = int(ctx.state.get("extracoes_vazias", 0))
    if not extraido.get("tipo") and not extraido.get("pessoa") and vazias < 2:
        ctx.state["extracoes_vazias"] = vazias + 1
        dep.banco.registrar_trilha(pedido_id, "extracao_vazia", {"tentativa": vazias + 1})
        return Event(output={"motivo": "extração vazia"}, route="repetir")
    ctx.state["extracoes_vazias"] = 0

    anterior: dict[str, Any] = dict(ctx.state.get("conferido") or {})
    atual = {campo: extraido.get(campo) or anterior.get(campo) for campo in CAMPOS}
    conferido: dict[str, Any] = {}
    problemas: list[str] = []
    faltando: list[str] = []

    if atual["tipo"] in ("admissao", "desligamento"):
        conferido["tipo"] = atual["tipo"]
    else:
        problemas.append("se é uma admissão ou um desligamento")
        faltando.append("tipo")
    pessoa_ok = nome_completo(atual["pessoa"]) or (atual["tipo"] == "desligamento" and "@" in (atual["pessoa"] or ""))
    if pessoa_ok:
        conferido["pessoa"] = atual["pessoa"]
    else:
        problemas.append("o nome completo da pessoa")
        faltando.append("pessoa")

    if atual["tipo"] == "admissao":
        atual.update(await _conferir_admissao(ctx, pedido_id, atual, extraido, conferido, problemas, faltando))
    elif atual["tipo"] == "desligamento" and pessoa_ok:
        atual.update(await _conferir_desligamento(pedido_id, atual, conferido, problemas, faltando))

    ctx.state["conferido"] = conferido
    publico = {c: atual.get(c) if c not in faltando else None for c in CAMPOS}
    dep.banco.atualizar_pedido(pedido_id, pedido=publico)

    if problemas:
        nome = atual.get("pessoa") or "a pessoa"
        mensagem = _montar_pergunta(nome, problemas)
        return Event(output={"mensagem": mensagem, "faltando": faltando}, route="perguntar")

    dep.banco.registrar_trilha(pedido_id, "pedido_conferido", {**publico, "gestor": conferido.get("gestor")})
    return Event(output=publico, route=atual["tipo"])


def _chave(texto: str) -> str:
    """Forma comparável: sem acento, minúsculas, sem pontuação e sem flexão final (a/o/s)."""
    palavras = re.sub(r"[^a-z0-9 ]", " ", sem_acento(str(texto)).casefold().replace("-", " ")).split()
    return " ".join(re.sub(r"(os|as|o|a|s)$", "", p) or p for p in palavras)


def _limpar_time(time: str) -> str:
    """Tira "time de/do/da" e pontuação que o modelo às vezes deixa no nome do time."""
    return re.sub(r"^(o\s+)?time\s+(de|do|da|dos|das)?\s*", "", time.strip(" .,:;\"'"), flags=re.I).strip()


def _casar(valor: str | None, opcoes: list[tuple[str, str]]) -> str | None:
    """Casa um valor com um id da lista, pelo id ou pelo nome, sem acento e sem flexão."""
    if not valor:
        return None
    alvo = _chave(valor)
    for id_, nome in opcoes:
        if alvo in (_chave(id_), _chave(nome)):
            return id_
    return None


async def _conferir_admissao(ctx, pedido_id, atual, extraido, conferido, problemas, faltando) -> dict:
    dep = dependencias.obter()
    novo: dict[str, Any] = {}
    texto = _chave(ctx.state.get("texto_completo", ""))
    citado_time = _limpar_time(atual["time"]) if atual["time"] else None
    if not citado_time:
        problemas.append("o time")
        faltando.append("time")
    elif citado_time != (ctx.state.get("conferido") or {}).get("time") and _chave(citado_time) not in texto:
        # O time precisa estar escrito no pedido ou nas respostas: o modelo não inventa time.
        problemas.append("o time")
        faltando.append("time")
    else:
        time = await dep.diretorio.consultar_time(pedido_id, citado_time)
        if time.get("encontrado"):
            novo["time"] = conferido["time"] = time["id"]
            conferido["gestor"] = time["gestor"]
        else:
            problemas.append(f"o time, porque \"{citado_time}\" não existe no diretório")
            faltando.append("time")

    opcoes = {
        "cargo": [(c["id"], c["nome"]) for c in ctx.state.get("cargos", [])],
        "nivel": [(n, n) for n in ctx.state.get("niveis_validos", [])],
    }
    for campo in ("cargo", "nivel"):
        valor = _casar(atual.get(campo), opcoes[campo]) or _casar(extraido.get(f"{campo}_citado"), opcoes[campo])
        if valor:
            novo[campo] = conferido[campo] = valor
            continue
        citado = extraido.get(f"{campo}_citado") or atual.get(campo)
        rotulo = "o cargo" if campo == "cargo" else "o nível"
        problemas.append(f"{rotulo}, porque \"{citado}\" não existe no diretório" if citado else rotulo)
        faltando.append(campo)
    return novo


async def _conferir_desligamento(pedido_id, atual, conferido, problemas, faltando) -> dict:
    dep = dependencias.obter()
    pessoa = await dep.diretorio.consultar_colaborador(pedido_id, atual["pessoa"])
    if not pessoa.get("encontrado") or pessoa.get("situacao") != "ativo":
        problemas.append(f"quem é a pessoa, porque \"{atual['pessoa']}\" não está ativa no diretório")
        faltando.append("pessoa")
        conferido.pop("pessoa", None)
        return {}
    conferido["pessoa"] = pessoa["nome"]
    conferido["email"] = pessoa.get("email") or email_corporativo(pessoa["nome"])
    return {"pessoa": pessoa["nome"], "time": pessoa["time"], "cargo": pessoa["cargo"], "nivel": pessoa["nivel"]}


def _montar_pergunta(nome: str, problemas: list[str]) -> str:
    if len(problemas) == 1:
        return f"Para seguir com o pedido de {nome}, preciso saber {problemas[0]}."
    return f"Para seguir com o pedido de {nome}, preciso saber: " + "; ".join(problemas) + "."


async def perguntar_rh(ctx: Context, node_input: Any):
    """Pausa o fluxo com uma pendência `dado_faltante`. A resposta do RH vira a saída do nó."""
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    pendencia = {
        "id": novo_id(),
        "tipo": "dado_faltante",
        "mensagem": node_input["mensagem"],
        "campos": node_input["faltando"],
    }
    dep.banco.criar_pendencia(pedido_id, pendencia)
    dep.banco.registrar_trilha(pedido_id, "pergunta_rh", pendencia)
    yield RequestInput(interrupt_id=pendencia["id"], message=pendencia["mensagem"], payload=pendencia)


# Admissão


async def planejar_admissao(ctx: Context, node_input: Any) -> dict:
    """Garantia 1: os acessos saem da política, em código, a partir do time e do nível conferidos."""
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    email = email_corporativo(node_input["pessoa"])
    plano = calcular_plano(carregar_politica(), node_input["time"], node_input["nivel"], email)
    ctx.state["plano"] = plano.model_dump()
    dep.banco.registrar_trilha(
        pedido_id,
        "acessos_planejados",
        {
            "email": email,
            "nao_sensiveis": [a.item() for a in plano.nao_sensiveis],
            "sensiveis": [a.item() for a in plano.sensiveis],
        },
    )
    return plano.model_dump()


async def _provisionar(ctx: Context, acessos: list, email: str, rotulo: str, tentativas: int) -> dict:
    """Garante cada acesso do sistema. Falha transitória → exceção → RetryConfig repete o nó.

    Na última tentativa a falha volta como dado: uma exceção definitiva derrubaria o
    workflow e cancelaria os ramos irmãos que ainda estão provisionando.
    """
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    chamada = Chamada(pedido_id=pedido_id, tentativa=ctx.attempt_count)
    feitos = []
    for acesso in acessos:
        try:
            resultado = await dep.sistemas.garantir(chamada, acesso.sistema, acesso.recurso, email)
        except SistemaInstavel as erro:
            if ctx.attempt_count < tentativas:
                raise
            return _falha(pedido_id, rotulo, acessos, feitos, erro)
        except ErroDefinitivo as erro:
            return _falha(pedido_id, rotulo, acessos, feitos, erro)
        dep.banco.registrar_acesso(pedido_id, acesso.sistema, acesso.recurso, "criado", acesso.sensivel)
        feitos.append({**acesso.item(), "resultado": resultado})
    return {"ok": True, "no": rotulo, "acessos": feitos}


def _falha(pedido_id: str, rotulo: str, acessos: list, feitos: list, erro: Exception) -> dict:
    pendentes = [a.item() for a in acessos if a.item() not in [{k: f[k] for k in ("sistema", "recurso")} for f in feitos]]
    detalhe = {"no": rotulo, "erro": str(erro), "pendentes": pendentes}
    dependencias.obter().banco.registrar_trilha(pedido_id, "ramo_falhou", detalhe)
    return {"ok": False, **detalhe}


def _criar_no_provisionar(sistema: str):
    async def provisionar(ctx: Context, node_input: Any) -> dict:
        plano = Plano(**node_input)
        # Só os não sensíveis chegam aqui: os sensíveis ficam no ramo da aprovação.
        return await _provisionar(ctx, plano.do_sistema(sistema), plano.email, f"prov_{sistema}", TENTATIVAS_PROVISIONAR)

    provisionar.__name__ = f"prov_{sistema}"
    return provisionar


prov_email = _criar_no_provisionar("email")
prov_github = _criar_no_provisionar("github")
prov_chat = _criar_no_provisionar("chat")
prov_nuvem = _criar_no_provisionar("nuvem")


async def aprovacao_gestor(ctx: Context, node_input: Any):
    """Garantia 2: pausa só este ramo até o gestor do time responder; os irmãos seguem."""
    plano = Plano(**node_input)
    if not plano.sensiveis:
        yield {"aprovado": None}
        return
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    conferido = ctx.state.get("conferido") or {}
    gestor = conferido.get("gestor") or {}
    if not gestor.get("nome"):
        # A pendência tem de dizer quem é o gestor: sem ele no state, pergunta-se ao diretório.
        time = await dep.diretorio.consultar_time(pedido_id, conferido.get("time") or "")
        gestor = time.get("gestor") or {}
    if not gestor.get("nome"):
        raise RuntimeError("gestor do time não encontrado no diretório")
    pendencia = {
        "id": novo_id(),
        "tipo": "aprovacao",
        "mensagem": f"{gestor.get('nome', 'O gestor do time')} precisa aprovar os acessos sensíveis de "
        f"{conferido.get('pessoa', 'a pessoa')}.",
        "gestor": {"nome": gestor.get("nome"), "email": gestor.get("email")},
        "acessos": [a.item() for a in plano.sensiveis],
    }
    dep.banco.criar_pendencia(pedido_id, pendencia)
    dep.banco.registrar_trilha(pedido_id, "aprovacao_solicitada", pendencia)
    yield RequestInput(interrupt_id=pendencia["id"], message=pendencia["mensagem"], payload=pendencia)


async def prov_sensiveis(ctx: Context, node_input: Any) -> dict:
    """Cria os sensíveis só com `aprovado is True`. Recusa ou ausência de sensíveis = nada a fazer."""
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    plano = Plano(**ctx.state["plano"])
    aprovado = (node_input or {}).get("aprovado")
    if aprovado is not True:
        if plano.sensiveis:
            dep.banco.registrar_trilha(
                pedido_id, "sensiveis_nao_criados", {"motivo": "recusado pelo gestor", "acessos": [a.item() for a in plano.sensiveis]}
            )
        return {"ok": True, "no": "prov_sensiveis", "acessos": [], "aprovado": aprovado}
    por_sistema: dict[str, list] = {}
    for acesso in plano.sensiveis:
        por_sistema.setdefault(acesso.sistema, []).append(acesso)
    # return_exceptions: as duas tarefas terminam antes de o nó ser repetido, para
    # nenhuma escrita ficar em voo durante a próxima tentativa.
    resultados = await asyncio.gather(
        *(
            _provisionar(ctx, lista, plano.email, f"prov_sensiveis/{sistema}", TENTATIVAS_PROVISIONAR)
            for sistema, lista in por_sistema.items()
        ),
        return_exceptions=True,
    )
    for resultado in resultados:
        if isinstance(resultado, BaseException):
            raise resultado
    falhas = [r for r in resultados if not r["ok"]]
    return {
        "ok": not falhas,
        "no": "prov_sensiveis",
        "aprovado": True,
        "acessos": [a for r in resultados for a in r.get("acessos", [])],
        "falhas": falhas,
    }


# Desligamento


async def levantar_acessos(ctx: Context, node_input: Any) -> dict:
    """Garantia 5: levanta tudo o que a pessoa tem, no universo de times e canais da política."""
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    email = ctx.state["conferido"]["email"]
    universo = universo_de_recursos(carregar_politica())
    chamada = Chamada(pedido_id=pedido_id, tentativa=ctx.attempt_count)
    atual = await dep.sistemas.levantar(chamada, email, universo["times_github"], universo["canais"])
    levantamento = {"pessoa_email": email, **atual}
    dep.banco.registrar_trilha(pedido_id, "acessos_levantados", levantamento)
    return levantamento


def _criar_no_revogar(sistema: str):
    async def revogar(ctx: Context, node_input: Any) -> dict:
        dep = dependencias.obter()
        pedido_id = _pedido_id(ctx)
        email = node_input["pessoa_email"]
        encontrados = node_input[sistema]
        chamada = Chamada(pedido_id=pedido_id, tentativa=ctx.attempt_count)
        try:
            if sistema == "email" and encontrados:
                await dep.sistemas.revogar_conta(chamada, email)
            elif sistema == "github":
                for time in encontrados:
                    await dep.sistemas.revogar_time_github(chamada, time, email)
            elif sistema == "chat":
                for canal in encontrados:
                    await dep.sistemas.revogar_canal(chamada, canal, email)
            elif sistema == "nuvem" and encontrados:
                await dep.sistemas.revogar_papeis(chamada, email)
        except SistemaInstavel as erro:
            if ctx.attempt_count < TENTATIVAS_REVOGAR:
                raise
            return _falha(pedido_id, f"rev_{sistema}", [], [], erro)
        except ErroDefinitivo as erro:
            return _falha(pedido_id, f"rev_{sistema}", [], [], erro)
        recursos = [a["papel"] for a in encontrados] if sistema == "nuvem" else list(encontrados)
        for recurso in recursos:
            dep.banco.registrar_acesso(pedido_id, sistema, recurso, "revogado", False)
        return {"ok": True, "no": f"rev_{sistema}", "revogados": recursos}

    revogar.__name__ = f"rev_{sistema}"
    return revogar


rev_email = _criar_no_revogar("email")
rev_github = _criar_no_revogar("github")
rev_chat = _criar_no_revogar("chat")
rev_nuvem = _criar_no_revogar("nuvem")


async def concluir(ctx: Context, node_input: Any) -> dict:
    """Fecha o pedido: concluído só se todos os ramos devolveram ok."""
    dep = dependencias.obter()
    pedido_id = _pedido_id(ctx)
    ramos = dict(node_input or {})
    falhas = [nome for nome, saida in ramos.items() if not (isinstance(saida, dict) and saida.get("ok"))]
    situacao = "falhou" if falhas else "concluido"
    dep.banco.atualizar_pedido(pedido_id, situacao=situacao)
    dep.banco.registrar_trilha(
        pedido_id, "pedido_concluido" if not falhas else "pedido_falhou", {"ramos": sorted(ramos), "falhas": falhas}
    )
    return {"situacao": situacao}
