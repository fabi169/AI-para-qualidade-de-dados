# Agente de conformidade de dados fiscais

Agente que verifica se a extração de dados fiscais de um cliente (tabelas
`tabela_entrada`/`tabela_saida` de um data warehouse) está de acordo com o layout documentado
no Confluence para uma tese tributária. Roda tanto via CLI
interativo quanto como API HTTP (FastAPI), pensada para deploy em container.

> Esta é uma cópia adaptada de um projeto real, publicada como amostra de
> arquitetura. Nomes de cliente, credenciais, hosts, IDs internos de
> documentação e relatórios gerados foram removidos ou substituídos por
> exemplos genéricos — o que resta é a arquitetura (orquestração de agente,
> integração via MCP, geração de relatório) e as regras de negócio do domínio
> tributário em si (CFOP/CST/NCM são códigos públicos da legislação fiscal
> brasileira).

## Ideia geral

- **Nada de dado calculado pelo LLM.** Percentuais de completude, índice de
  qualidade, Pareto, série temporal, comparação entre lojas — tudo é SQL +
  Python determinístico. O LLM só entra para julgamentos que exigem interpretar
  texto livre (a documentação da tese no Confluence): se a extração atende a
  regra de exportação, se os requisitos documentados estão cumpridos, se algum
  valor amostrado foge do formato esperado, e uma conclusão geral. Isso sai
  como saída estruturada (Pydantic), nunca como HTML gerado por prompt.
- **Prompt caching automático.** As instruções estáticas (documentação da
  tese, igual para qualquer cliente) e os dados dinâmicos (do cliente
  específico) são separados de propósito — só a parte estática entra em cache.
- **Custo instrumentado.** Cada chamada ao LLM é registrada (tokens, cache
  hit/miss, custo em USD) em `custo_llm.jsonl` — não versionado.

## Arquitetura

