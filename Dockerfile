# Imagem da API do agente de conformidade, pra rodar como serviço HTTP num
# container ECS. Cálculo/tese, cliente e período são parâmetros da chamada HTTP
# (ver api.py) — nada de input interativo.

FROM python:3.12-slim

WORKDIR /app

# Dependências Python da própria API.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pré-aquece o cache do `uv` com os servidores MCP usados via `uv run --with ...`
# (ver .mcp.json) — sem isso, a primeira chamada de cada tool em produção pagaria
# o custo de baixar e resolver esses pacotes do PyPI a cada vez que o container
# subisse (a ECS não persiste esse cache entre deploys/reinícios). O `|| true`
# é seguro: o que importa é o `uv` já ter resolvido/cacheado o pacote antes de
# tentar rodar — se o comando em si falhar (ex: por falta de credencial/flag),
# o cache já foi populado de qualquer forma.
ENV UV_CACHE_DIR=/opt/uv-cache
RUN uv run --with postgres-mcp postgres-mcp --help > /dev/null 2>&1 || true \
 && uv run --with mcp-atlassian mcp-atlassian --help > /dev/null 2>&1 || true \
 && uv run --with awslabs.aws-dataprocessing-mcp-server awslabs.aws-dataprocessing-mcp-server --help > /dev/null 2>&1 || true

# Só o código da aplicação — nunca .env, nunca os relatórios .html gerados
# (dados de clientes), nunca rascunhos/.venv/__pycache__. COPY explícito por
# arquivo, não `COPY . .`, de propósito.
COPY api.py agente_orquestrador.py mcp_documentacao.py verificacao_conformidade_tese.py relatorio_conformidade.py ./
COPY .mcp.json ./
COPY entrypoint.sh ./
RUN chmod +x entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
