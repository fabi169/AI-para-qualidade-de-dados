import ast
import asyncio
import json
import os
import re
import time
from pathlib import Path

from dotenv import load_dotenv
from fastmcp import Client, FastMCP

load_dotenv()

mcp = FastMCP("agente_orquestrador")

MCP_CONFIG_PATH = Path(__file__).parent / ".mcp.json"

# Databases do Postgres que nunca são uma tese (schema admin/cliente não existe nelas).
DATABASES_SISTEMA = {"postgres", "rdsadmin", "template0", "template1"}



def _mcp_server_config(nome: str) -> dict:
    with open(MCP_CONFIG_PATH, encoding="utf-8") as f:
        config = json.load(f)
    return config["mcpServers"][nome]


def _postgres_client(database: str | None = None) -> Client:
    """Client MCP para o servidor postgres-mcp. Se `database` for informado, troca
    o dbname da DATABASE_URI (mesmo host/porta/usuário/senha), já que cada tese vive
    em um database próprio no mesmo servidor Postgres."""
    server = _mcp_server_config("postgres")
    if database is None:
        return Client({"mcpServers": {"postgres": server}})

    database_uri = os.environ["DATABASE_URI"]
    database_uri_tese = re.sub(r"/[^/]+$", f"/{database}", database_uri)
    server_tese = {**server, "env": {**server.get("env", {}), "DATABASE_URI": database_uri_tese}}
    return Client({"mcpServers": {"postgres": server_tese}})


def _glue_client() -> Client:
    return Client({"mcpServers": {"glue": _mcp_server_config("glue")}})


_RE_DECIMAL = re.compile(r"Decimal\('([^']*)'\)")
_RE_DATE = re.compile(r"datetime\.date\((\d+), (\d+), (\d+)\)")
_RE_DATETIME = re.compile(r"datetime\.datetime\((\d+), (\d+), (\d+)(?:, (\d+), (\d+)(?:, (\d+))?)?[^)]*\)")


def _sql_result_rows(result) -> list[dict]:
    """postgres-mcp devolve o resultado como repr() de uma lista de dicts Python
    (aspas simples), não como JSON — por isso ast.literal_eval em vez de json.loads.
    Só que colunas numeric/date/timestamp viram Decimal(...)/datetime.date(...)/
    datetime.datetime(...) no repr, e literal_eval não aceita chamada de função —
    por isso normaliza pra literais puros (número, string ISO) antes de parsear."""
    text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
    if not text.strip().startswith("["):
        return []
    text = _RE_DECIMAL.sub(r"\1", text)
    text = _RE_DATE.sub(lambda m: f"'{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d}'", text)
    text = _RE_DATETIME.sub(
        lambda m: f"'{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d} "
        f"{int(m[4] or 0):02d}:{int(m[5] or 0):02d}:{int(m[6] or 0):02d}'",
        text,
    )
    return ast.literal_eval(text)


def _glue_result_json(result) -> dict:
    """O awslabs.aws-dataprocessing-mcp-server devolve uma linha de texto tipo
    "Successfully ..." seguida do JSON — por isso pega só a partir do primeiro '{'."""
    text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
    return json.loads(text[text.index("{"):])


# --- 1. Listar cálculos (teses) disponíveis ---
@mcp.tool()
async def listar_calculos() -> list[str]:
    """
    Lista os databases do Postgres que são candidatos a "cálculo"/tese (todo database
    do servidor, exceto os de sistema). A confirmação de que o database realmente tem
    a estrutura admin/cliente esperada só acontece ao selecioná-lo (ver listar_clientes).
    """
    async with _postgres_client() as client:
        result = await client.call_tool(
            "execute_sql",
            {"sql": "select datname from pg_database where datistemplate = false order by 1;"},
        )
    databases = [row["datname"] for row in _sql_result_rows(result)]
    return [db for db in databases if db not in DATABASES_SISTEMA]


# --- 2. Listar clientes do cálculo selecionado ---
@mcp.tool()
async def listar_clientes(calculo: str) -> list[dict]:
    """
    Lista os clientes cadastrados na tabela `tabela_cliente` do schema admin do
    database do cálculo selecionado, incluindo o schema Athena (schema_dw) de
    cada um.

    Args:
        calculo: Nome do database da tese (um dos valores retornados por listar_calculos).
    """
    async with _postgres_client(calculo) as client:
        result = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select table_schema from information_schema.tables "
                    "where table_name = 'tabela_cliente' order by table_schema limit 1;"
                )
            },
        )
        schemas = _sql_result_rows(result)
        if not schemas:
            raise ValueError(
                f"Não encontrei tabela 'tabela_cliente' em nenhum schema do database '{calculo}'. "
                "Confirme se esse database é realmente uma tese, e se o usuário do "
                "DATABASE_URI tem permissão de leitura nele."
            )
        schema_admin = schemas[0]["table_schema"]

        result = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select column_name from information_schema.columns "
                    f"where table_schema = '{schema_admin}' and table_name = 'tabela_cliente';"
                )
            },
        )
        colunas_existentes = {row["column_name"] for row in _sql_result_rows(result)}

        # id_cliente, nome_fantasia e schema_dw são o contrato mínimo entre
        # teses; os demais variam (nem toda tese tem situação/oculto/bloqueio) e só
        # entram na consulta se existirem — evita "column does not exist" entre teses.
        colunas_opcionais = ["situacao", "oculto", "bloqueado"]
        colunas = ["id_cliente", "nome_fantasia", "schema_dw"] + [
            c for c in colunas_opcionais if c in colunas_existentes
        ]

        result = await client.call_tool(
            "execute_sql",
            {"sql": f'select {", ".join(colunas)} from "{schema_admin}".tabela_cliente order by nome_fantasia;'},
        )
        return _sql_result_rows(result)