- **[.mcp.json](.mcp.json)** — registra os servidores MCP `postgres`,
  `confluence` e `glue` ([postgres-mcp](https://github.com/crystaldba/postgres-mcp),
  [mcp-atlassian](https://github.com/sooperset/mcp-atlassian),
  [awslabs.aws-dataprocessing-mcp-server](https://github.com/awslabs/mcp/tree/main/src/aws-dataprocessing-mcp-server)),
  todos executados sob demanda via `uv run` — nada para instalar ou manter
  manualmente. Não contém nenhuma credencial; é seguro de versionar.
- **`.env`** (não versionado) — única fonte de credenciais: `DATABASE_URI`
  (Postgres), `CONFLUENCE_URL`/`CONFLUENCE_USERNAME`/`CONFLUENCE_API_TOKEN`
  (Confluence), `AWS_PROFILE`/`AWS_REGION` (Glue/Athena), `ANTHROPIC_API_KEY`.
- **[.env.example](.env.example)** — template versionado, sem segredos.

Essa separação existe porque a interpolação `${VAR}` embutida no `.mcp.json`
do Claude Code não é confiável em todo host — em vez de depender dela, o
próprio `uv` carrega o `.env` antes de subir cada servidor MCP
(`uv run --env-file .env ...`).

## Pré-requisitos

- [`uv`](https://docs.astral.sh/uv/) instalado.
- Python 3.12+.
- Um banco Postgres com um database por tese, cada um com um schema `admin`
  contendo uma tabela `tabela_cliente` (id, nome fantasia, schema do data
  warehouse do cliente, situação) — e, para a tese implementada aqui, tabelas
  `tabela_entrada`/`tabela_saida`/`tabela_loja` no schema do data warehouse de
  cada cliente.
- Um espaço no Confluence com a documentação da tese (layout esperado, regras
  gerais, regra de exportação).

## Configuração

1. Copie `.env.example` para `.env` e preencha com credenciais reais (nunca
   commitar o `.env`).
2. `AWS_PROFILE` deve apontar para um profile já configurado em
   `~/.aws/credentials` — nenhuma chave de acesso fica no `.env` em
   desenvolvimento local.
3. `pip install -r requirements.txt`.

## O que cada servidor MCP expõe

- **postgres-mcp** (`--access-mode=restricted`, leitura): `list_schemas`,
  `list_objects`, `get_object_details`, `execute_sql`, `explain_query`.
- **mcp-atlassian** (`--read-only`): `confluence_search`, `confluence_get_page`,
  `confluence_get_page_children`, `confluence_get_comments`,
  `confluence_get_labels`.
- **awslabs.aws-dataprocessing-mcp-server**: exploração do Glue Data Catalog
  (`manage_aws_glue_databases`, `manage_aws_glue_tables`,
  `manage_aws_glue_partitions`, `manage_aws_glue_connections`) e execução de
  queries no Athena (`manage_aws_athena_query_executions`).

## Módulos

### [agente_orquestrador.py](agente_orquestrador.py)

Ponto de entrada comum: lista os databases do Postgres que são candidatos a
tese, lista os clientes cadastrados na tabela `tabela_cliente` do schema admin
da tese selecionada (só entram na consulta as colunas opcionais que existirem —
nem toda tese tem `situacao`/`oculto`/`bloqueado`), e centraliza
o roteamento por tese em `gerar_relatorio_conformidade` — reaproveitado tanto
pela API quanto pelo CLI (`main()`). Para adicionar uma tese nova, é aqui que
entra o próximo `if calculo == "...":`.

`_sql_result_rows` normaliza `Decimal(...)`/`datetime.date(...)`/
`datetime.datetime(...)` do repr que o postgres-mcp devolve para literais que
`ast.literal_eval` consegue parsear — sem isso, qualquer coluna
`numeric`/`date`/`timestamp` quebrava o parsing.

### [mcp_documentacao.py](mcp_documentacao.py)

Tools de Confluence (`busca_documentacao`, `busca_pagina_confluence`) e
`_busca_pagina_por_palavras_chave`: localiza, via CQL, a página cujo título
começa com um prefixo de tese e contém todas as palavras-chave informadas —
a documentação é sempre buscada em tempo de execução, sem depender de IDs de
página fixados no código.

### [verificacao_conformidade_tese.py](verificacao_conformidade_tese.py)

Implementação da tese `tese_exemplo`:
`verificar_conformidade_tese_exemplo(calculo, cliente,
periodo_final, periodo_inicial)` busca no Confluence o layout documentado do
relatório final e compara contra o que existe de fato nas tabelas
`tabela_entrada`/`tabela_saida` do cliente — completude de cada campo do
layout, se CNPJ está disponível (via join com `tabela_loja`, cuja integridade
é checada com uma query própria, não deixada como suposição do LLM), duplicidade de lançamentos, e
quatro análises estatísticas adicionais 100% calculadas em Python:

- **Pareto de produtos** — concentração de valor lançado.
- **Frequência de CFOP/NCM** — códigos usados em menos de `RARO_LIMIAR_PCT`%
  dos registros são sinalizados como possível erro de lançamento.
- **Comparação entre lojas** — lojas com volume de registros muito abaixo da
  média (z-score < `LOJA_OUTLIER_Z`) são sinalizadas.
- **Validação temporal de preço** — variação de preço unitário mês a mês acima
  de `VARIACAO_PRECO_LIMIAR_PCT`% vira alerta.

`SCHEMAS_COM_CHAVE_NFE_NA_SAIDA` é um exemplo de exceção cadastrada
manualmente por cliente (nem todo cliente tem a mesma estrutura de colunas ou
grava a saída já agrupada) — os valores no código são placeholders.

O LLM só interpreta os números já calculados e a documentação em texto livre;
não decide sobre elegibilidade tributária (não documentada) nem recalcula
nada. O prompt reforça explicitamente para não vazar nome de tabela/coluna/
schema no relatório final — quem lê é tributarista, não tecnologia.

### [relatorio_conformidade.py](relatorio_conformidade.py)

Módulo compartilhado, reaproveitável entre teses: monta o HTML do relatório
(CSS, cartões de resumo, tabelas, gráficos SVG sem dependência externa, índice
de qualidade composto), chama o LLM só para os julgamentos estruturados
(`AnaliseConformidade`), e registra tokens/custo de cada chamada em
`custo_llm.jsonl`.

### [api.py](api.py)

Expõe o agente como serviço HTTP — cálculo/tese, cliente e período são
parâmetros da chamada, em vez de input interativo.

```bash
uvicorn api:app --reload --port 8000
```

Documentação interativa (Swagger): http://localhost:8000/docs

| Método | Rota | Descrição |
|---|---|---|
| GET | `/health` | Health check (load balancer/ECS) — não bate em Postgres/Confluence/LLM. |
| GET | `/calculos` | Lista os cálculos/teses disponíveis. |
| GET | `/calculos/{calculo}/clientes` | Lista os clientes cadastrados na tese informada. |
| POST | `/relatorios/conformidade` | Gera o relatório de conformidade. Corpo: `{"calculo": "...", "cliente_id": 1, "periodo_inicial": "01/2025", "periodo_final": "12/2025"}`. |

Hoje só a tese `tese_exemplo` está implementada — outra tese
retorna `400` com mensagem clara.

## Deploy (ECS)

- **[Dockerfile](Dockerfile)** — imagem baseada em `python:3.12-slim`;
  pré-aquece o cache do `uv` no build para não depender do PyPI a cada cold
  start em produção. `COPY` explícito por arquivo (não `COPY . .`), para nunca
  embutir `.env` ou relatório de cliente na imagem.
- **[entrypoint.sh](entrypoint.sh)** — a ECS injeta credenciais como variáveis
  de ambiente (task definition/Secrets Manager), não como arquivo `.env`; mas
  os servidores MCP são iniciados via `uv run --env-file .env ...`, que falha
  se esse arquivo não existir. O entrypoint gera um `.env` mínimo a partir do
  ambiente do container, só se um de verdade não tiver sido montado.
- **Variáveis esperadas na task definition**: `DATABASE_URI`,
  `ANTHROPIC_API_KEY`, `CONFLUENCE_URL`, `CONFLUENCE_USERNAME`,
  `CONFLUENCE_API_TOKEN`, `AWS_REGION`, `ATHENA_WORKGROUP`,
  `ATHENA_OUTPUT_LOCATION`. **Não** use `AWS_PROFILE` na ECS — deixe o SDK da
  AWS resolver credenciais via Task Role (IAM); se preferir uma chave
  explícita, `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`/`AWS_SESSION_TOKEN`
  também são repassadas pelo entrypoint.
- **Health check do target group/ALB**: aponte para `GET /health`.
- **Timeout**: cada chamada de `/relatorios/conformidade` roda várias
  consultas SQL + busca no Confluence + uma chamada ao LLM — pode levar
  dezenas de segundos. Ajuste o idle timeout do ALB (padrão 60s) se notar erro
  504 em clientes com período grande.

## Verificando

Após abrir o projeto no Claude Code, rode `/mcp` para conferir se os
servidores `postgres`, `confluence` e `glue` conectaram com sucesso.
