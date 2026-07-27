#!/bin/sh
set -e

# A ECS injeta variáveis de ambiente diretamente no container (via task
# definition/Secrets Manager), não como arquivo .env — mas os servidores MCP
# (.mcp.json) são iniciados via `uv run --env-file .env ...`, que falha se esse
# arquivo não existir. Gera um .env mínimo a partir do ambiente atual, só se um
# de verdade não tiver sido montado — assim funciona tanto localmente (com um
# .env real) quanto na ECS (sem precisar mexer no .mcp.json).
if [ ! -f .env ]; then
    printenv | grep -E '^(DATABASE_URI|ANTHROPIC_API_KEY|CONFLUENCE_URL|CONFLUENCE_USERNAME|CONFLUENCE_API_TOKEN|AWS_REGION|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|ATHENA_WORKGROUP|ATHENA_OUTPUT_LOCATION)=' > .env || true
fi

exec uvicorn api:app --host 0.0.0.0 --port 8000
