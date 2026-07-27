"""
API REST que expõe o agente de verificação de conformidade (cálculo/tese, cliente
e período são parâmetros da chamada, em vez de input interativo). Pensada pra
rodar como serviço HTTP num container ECS — ver Dockerfile/entrypoint.sh.

Rodar localmente:
    uvicorn api:app --reload --port 8000

Documentação interativa (Swagger) depois de subir: http://localhost:8000/docs
"""
import logging
import re

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from agente_orquestrador import gerar_relatorio_conformidade, listar_calculos, listar_clientes

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api")

app = FastAPI(
    title="Agente de Conformidade — API",
    description=(
        "Verifica se a extração de dados fiscais (tabelas entrada/saida) está de "
        "acordo com o layout documentado no Confluence, por tese/cálculo, cliente e "
        "período. Tabelas, percentuais e índice de qualidade são calculados em "
        "Python; o LLM só entra pros julgamentos que exigem interpretar documentação "
        "em texto livre."
    ),
    version="1.0.0",
)

_RE_PERIODO = re.compile(r"^(0[1-9]|1[0-2])/\d{4}$")


class ClienteResumo(BaseModel):
    id: int
    nome: str
    schema_dw: str | None
    ativo: bool


class RelatorioConformidadeRequest(BaseModel):
    calculo: str = Field(..., description="Nome do database da tese no Postgres (ex: 'tese_exemplo').", examples=["tese_exemplo"])
    cliente_id: int = Field(..., description="id_cliente do cliente, dentro da tese informada.")
    periodo_inicial: str = Field(..., description="Período inicial, formato MM/YYYY.", examples=["01/2025"])
    periodo_final: str = Field(..., description="Período final, formato MM/YYYY.", examples=["12/2025"])

    @field_validator("periodo_inicial", "periodo_final")
    @classmethod
    def _valida_periodo(cls, v: str) -> str:
        if not _RE_PERIODO.match(v):
            raise ValueError("período deve estar no formato MM/YYYY (ex: '01/2025').")
        return v


class RelatorioConformidadeResponse(BaseModel):
    cliente: str
    cliente_id: int
    schema_dw: str
    periodo_inicial: str
    periodo_final: str
    relatorio_html: str
    arquivo_salvo: str


@app.get("/health", tags=["infra"])
async def health() -> dict:
    """Health check pra load balancer/ECS — não bate em Postgres/Confluence/LLM,
    só confirma que o processo está de pé."""
    return {"status": "ok"}


@app.get("/calculos", response_model=list[str], tags=["catalogo"])
async def obter_calculos() -> list[str]:
    """Lista os cálculos/teses disponíveis (databases do Postgres, exceto os de sistema)."""
    try:
        return await listar_calculos()
    except Exception as e:
        logger.exception("Falha ao listar cálculos")
        raise HTTPException(status_code=502, detail=f"Falha ao consultar o Postgres: {e}") from e


@app.get("/calculos/{calculo}/clientes", response_model=list[ClienteResumo], tags=["catalogo"])
async def obter_clientes(calculo: str) -> list[ClienteResumo]:
    """Lista os clientes cadastrados na tese informada."""
    try:
        clientes = await listar_clientes(calculo)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.exception("Falha ao listar clientes")
        raise HTTPException(status_code=502, detail=f"Falha ao consultar o Postgres: {e}") from e

    return [
        ClienteResumo(
            id=c["id_cliente"],
            nome=c["nome_fantasia"],
            schema_dw=c.get("schema_dw"),
            ativo=not (c.get("oculto") or c.get("bloqueado") or c.get("situacao") not in (None, 1)),
        )
        for c in clientes
    ]


@app.post("/relatorios/conformidade", response_model=RelatorioConformidadeResponse, tags=["relatorios"])
async def criar_relatorio_conformidade(body: RelatorioConformidadeRequest) -> RelatorioConformidadeResponse:
    """
    Gera o relatório de conformidade (extração x layout documentado) pra um
    cliente/tese/período. Roda as consultas SQL, busca a documentação no
    Confluence e chama o LLM só pros julgamentos que exigem interpretar texto
    livre — todo o resto (tabelas, percentuais, índice de qualidade) é calculado
    em Python. Pode levar dezenas de segundos (Postgres + Confluence + LLM).
    """
    try:
        resultado = await gerar_relatorio_conformidade(
            body.calculo, body.cliente_id, body.periodo_inicial, body.periodo_final
        )
    except NotImplementedError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.exception("Falha ao gerar relatório de conformidade")
        raise HTTPException(status_code=502, detail=f"Falha ao gerar o relatório: {e}") from e

    return RelatorioConformidadeResponse(**resultado)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api:app", host="0.0.0.0", port=8000, reload=True)
