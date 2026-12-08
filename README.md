# Esteira de acessos da Nimbus

API em Python com Google ADK 2 (`google-adk[mcp]==2.16.0`) que transforma um pedido de admissão ou desligamento, escrito em português pelo RH, exatamente nos acessos previstos em `dados/politica.json`, criados uma única vez nos quatro sistemas da Nimbus, com aprovação do gestor para o que é sensível.

A filosofia, em uma frase: **o modelo lê o pedido, a política decide o acesso e o código garante que ele aconteça uma vez só.**

- [Arquitetura](#arquitetura)
- [Garantias](#garantias)
- [Como rodar](#como-rodar)

---

## Arquitetura

### Visão geral

```
RH ──HTTP──▶ esteira/api.py (FastAPI) ──▶ esteira/servico.py (App + Runner + sessão SQLite)
                                                  │
                                                  ▼
                                   esteira/workflow.py (Workflow do ADK)
                    ┌─────────────────────────────┼──────────────────────────────┐
                    ▼                             ▼                              ▼
      esteira/agentes.py (extrator)   esteira/diretorio.py (MCP)    esteira/sistemas.py (HTTP)
          Gemini, output_schema        nimbus-diretorio :8765/mcp    nimbus-sistemas :8100
                                                  │
                         esteira/armazenamento.py (var/esteira.db: pedidos, pendências, acessos, trilha)
```

### O grafo do workflow

```
START → preparar → extrator → conferir ──perguntar──→ perguntar_rh ──(RequestInput)──→ preparar   (laço)
                                 ├──repetir──→ preparar   (saída vazia do modelo, até 2 vezes)
                                 ├──admissao──→ planejar_admissao ─┬→ prov_email ─────────────────────┐
                                 │                                 ├→ prov_github ────────────────────┤
                                 │                                 ├→ prov_chat ──────────────────────┤
                                 │                                 ├→ prov_nuvem ─────────────────────┼→ juntar_admissao ──→ concluir
                                 │                                 └→ aprovacao_gestor → prov_sensiveis┘
                                 │                                      (RequestInput)
                                 └──desligamento──→ levantar_acessos ─┬→ rev_email ──┐
                                                                      ├→ rev_github ─┤
                                                                      ├→ rev_chat ───┼→ juntar_desligamento ──→ concluir
                                                                      └→ rev_nuvem ──┘
```

As arestas estão em `esteira/workflow.py::criar_workflow`; as funções dos nós, em `esteira/nos.py`.

| Nó | Tipo | O que faz | Por que assim |
|---|---|---|---|
| `preparar` | função | Monta a entrada do agente: pedido original, perguntas e respostas anteriores (do banco), e a lista de cargos e níveis válidos, buscada no diretório por MCP (`listar_cargos`). | Dentro de um workflow, o `LlmAgent` roda em modo *single turn* e só enxerga o que recebe; o histórico tem de ir na entrada. |
| `extrator` | `LlmAgent` | Lê o texto e devolve `PedidoExtraido` (`output_schema`): tipo, pessoa, time como escrito, cargo e nível como ids da lista. Sem ferramentas, temperatura 0. | É o único ponto não determinístico. Sem ferramentas, não há como o modelo criar acesso, e não há o risco de resposta vazia depois de uma chamada de ferramenta. |
| `conferir` | função | A cada rodada, confere tudo de novo no diretório por MCP (`consultar_time`, `consultar_colaborador`, lista de cargos e níveis), normaliza flexões ("plena", "engenheira") e escolhe a rota: `perguntar`, `repetir`, `admissao` ou `desligamento`. | Quem diz se um time existe é o diretório, não o modelo. O time é copiado como escrito para que "Jurídico" chegue aqui e vire pergunta, em vez de ser aproximado para um time real; e um time que não aparece no texto do RH é recusado, para o modelo não inventar valor. A resposta mais recente do RH vale sobre a anterior. |
| `perguntar_rh` | função | Grava a pendência `dado_faltante` e pausa com `RequestInput`. A resposta do RH vira a saída do nó e o laço volta a `preparar`. | Padrão do curso (saída estruturada → `RequestInput` → nó de função). Nada é criado antes de o pedido estar completo: os nós de sistema só existem na rota `admissao`/`desligamento`. |
| `planejar_admissao` | função | Calcula o e-mail (regra 3) e o plano de acessos a partir de `dados/politica.json`, separado em não sensíveis e sensíveis. | Garantia 1, em código. |
| `prov_email`, `prov_github`, `prov_chat`, `prov_nuvem` | função, `RetryConfig` | Cada um garante os acessos **não sensíveis** do próprio sistema. | Ramos irmãos: o ADK dispara cada nó como uma tarefa asyncio, então os quatro sistemas são atendidos em paralelo. A retentativa é por sistema. |
| `aprovacao_gestor` | função | Sem sensíveis, devolve `{"aprovado": null}` na hora. Com sensíveis, grava a pendência `aprovacao` (gestor do time e acessos) e pausa com `RequestInput`. | O `RequestInput` pausa só este ramo; os quatro `prov_*` seguem até o fim, então a pendência aparece com os não sensíveis já criados. |
| `prov_sensiveis` | função, `RetryConfig` | Cria os sensíveis só se `aprovado is True`. Recusa: não faz nada e registra na trilha. | Os sensíveis só existem dentro deste nó. Ele sempre conclui, para a junção disparar. |
| `levantar_acessos` | função, `RetryConfig` | Lista por GET o que a pessoa tem nos quatro sistemas, considerando todos os times e canais que aparecem na política. | Garantia 5: o universo vem da política; o filtro é o e-mail da pessoa. |
| `rev_email`, `rev_github`, `rev_chat`, `rev_nuvem` | função, `RetryConfig` | Revogam em paralelo e confirmam com uma nova leitura. | Mesmo desenho dos `prov_*`, com mais tentativas ("insiste até concluir"). |
| `juntar_admissao`, `juntar_desligamento` | `JoinNode` | Esperam todos os ramos da rota. | Uma junção por rota (ver limitações). |
| `concluir` | função | Fecha o pedido: `concluido` se todos os ramos devolveram `ok`, senão `falhou`. | Único nó terminal. |

### O agente e o diretório (MCP)

- Um único agente, `extrator` (`esteira/agentes.py::criar_extrator`), com `output_schema=PedidoExtraido` (`esteira/modelos.py`). Ele não vê a política nem tem ferramentas.
- O diretório é consultado **por código** via MCP em `esteira/diretorio.py` (cliente streamable HTTP do SDK `mcp`, a mesma biblioteca que o `McpToolset` do ADK usa por baixo). O enunciado permite a conferência "pelo agente ou por código, desde que passe pelo servidor MCP"; por código, a decisão "esse time existe?" fica determinística e custa uma chamada ao modelo por rodada em vez de várias.
- Toda consulta deixa uma linha em `var/diretorio-consultas.log` (gravada pelo servidor) e um item `consulta_diretorio` na trilha do pedido. Nenhum arquivo da solução lê `dados/diretorio.json`.

### App, Runner e sessão

- `esteira/servico.py::Servico`: `App(name="esteira", root_agent=<workflow>, plugins=[TrilhaPlugin])` e `Runner` com `SqliteSessionService` (`var/esteira-sessoes.db`).
- Uma sessão por pedido (`session_id = pedido_id`). A pendência é o `RequestInput`: `pendencia.id = interrupt_id`. Responder é mandar ao Runner uma `function_response` com esse id; o Runner encontra a invocação pausada e continua dali. Os nós já concluídos não rodam de novo (nenhuma chamada ao modelo nem aos sistemas se repete).
- `esteira/armazenamento.py` (`var/esteira.db`, SQLite da biblioteca padrão) é o modelo de leitura da API: pedidos, pendências, acessos confirmados e a trilha. Tudo é gravado antes de a chamada HTTP devolver, e por isso sobrevive ao reinício.
- `POST /pedidos` e `POST /pedidos/{id}/respostas` devolvem quando `runner.run_async` termina: ou o pedido concluiu, ou todos os ramos vivos pararam numa pendência. Um pedido é processado por vez (lock no serviço); um `GET` feito durante o processamento mostra `aguardando_resposta`, porque o contrato só tem três situações.

### Limitações do framework encontradas e contornos

| O que encontramos no ADK 2.16 | Contorno | Onde |
|---|---|---|
| O `JoinNode` só dispara quando **todos** os predecessores concluíram; um ramo de rota não tomada travaria a junção. | Uma junção por rota; `prov_sensiveis` sempre roda e conclui, mesmo na recusa. | `esteira/workflow.py`, `esteira/nos.py::prov_sensiveis` |
| Uma exceção definitiva num nó encerra o workflow e cancela os ramos irmãos que ainda estão escrevendo. | Na última tentativa, a falha volta como dado (`{"ok": false}`); os irmãos terminam e `concluir` marca `falhou`. | `esteira/nos.py::_provisionar` |
| O `RetryConfig` reexecuta o nó inteiro (e a contagem não persiste numa retomada). | Toda escrita é precedida de leitura, então repetir o nó é seguro. | `esteira/sistemas.py` |
| O `BasePlugin` não tem callback de nó, e a saída de um agente não chega ao plugin como saída de nó em todos os casos. | Os fatos que a auditoria exige são gravados explicitamente nos nós, no serviço e no cliente dos sistemas; o plugin complementa. | `esteira/trilha.py`, `esteira/nos.py::conferir` |
| O `LlmAgent` como nó roda em *single turn*: só vê a entrada do nó, e a saída com `output_schema` chega sem as chaves nulas. | `preparar` monta a entrada completa a cada rodada; `conferir` lê com `.get()`. | `esteira/nos.py::preparar`, `conferir` |
| O Runner aceita em silêncio uma segunda `function_response` para uma pausa já respondida. | O 409 é decidido na API, com troca atômica no banco, antes de tocar no Runner. | `esteira/servico.py::Servico.responder`, `esteira/armazenamento.py::marcar_respondida` |
| A resposta humana vira a saída do nó pausado sem validação; e um nó que devolve `RequestInput` não grava `state_delta`. | A API valida o formato antes de retomar; o histórico de perguntas é lido do banco próprio, não do state. | `esteira/servico.py::_validar_resposta`, `esteira/armazenamento.py::historico_perguntas` |
| Saída vazia do modelo vira `output=None` no nó do agente, sem exceção: o `RetryConfig` não dispara. | `conferir` detecta a extração vazia e devolve a rota `repetir` (até duas vezes) antes de perguntar ao RH. | `esteira/nos.py::conferir`, `esteira/workflow.py` |
| `output_schema` junto com ferramentas depende do modelo, e modelos menores devolvem resposta vazia depois de uma ferramenta. | Agente sem ferramentas; MCP por código. | `esteira/agentes.py`, `esteira/diretorio.py` |

---

## Garantias

### Garantia 1: quem decide acesso é a política

**Onde:** `esteira/politica.py::calcular_plano`, chamado em `esteira/nos.py::planejar_admissao`.

```python
camadas = (
    politica.get("todos", {}),
    politica.get("por_time", {}).get(time, {}),
    politica.get("por_nivel", {}).get(nivel, {}),
)
sensiveis = politica.get("sensiveis", {})
...
for chave, sistema in CHAVES.items():
    for recurso in _sem_repetir([r for camada in camadas for r in camada.get(chave, [])]):
        acessos.append(Acesso(sistema=sistema, recurso=recurso, sensivel=recurso in sensiveis.get(chave, [])))
```

**Por que não depende do modelo:** o agente só entrega texto (time como escrito, cargo e nível como ids). `conferir` valida time, cargo e nível no diretório por MCP, e a lista de acessos sai de `dados/politica.json`, lida por `carregar_politica`. O agente não tem ferramenta nenhuma, então não tem como criar, acrescentar ou remover acesso. Nada em `esteira/` importa `nimbus/`. O e-mail sai de `esteira/identidade.py::email_corporativo` (regra 3).

### Garantia 2: nada sensível sem o gestor

**Onde:** `esteira/workflow.py` (aresta `aprovacao → prov_sensiveis`), `esteira/nos.py::aprovacao_gestor` e `prov_sensiveis`, `esteira/servico.py::Servico.responder`.

```python
# esteira/nos.py::_criar_no_provisionar — os prov_* só recebem os não sensíveis
return await _provisionar(ctx, plano.do_sistema(sistema), plano.email, f"prov_{sistema}", TENTATIVAS_PROVISIONAR)

# esteira/nos.py::prov_sensiveis — os sensíveis só são criados com aprovação explícita
aprovado = (node_input or {}).get("aprovado")
if aprovado is not True:
    ...
    return {"ok": True, "no": "prov_sensiveis", "acessos": [], "aprovado": aprovado}
```

- A pendência de aprovação traz `gestor` (nome e e-mail, vindos de `consultar_time` no MCP) e `acessos` (os sensíveis em questão).
- Os não sensíveis são criados enquanto a decisão não chega: o `RequestInput` pausa só o ramo `aprovacao_gestor`.
- Reinício: a sessão do ADK está em `var/esteira-sessoes.db` e a pendência em `var/esteira.db`; depois de subir a API de novo, `GET /pedidos/{id}` mostra a mesma pendência e a resposta retoma o workflow.
- Resposta repetida: `esteira/armazenamento.py::marcar_respondida` faz `UPDATE ... WHERE estado = 'aberta'`; zero linhas = 409, sem chamar o Runner nem os sistemas.

**Por que não depende do modelo:** o que é sensível vem do bloco `sensiveis` da política; a decisão vem do gestor pela API; o caminho até a escrita é uma aresta fixa do grafo.

### Garantia 3: cada acesso acontece uma vez só

**Onde:** `esteira/sistemas.py` (`garantir_conta`, `garantir_time_github`, `garantir_canal`, `garantir_papel`, `_chamar`) e o `RetryConfig` em `esteira/workflow.py::_retentativa`.

Regra: **ler antes de escrever**. Uma escrita que falha nunca é repetida na mesma tentativa; levanta `SistemaInstavel` e o nó é repetido. Na nova tentativa, a leitura mostra o que ficou gravado, inclusive quando o sistema gravou e respondeu 504.

```python
# esteira/sistemas.py::garantir_papel — a nuvem não tem chave de idempotência
if any(a["papel"] == papel for a in await self.atribuicoes_nuvem(chamada, email)):
    return "ja_existia"
await self._chamar(
    chamada, "nuvem", "atribuir_papel", "POST", "/nuvem/papeis",
    {201: "criado"}, json={"email": email, "papel": papel},
)
```

| Sistema | Proteção |
|---|---|
| e-mail | GET antes; 409 na criação conta como sucesso. |
| GitHub | GET antes; PUT idempotente. |
| chat | GET antes e `Idempotency-Key` calculada por `chave_idempotencia_chat(pedido_id, canal, email)`, igual em todas as tentativas. |
| nuvem | Nunca há POST sem GET imediatamente antes. Depois de 504 ou timeout, a próxima tentativa encontra a atribuição e não repete. |

- 503, 5xx, timeout e erro de conexão viram `SistemaInstavel` (`_chamar`); timeout numa escrita é tratado como "talvez gravou", nunca como "não gravou".
- No `prov_sensiveis`, os dois sistemas rodam com `asyncio.gather(..., return_exceptions=True)`, para nenhuma escrita ficar em voo quando o nó é repetido.

**Por que não depende do modelo:** é código puro, e o modelo nem chega perto dos sistemas. Não existe "criar e limpar depois": o registro dos sistemas não mostra nenhum `duplicado`.

### Garantia 4: os quatro sistemas em paralelo

**Onde:** `esteira/workflow.py::criar_workflow`.

```python
(planejar, (prov_email, prov_github, prov_chat, prov_nuvem, aprovacao)),
(aprovacao, prov_sensiveis),
((prov_email, prov_github, prov_chat, prov_nuvem, prov_sensiveis), juntar_admissao, concluir),
```

- A tupla como destino é *fan-out*: o ADK cria uma tarefa asyncio por nó disparado. No registro dos sistemas, as escritas de e-mail, GitHub, chat e nuvem começam quase no mesmo instante e se sobrepõem.
- O `JoinNode` só libera `concluir` quando todos os ramos terminam. O desligamento tem a mesma forma (`levantar_acessos → rev_* → juntar_desligamento`).
- A retentativa é por nó: se o chat falha, só o chat é repetido, e os outros seguem.

**Por que não depende do modelo:** é a estrutura do grafo.

### Garantia 5: desligamento não deixa sobra

**Onde:** `esteira/politica.py::universo_de_recursos`, `esteira/nos.py::levantar_acessos` e `_criar_no_revogar`, `esteira/sistemas.py` (`levantar`, `revogar_conta`, `revogar_time_github`, `revogar_canal`, `revogar_papeis`).

```python
# esteira/sistemas.py::revogar_papeis — só ids da própria pessoa
for atribuicao in await self.atribuicoes_nuvem(chamada, email):
    await self._chamar(
        chamada, "nuvem", "remover_atribuicao", "DELETE", f"/nuvem/papeis/{quote(atribuicao['id'], safe='')}",
        {204: "removido", 404: "nao_encontrado"},
    )
if await self.atribuicoes_nuvem(chamada, email):
    raise SistemaInstavel("nuvem: ainda há atribuições depois da remoção")
```

- A pessoa é conferida no diretório (`consultar_colaborador`) e o e-mail vem de lá.
- O universo de times do GitHub e canais é tudo o que aparece na política, sensíveis inclusive. Cada `rev_*` revoga e **relê** para confirmar; se algo sobrou ou o sistema caiu, o nó é repetido (até 20 tentativas, com espera crescente limitada a 5 s).
- Só recursos filtrados pelo e-mail da pessoa são tocados; na nuvem, só ids devolvidos por `GET /nuvem/papeis?email=`.

**Por que não depende do modelo:** o modelo só identifica o nome; e-mail, universo e revogação vêm do diretório, da política e das leituras dos sistemas.

### Trilha de auditoria

**Onde:** `esteira/armazenamento.py::registrar_trilha` (tabela `trilha` em `var/esteira.db`), `esteira/trilha.py::TrilhaPlugin`, rota `GET /pedidos/{id}/trilha` em `esteira/api.py`.

| Etapa | Quem grava |
|---|---|
| `pedido_recebido` | plugin (`on_user_message_callback`) |
| `modelo`, `modelo_erro` | plugin (`after_model_callback`, `on_model_error_callback`) |
| `pedido_extraido` | `nos.py::conferir` (saída do agente, gravada explicitamente) |
| `consulta_diretorio` | `diretorio.py::Diretorio._chamar` |
| `pedido_conferido` | `nos.py::conferir` |
| `pergunta_rh`, `aprovacao_solicitada` | `nos.py::perguntar_rh`, `aprovacao_gestor` |
| `resposta_rh`, `decisao_gestor` | `servico.py::Servico.responder` |
| `acessos_planejados`, `acessos_levantados` | `nos.py::planejar_admissao`, `levantar_acessos` |
| `chamada_sistema` | `sistemas.py::ClienteSistemas._chamar` (toda requisição, com método, caminho, tentativa, status e resultado: `criado`, `ja_existia`, `removido`, `nao_encontrado`, `indisponivel`, `incerto`, `lido`, `erro`) |
| `tentativa_falhou`, `no_concluido` | plugin (`on_event_callback`) |
| `sensiveis_nao_criados`, `ramo_falhou`, `pedido_concluido`, `pedido_falhou` | `nos.py` e `servico.py` |

Cada item tem `horario`, `etapa` e `detalhe`, em ordem de gravação, e continua disponível depois de reiniciar a API.

### Contrato da API

`esteira/api.py` (rotas) e `esteira/modelos.py::ObjetoPedido`. As três rotas de pedido devolvem sempre os cinco campos (`pedido_id`, `situacao`, `pendencia`, `pedido`, `acessos`).

| Rota | Sucesso | Erros |
|---|---|---|
| `POST /pedidos` `{"texto": "..."}` | 201 | 422 corpo inválido |
| `POST /pedidos/{id}/respostas` `{"pendencia_id": "...", "resposta": {...}}` | 200 | 404 pedido inexistente, 409 pendência inexistente, já respondida ou pedido encerrado, 422 formato da resposta (checados nessa ordem) |
| `GET /pedidos/{id}` | 200 | 404 |
| `GET /pedidos/{id}/trilha` | 200 (lista) | 404 |

- `pendencia` de dado faltante: `{"id", "tipo": "dado_faltante", "mensagem", "campos"}`; responde-se com `{"texto": "..."}`.
- `pendencia` de aprovação: `{"id", "tipo": "aprovacao", "mensagem", "gestor": {"nome", "email"}, "acessos": [{"sistema", "recurso"}]}`; responde-se com `{"aprovado": true}` ou `{"aprovado": false}`.
- `pedido.time`, `cargo` e `nivel` são ids do diretório; o que ainda não se sabe vai como `null`.
- `acessos.criados` e `acessos.revogados`: `{"sistema": "...", "recurso": "..."}` (mais `"sensivel": true` quando for o caso), na ordem em que foram confirmados.

---

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior e [uv](https://docs.astral.sh/uv/).
- Uma chave do Google AI Studio (Gemini).

### Variáveis do `.env`

```bash
cp .env.example .env    # e preencha GOOGLE_API_KEY
```

| Variável | Obrigatória | Padrão | Para quê |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | — | Chave do Google AI Studio. |
| `ESTEIRA_MODELO` | não | `gemini-3.5-flash-lite` | Modelo Gemini do agente `extrator`. |
| `ESTEIRA_PORTA` | não | `8000` | Porta da API. |
| `ESTEIRA_HOST` | não | `127.0.0.1` | Endereço em que a API escuta. |
| `NIMBUS_SISTEMAS_URL` | não | `http://localhost:8100` | Sistemas simulados (o mesmo nome que o `nimbus-verificar` lê). |
| `NIMBUS_DIRETORIO_URL` | não | `http://localhost:8765/mcp` | Diretório MCP. |

O `.env` não é versionado.

### Subir

Três terminais, sempre na raiz do projeto:

```bash
uv sync
uv run nimbus-sistemas     # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio    # terminal 2: diretório MCP em http://localhost:8765/mcp
uv run esteira-api         # terminal 3: a API em http://localhost:8000
```

### Usar

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<id da pendência>", "resposta": {"texto": "É do time de Dados"}}'

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<id da pendência>", "resposta": {"aprovado": true}}'

curl -s localhost:8000/pedidos/<pedido_id>
curl -s localhost:8000/pedidos/<pedido_id>/trilha

uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```

### Arquivos gerados

- `var/esteira.db`: pedidos, pendências, acessos e trilha.
- `var/esteira-sessoes.db`: sessões do ADK (o que permite retomar depois de reiniciar).
- `var/diretorio-consultas.log`: gravado pelo servidor do diretório.

Para começar do zero: pare a API, apague `var/esteira.db*` e `var/esteira-sessoes.db*` e chame `POST /admin/reset` nos sistemas.

### Modelo e cota

- O fluxo completo do avaliador faz cerca de 9 chamadas ao modelo: uma por rodada de leitura do pedido. Conferência no diretório, política, aprovações e provisionamento não chamam o modelo.
- Se o modelo responder 429 ou 5xx, o cliente do Gemini tenta de novo (`HttpRetryOptions` em `esteira/agentes.py::criar_modelo`); se a saída vier fora do schema, o nó do agente é repetido uma vez; se vier vazia, `conferir` manda ler de novo (rota `repetir`, até duas vezes). Se ainda assim falhar, o pedido termina `falhou` sem ter criado nada, porque a leitura do pedido vem antes de qualquer escrita. Nesse caso, abra um pedido novo: a pendência já respondida não é reaberta.
- Por que `gemini-3.5-flash-lite` como padrão: numa medição com 12 pedidos (os do fluxo do avaliador e variações de redação), ele acertou tipo, pessoa, time, cargo e nível em todos, com cerca de 7 s por chamada. O `gemini-3.8-flash` também acertou, mas levou de 2 a 6 minutos por chamada no plano gratuito. No plano gratuito o limite é diário e por modelo (alguns modelos flash aceitam só 20 requisições por dia, contando as respostas 503); para trocar, basta mudar `ESTEIRA_MODELO`.