async def _rodar_rds(calculo: str, titulo: str, sql: str) -> dict:
    async with _postgres_client(calculo) as client:
        result = await client.call_tool("execute_sql", {"sql": sql})
    return {"consulta": titulo, "linhas": _sql_result_rows(result)}


async def buscar_cliente(calculo: str, cliente_id: int) -> dict:
    """Busca um cliente específico pelo id dentro do cálculo/tese informado — usado
    pela API, que recebe só o id (não dá pra passar o dict completo por HTTP)."""
    clientes = await listar_clientes(calculo)
    for c in clientes:
        if c["id_cliente"] == cliente_id:
            return c
    raise ValueError(f"Cliente com id {cliente_id} não encontrado na tese '{calculo}'.")


# --- 3. Gerar o relatório de conformidade do cálculo/cliente/período selecionado ---
# Ponto de entrada único, reaproveitado tanto pelo CLI (main() abaixo) quanto pela
# API (api.py) — centraliza aqui o roteamento por tese, em vez de duplicar em cada
# lugar que chama isso. Hoje só tese_exemplo está implementada;
# outras teses devem ganhar seu próprio módulo de verificação e uma entrada aqui.
async def gerar_relatorio_conformidade(calculo: str, cliente_id: int, periodo_inicial: str, periodo_final: str) -> dict:
    cliente = await buscar_cliente(calculo, cliente_id)
    if not cliente.get("schema_dw"):
        raise ValueError(f"Cliente '{cliente['nome_fantasia']}' não tem schema DW configurado — não é possível rodar as consultas.")

    if calculo == "tese_exemplo":
        # Import local para evitar import circular — verificacao_conformidade_tese.py
        # importa deste arquivo, então só importamos de volta dentro da função, no
        # momento do uso.
        from verificacao_conformidade_tese import verificar_conformidade_tese_exemplo

        relatorio_html = await verificar_conformidade_tese_exemplo(
            calculo, cliente, periodo_final, periodo_inicial
        )
    else:
        raise NotImplementedError(f"A tese '{calculo}' ainda não tem verificação de conformidade implementada.")

    return {
        "cliente": cliente["nome_fantasia"],
        "cliente_id": cliente["id_cliente"],
        "schema_dw": cliente["schema_dw"],
        "periodo_inicial": periodo_inicial,
        "periodo_final": periodo_final,
        "relatorio_html": relatorio_html,
        "arquivo_salvo": f"relatorio_conformidade_{cliente['schema_dw']}.html",
    }


async def main():
    print("=== Análises ===\n")

    #Listar cálculos
    calculos = await listar_calculos()
    print("Cálculos disponíveis:")
    for i, calc in enumerate(calculos, 1):
        print(f"  {i}. {calc}")
    idx = int(input("\nSelecione o cálculo (número): ")) - 1
    calculo = calculos[idx]

    #Listar clientes
    clientes = await listar_clientes(calculo)
    print(f"\nClientes em '{calculo}':")
    for i, c in enumerate(clientes, 1):
        aviso = ""
        if c.get("oculto") or c.get("bloqueado") or c.get("situacao") != 1:
            aviso = "  [oculto/bloqueado/inativo]"
        if not c.get("schema_dw"):
            aviso += "  [sem schema DW configurado]"
        print(f"  {i}. {c['nome_fantasia']} (id={c['id_cliente']}){aviso}")
    idx = int(input("\nSelecione o cliente (número): ")) - 1
    cliente = clientes[idx]
    periodo_inicial = input("\nInforme o período inicial que gostaria de analisar (FORMATO MM/YYYY): ")
    periodo_final = input("\nInforme o período final que gostaria de analisar (FORMATO MM/YYYY): ")

    if not cliente.get("schema_dw"):
        print("\nEsse cliente não tem schema DW configurado — não é possível rodar as consultas.")
        return

    print(f"\nVerificando conformidade com o Confluence para '{cliente['nome_fantasia']}'...\n")
    try:
        resultado = await gerar_relatorio_conformidade(calculo, cliente["id_cliente"], periodo_inicial, periodo_final)
    except NotImplementedError as e:
        print(f"\n{e}")
        return
    print(resultado["relatorio_html"])
    print(f"\nRelatório salvo em: {resultado['arquivo_salvo']}")


if __name__ == "__main__":
    asyncio.run(main())
