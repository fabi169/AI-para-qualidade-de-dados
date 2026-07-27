import asyncio
import json
import re
from pathlib import Path

from dotenv import load_dotenv
from fastmcp import Client, FastMCP
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage

load_dotenv()

mcp = FastMCP("agente_prompt")


def _confluence_client() -> Client:
    """Abre um client MCP para o servidor confluence-mcp usando a mesma config do .mcp.json."""
    mcp_config_path = Path(__file__).parent / ".mcp.json"
    with open(mcp_config_path, encoding="utf-8") as f:
        config = json.load(f)
    return Client({"mcpServers": {"confluence": config["mcpServers"]["confluence"]}})


@mcp.tool()
async def busca_documentacao(tese: str) -> str:
    """
    Busca a documentação referente à tese que deve ser analisada.
    Com base nessas regras de negócio serão realizadas as inferências se o que está sendo
    entregue está de acordo com as regras de negócio.

    Args:
        tese: Nome da tese cuja documentação de regra de negócio deve ser buscada no Confluence.
    """
    async with _confluence_client() as client:
        result = await client.call_tool("confluence_search", {"query": tese})
    return "\n".join(block.text for block in result.content if hasattr(block, "text"))


@mcp.tool()
async def busca_pagina_confluence(page_id: str) -> str:
    """
    Busca o conteúdo completo de uma página específica do Confluence pelo ID
    (o id vem, por exemplo, do resultado de busca_documentacao).

    Args:
        page_id: ID da página no Confluence.
    """
    async with _confluence_client() as client:
        result = await client.call_tool("confluence_get_page", {"page_id": page_id})
    return "\n".join(block.text for block in result.content if hasattr(block, "text"))


def _cql_escape(valor: str) -> str:
    """Prepara `valor` para entrar num termo `title ~ "..."` do CQL: troca hífen
    isolado por espaço (o parser do Confluence trata " - " como operador e a busca
    fuzzy não retorna nada com ele) e escapa barra invertida/aspas dupla antes de
    colocar dentro da string delimitada por aspas duplas."""
    sem_hifen = re.sub(r"\s-\s", " ", valor)
    return sem_hifen.replace("\\", "\\\\").replace('"', '\\"')


async def _busca_pagina_por_palavras_chave(prefix_tese: str, *palavras_chave: str) -> str:
    """Busca no Confluence, via CQL, a página cujo título começa com `prefix_tese`
    (prefixo dinâmico de cada tese, ex: "TESE", "XPTO") e contém todas as
    `palavras_chave` informadas.

    O filtro de prefixo + palavras-chave já vai embutido na query (`title ~ "..."`
    combinados com AND) em vez de trazer todas as páginas do prefixo e filtrar em
    Python — do contrário, como confluence_search limita o total de resultados
    (default 10), a página procurada pode ficar de fora do lote retornado assim que
    o espaço da tese crescer além desse limite, mesmo tendo o prefixo e a
    palavra-chave certos no título.

    Assim a documentação é sempre buscada em tempo de execução, sem depender de
    IDs de página fixados no código, e permite localizar documentos específicos
    dentro de um mesmo prefixo de tese (ex: apenas a página de "Layout").
    """
    condicoes = [f'title ~ "{_cql_escape(prefix_tese)}"'] + [
        f'title ~ "{_cql_escape(palavra)}"' for palavra in palavras_chave
    ]
    cql = " AND ".join(condicoes)

    resultado_busca = await busca_documentacao(cql)
    paginas = json.loads(resultado_busca)

    # O title~ do CQL é fuzzy (stemming/variações), então confere de novo aqui o
    # prefixo exato e todas as palavras-chave literalmente no título, como segunda
    # camada de garantia contra falso positivo.
    pagina = next(
        (
            p for p in paginas
            if p["title"].startswith(prefix_tese)
            and all(palavra.lower() in p["title"].lower() for palavra in palavras_chave)
        ),
        None,
    )

    if pagina is None:
        raise ValueError(
            f'Nenhuma página do Confluence com título iniciando em "{prefix_tese}" '
            f"e contendo as palavras-chave {palavras_chave!r} foi encontrada."
        )
    return await busca_pagina_confluence(pagina["id"])


