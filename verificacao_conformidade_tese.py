import asyncio
import statistics
from datetime import datetime
from html import escape
from pathlib import Path

from dotenv import load_dotenv
from fastmcp import FastMCP
from mcp_documentacao import _busca_pagina_por_palavras_chave
from relatorio_conformidade import (
    badge_status,
    barra_magnitude_html,
    calcular_indice_composto,
    cards_resumo_html,
    cor_por_status,
    cor_serie,
    formatar_moeda,
    gerar_analise_estruturada,
    grade_graficos_html,
    grafico_pequeno_html,
    indice_qualidade_html,
    linha_completude_html,
    lista_html,
    montar_documento_html,
    status_de_percentual,
    tabela_campos_html,
    tabela_generica_html,
    tabela_requisitos_html,
)

# Códigos que aparecem em menos que isso do total de registros (entrada+saida
# combinadas) são sinalizados como "raros" na análise de frequência de CFOP/NCM —
# um jeito puramente estatístico de destacar possíveis erros de lançamento, sem
# depender de uma lista "oficial" de códigos esperados (que não existe como dado
# estruturado, só como texto na documentação).
RARO_LIMIAR_PCT = 1.0

# Abaixo desse z-score (quão longe a loja está da média de registros das demais),
# a loja entra como "possível problema de captura" na comparação entre lojas.
LOJA_OUTLIER_Z = -1.5

# Variação de preço unitário (valor/quantidade) de um produto, mês a mês, acima
# disso vira "atenção" na validação temporal de preço — pode ser reajuste
# legítimo, mas também pode ser erro de lançamento (unidade de medida trocada,
# produto errado, etc.), vale a pena conferir.
VARIACAO_PRECO_LIMIAR_PCT = 30.0

# Quantos produtos entram no gráfico de variação temporal de preço — a tabela
# detalha os 10 produtos de maior valor movimentado, mas 10 linhas no mesmo
# gráfico fica poluído; os 5 de maior valor (não há dado de margem/lucro real
# disponível, então "mais rentável" aqui é aproximado pelo valor movimentado,
# o mesmo critério já usado em todo o resto do relatório) já dão o essencial.
TOP_PRODUTOS_GRAFICO_PRECO = 5

# Nome da tese pro relatório final. "tese_exemplo" é o nome do
# database (detalhe técnico) — quem lê o relatório é tributarista, não precisa
# ver nome de sistema.
NOME_TESE_AMIGAVEL = "Tese Tributária de Exemplo"

# Nem todo cliente tem a coluna chave_nfe na tabela saida, nem todo cliente
# grava a saida já agrupada (alguns preservam uma linha por nota fiscal) — os
# schemas abaixo são exceções conhecidas, cadastradas manualmente conforme
# identificado no levantamento inicial de cada cliente novo.
SCHEMAS_COM_CHAVE_NFE_NA_SAIDA = (
    "cliente_a_9_dw_tese_exemplo",
    "cliente_b_8_dw_tese_exemplo",
)

load_dotenv()

mcp = FastMCP("agente_prompt")

# Prefixo usado pra localizar, via CQL, as páginas desta tese no Confluence
# (ver _busca_pagina_por_palavras_chave) — ajuste pro prefixo real do seu espaço.
PREFIXO_TESE_CONFLUENCE = "TESE"

# Mapeamento do layout documentado desta tese: rótulo do campo (o que aparece
# no relatório final), chave da contagem no resumo SQL (mesmo alias em entrada
# e saida), e se o campo entra no gráfico de barras de completude (Código
# Filial e Mês/Ano ficam só na tabela, igual já era antes).
CAMPOS_LAYOUT = [
    ("Código Filial", "com_loja_id", False),
    ("Mês/Ano", "com_data_movimento", False),
    ("CFOP", "com_cfop", True),
    ("CST", "com_cst", True),
    ("Produto Código", "com_produto_codigo", True),
    ("Produto Descrição", "com_produto_descricao", True),
    ("NCM", "com_ncm", True),
    ("Valor lançado", "com_valor_lancado", True),
    ("Valor desconto", "com_desconto", True),
    ("Quantidade", "com_quantidade", True),
]


def _linha_unica(linhas: list[dict]) -> dict:
    """resumo_entrada/saida e as consultas de lojas órfãs sempre devolvem uma única
    linha agregada (sem GROUP BY) — extrai esse dict, ou {} se a consulta falhou."""
    return linhas[0] if linhas else {}


def _tabela_e_barras(resumo: dict, lojas_orfas: int) -> tuple[list[dict], list[tuple[str, float | None]]]:
    """Monta as linhas da tabela de comparação de campos + as barras de completude,
    100% calculado a partir do resumo SQL — sem depender do LLM pra isso. Não expõe
    nome de tabela/coluna do banco nem de onde cada dado vem: quem lê o relatório
    final entende de tributação, não de banco de dados."""
    total = resumo.get("total_linhas") or 0

    # CNPJ é obtido a partir do cadastro de lojas (não é um dado direto de
    # entrada/saida) — o status depende só de toda loja ter CNPJ identificado.
    # Não é um ponto de ajuste técnico, por isso não detalha "como" no relatório.
    cnpj_ok = lojas_orfas == 0
    linhas = [{
        "campo": "CNPJ",
        "preenchidos_total": "Todas as lojas com CNPJ identificado" if cnpj_ok else f"{lojas_orfas} loja(s) sem CNPJ identificado",
        "pct": None,
        "status": "ok" if cnpj_ok else "nao_conforme",
    }]

    barras = []
    for rotulo, chave, mostrar_barra in CAMPOS_LAYOUT:
        preenchidos = resumo.get(chave)
        pct = (preenchidos / total * 100) if total and preenchidos is not None else None
        # Escreve por extenso ("X de Y registros no período") em vez de "X/Y" —
        # pra não deixar a leitura do "total" ambígua (é o total de registros do
        # período analisado, não do cliente todo).
        preenchidos_fmt = f"{(preenchidos or 0):,}".replace(",", ".")
        total_fmt = f"{total:,}".replace(",", ".")
        linhas.append({
            "campo": rotulo,
            "preenchidos_total": f"{preenchidos_fmt}",
            "pct": pct,
            "status": status_de_percentual(pct) if total else "nao_conforme",
        })
        if mostrar_barra:
            barras.append((rotulo, pct))

    return linhas, barras


def _pareto_produtos(linhas: list[dict], valor_total: float | None) -> tuple[list[list[str]], list[tuple[str, str, float]]]:
    """Análise de concentração (Pareto): top produtos por valor lançado, com %
    do total e % acumulado — calculados contra o `valor_total` real da tabela
    (soma de todas as linhas, já vinda do resumo), não só a soma do top 10."""
    linhas_tabela = []
    barras = []
    acumulado = 0.0
    valores = [float(l.get("valor") or 0) for l in linhas]
    maior = max(valores, default=0.0)
    for l, valor in zip(linhas, valores):
        pct_total = (valor / valor_total * 100) if valor_total else 0.0
        acumulado += pct_total
        descricao = str(l.get("produto_descricao") or l.get("produto_codigo") or "—")
        linhas_tabela.append([
            escape(str(l.get("produto_codigo", "—"))),
            escape(descricao),
            escape(formatar_moeda(valor)),
            f"{pct_total:.1f}%",
            f"{acumulado:.1f}%",
        ])
        pct_barra = (valor / maior * 100) if maior else 0.0
        barras.append((descricao[:28], formatar_moeda(valor), pct_barra))
    return linhas_tabela, barras


def _serie_mensal(linhas: list[dict]) -> tuple[list[list[str]], list[tuple[str, str, float]]]:
    """Tendência mensal: valor lançado, registros e variação % em relação ao mês
    anterior — tudo calculado em Python a partir da consulta agrupada por mês."""
    linhas_tabela = []
    barras = []
    valores = [float(l.get("valor") or 0) for l in linhas]
    maior = max(valores, default=0.0)
    anterior = None
    for l, valor in zip(linhas, valores):
        mes = str(l.get("mes", "—"))
        registros = l.get("registros", 0)
        if anterior:
            variacao_texto = f"{(valor - anterior) / anterior * 100:+.1f}%"
        else:
            variacao_texto = "—"
        linhas_tabela.append([escape(mes), escape(formatar_moeda(valor)), str(registros), variacao_texto])
        pct_barra = (valor / maior * 100) if maior else 0.0
        barras.append((mes, formatar_moeda(valor), pct_barra))
        anterior = valor
    return linhas_tabela, barras


def _frequencia_codigo(linhas: list[dict], chave: str) -> tuple[list[list[str]], float]:
    """Frequência de CFOP/NCM (entrada+saida combinadas), sinalizando como "raro"
    (badge de atenção) qualquer código que apareça em menos de RARO_LIMIAR_PCT% dos
    registros — um jeito estatístico de destacar possível erro de lançamento sem
    depender de uma lista "oficial" de códigos esperados (que não é dado
    estruturado, só texto na documentação). Retorna também o % de registros
    cobertos por códigos NÃO raros, usado no índice de qualidade."""
    total = sum(int(l.get("qtd") or 0) for l in linhas)
    linhas_tabela = []
    registros_nao_raros = 0
    for l in linhas:
        qtd = int(l.get("qtd") or 0)
        pct = (qtd / total * 100) if total else 0.0
        raro = pct < RARO_LIMIAR_PCT
        if not raro:
            registros_nao_raros += qtd
        status_texto = badge_status("atencao", "⚠️ Raro") if raro else badge_status("ok", "Comum")
        linhas_tabela.append([escape(str(l.get(chave, "—"))), str(qtd), f"{pct:.1f}%", status_texto])
    pct_nao_raro = (registros_nao_raros / total * 100) if total else 100.0
    return linhas_tabela, pct_nao_raro


def _comparacao_lojas(linhas: list[dict]) -> tuple[list[list[str]], list[tuple[str, str, float]], float]:
    """Compara volume (registros) e valor por loja; sinaliza como "possível
    problema de captura" (badge de atenção) a loja cujo volume de registros fica
    muito abaixo da média das demais (z-score < LOJA_OUTLIER_Z). Retorna também o
    % de lojas dentro do padrão, usado no índice de qualidade."""
    registros = [float(l.get("registros") or 0) for l in linhas]
    media = statistics.mean(registros) if registros else 0.0
    desvio = statistics.pstdev(registros) if len(registros) > 1 else 0.0

    linhas_tabela = []
    barras = []
    lojas_ok = 0
    valores = [float(l.get("valor") or 0) for l in linhas]
    maior_valor = max(valores, default=0.0)
    for l, reg, valor in zip(linhas, registros, valores):
        z = (reg - media) / desvio if desvio else 0.0
        outlier = z < LOJA_OUTLIER_Z and len(linhas) >= 3
        if not outlier:
            lojas_ok += 1
        nome = str(l.get("loja_fantasia") or l.get("loja_id") or "—")
        status_texto = badge_status("atencao", "⚠️ Volume baixo") if outlier else badge_status("ok", "Normal")
        linhas_tabela.append([escape(nome), str(int(reg)), escape(formatar_moeda(valor)), status_texto])
        pct_barra = (valor / maior_valor * 100) if maior_valor else 0.0
        barras.append((nome, formatar_moeda(valor), pct_barra))
    pct_lojas_ok = (lojas_ok / len(linhas) * 100) if linhas else 100.0
    return linhas_tabela, barras, pct_lojas_ok


def _sql_in_lista(valores: list) -> str:
    """Monta um `IN (...)` seguro pra uma lista de valores vindos do próprio banco
    (escapa aspas simples por segurança — mesmo sendo dado interno, não input de
    usuário direto). Devolve "(NULL)" se a lista vier vazia, pra um `IN` sempre
    válido que não bate em nenhuma linha."""
    if not valores:
        return "(NULL)"
    escapados = [str(v).replace("'", "''") for v in valores]
    return "(" + ", ".join(f"'{v}'" for v in escapados) + ")"


_ORIGEM_TEXTO = {"entrada": "Entrada", "saida": "Saída"}


def _validacao_preco_produtos(linhas: list[dict]) -> list[list[str]]:
    """Preço unitário (valor lançado ÷ quantidade) mês a mês dos produtos mais
    movimentados, sinalizando variação grande em relação ao mês anterior do mesmo
    produto — 100% calculado em Python a partir dos valores já extraídos, sem
    depender do LLM. Agrupa por produto_codigo + origem (entrada/saida) + mês:
    preço de compra (entrada) e preço de venda (saida) são grandezas diferentes,
    então a variação de um nunca é comparada com a do outro. `linhas` já vem
    ordenada cronologicamente dentro de cada grupo produto/origem."""
    por_grupo: dict[tuple[str, str], list[dict]] = {}
    for l in linhas:
        chave = (str(l.get("produto_codigo", "—")), str(l.get("origem", "—")))
        por_grupo.setdefault(chave, []).append(l)

    linhas_tabela = []
    for (codigo, origem), meses in por_grupo.items():
        descricao = str(meses[0].get("produto_descricao") or codigo)
        origem_texto = _ORIGEM_TEXTO.get(origem, origem)
        preco_anterior = None
        for l in meses:
            valor = float(l.get("valor") or 0)
            quantidade = float(l.get("quantidade") or 0)
            preco = valor / quantidade if quantidade else None

            if preco is None:
                variacao_texto = "—"
                status_texto = badge_status("atencao", "⚠️ Sem quantidade")
            elif preco_anterior is None:
                variacao_texto = "—"
                status_texto = badge_status("ok", "Normal")
            else:
                variacao = (preco - preco_anterior) / preco_anterior * 100
                variacao_texto = f"{variacao:+.1f}%"
                atencao = abs(variacao) > VARIACAO_PRECO_LIMIAR_PCT
                status_texto = badge_status("atencao", "⚠️ Variação alta") if atencao else badge_status("ok", "Normal")

            linhas_tabela.append([
                escape(codigo),
                escape(descricao),
                escape(origem_texto),
                escape(str(l.get("mes", "—"))),
                escape(formatar_moeda(preco)) if preco is not None else "—",
                variacao_texto,
                status_texto,
            ])
            if preco is not None:
                preco_anterior = preco

    return linhas_tabela


def _series_preco_produtos(linhas: list[dict]) -> dict[tuple[str, str], tuple[str, list[tuple[str, float]]]]:
    """Preço unitário (valor lançado ÷ quantidade) de cada produto, mês a mês, em
    valor real — sem normalização e sem misturar entrada com saída (preço de
    compra e preço de venda são grandezas diferentes). Produtos de preços muito
    diferentes (ex: R$ 5 e R$ 500) não cabem legíveis compartilhando o mesmo eixo
    Y, por isso cada grupo produto+origem vira seu próprio gráfico pequeno
    (`grafico_pequeno_html`) em vez de um gráfico só com várias linhas. Retorna
    {(código, origem): (nome de exibição, [(mês, preço), ...])}, só com grupos
    que têm pelo menos 2 meses com preço."""
    por_grupo: dict[tuple[str, str], list[dict]] = {}
    for l in linhas:
        chave = (str(l.get("produto_codigo", "—")), str(l.get("origem", "—")))
        por_grupo.setdefault(chave, []).append(l)

    def _chave_mes(mes: str):
        try:
            return datetime.strptime(mes, "%m/%Y")
        except ValueError:
            return datetime.min

    series: dict[tuple[str, str], tuple[str, list[tuple[str, float]]]] = {}
    for (codigo, origem), meses in por_grupo.items():
        descricao = str(meses[0].get("produto_descricao") or codigo)
        origem_texto = _ORIGEM_TEXTO.get(origem, origem)
        nome_exibicao = f"{codigo} — {descricao[:22]} ({origem_texto})"
        pontos = []
        for l in sorted(meses, key=lambda l: _chave_mes(str(l.get("mes", "—")))):
            valor = float(l.get("valor") or 0)
            quantidade = float(l.get("quantidade") or 0)
            preco = valor / quantidade if quantidade else None
            if preco is None:
                continue
            pontos.append((str(l.get("mes", "—")), preco))
        if len(pontos) >= 2:
            series[(codigo, origem)] = (nome_exibicao, pontos)

    return series


@mcp.tool()
async def verificar_conformidade_tese_exemplo(calculo: str, cliente: dict, periodo_final: str, periodo_inicial: str) -> str:
    """
    Específico para a tese tese_exemplo: busca no Confluence o layout
    documentado do relatório (campos esperados nas tabelas tabela_entrada/tabela_saida)
    e verifica se o que foi extraído nas tabelas `tabela_entrada` e `tabela_saida` do
    cliente selecionado está de acordo — completude dos campos documentados, não
    elegibilidade tributária.

    Args:
        calculo: Nome do database da tese no Postgres (deve ser 'tese_exemplo').
        cliente: Dict retornado por listar_clientes (usa nome_fantasia e schema_dw).
    """
    # Import local para evitar import circular — agente_orquestrador.py importa deste
    # arquivo, então só importamos de volta dentro da função, no momento do uso.
    from agente_orquestrador import _postgres_client, _sql_result_rows

    doc_layout = await _busca_pagina_por_palavras_chave(PREFIXO_TESE_CONFLUENCE, "Layout", "Relatório")
    doc_modelo = await _busca_pagina_por_palavras_chave(PREFIXO_TESE_CONFLUENCE, "Modelo de dados")
    doc_requisitos = await _busca_pagina_por_palavras_chave(PREFIXO_TESE_CONFLUENCE, "Regras Gerais")
    doc_regra_exportacao = await _busca_pagina_por_palavras_chave(PREFIXO_TESE_CONFLUENCE, "Exportação")

    schema = cliente["schema_dw"]
    async with _postgres_client(calculo) as client:
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select count(*) as total_linhas, count(loja_id) as com_loja_id, "
                    "count(data_movimento) as com_data_movimento, count(cfop) as com_cfop, "
                    "count(cst) as com_cst, count(ncm) as com_ncm, "
                    "count(produto_codigo) as com_produto_codigo, "
                    "count(produto_descricao) as com_produto_descricao, "
                    "count(valor_lancado) as com_valor_lancado, "
                    "count(desconto) as com_desconto, "
                    "count(quantidade) as com_quantidade, "
                    "count(distinct data_movimento) as meses_distintos, "
                    "count(distinct loja_id) as lojas_distintas, "
                    f"sum(valor_lancado) as valor_total from \"{schema}\".tabela_entrada where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"
                )
            },
        )
        resumo_entrada = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select count(*) as total_linhas, count(loja_id) as com_loja_id, "
                    "count(data_movimento) as com_data_movimento, count(cfop) as com_cfop, "
                    "count(cst) as com_cst, count(ncm) as com_ncm, "
                    "count(produto_codigo) as com_produto_codigo, "
                    "count(produto_descricao) as com_produto_descricao, "
                    "count(valor_lancado) as com_valor_lancado, "
                    "count(desconto) as com_desconto, "
                    "count(quantidade) as com_quantidade, "
                    "count(distinct data_movimento) as meses_distintos, "
                    "count(distinct loja_id) as lojas_distintas, "
                    f"sum(valor_lancado) as valor_total from \"{schema}\".tabela_saida where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"
                )
            },
        )
        resumo_saida = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql", {"sql": f"select distinct ncm, cfop from \"{schema}\".tabela_entrada where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"}
        )
        ncms_entrada = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql", {"sql": f"select distinct ncm, cfop from \"{schema}\".tabela_saida where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"}
        )
        ncms_saida = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql", {"sql": f'select loja_id, loja_fantasia, loja_cnpj from "{schema}".tabela_loja;'}
        )
        lojas = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql", {"sql": f"select  count(*), ncm, cfop,cst,  produto_codigo, loja_id,data_movimento   from \"{schema}\".tabela_saida where  to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY')  group by ncm, cfop, cst, produto_codigo, loja_id,data_movimento  having count(*)> 1;"}
        )
        duplicados_saida = _sql_result_rows(resultado) 

        resultado = await client.call_tool(
            "execute_sql", {"sql": f"select  count(*), ncm, cfop,cst,  produto_codigo, loja_id, data_movimento   from \"{schema}\".tabela_entrada where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') group by ncm , cfop, cst, produto_codigo, loja_id, data_movimento  having count(*)> 1;"}
        )
        duplicados_entradas = _sql_result_rows(resultado) 

        if schema in SCHEMAS_COM_CHAVE_NFE_NA_SAIDA:
            resultado = await client.call_tool(
            "execute_sql", {"sql": f"select count(chave_nfe ) as quantidade_chaves_saida  from \"{schema}\".tabela_saida where  to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"}
            )
            chave_saida = _sql_result_rows(resultado) 
        else:
            resultado = await client.call_tool(
            "execute_sql", {"sql": f"select null as quantidade_chaves_saida;"}
            )
            chave_saida = _sql_result_rows(resultado) 

        # Confere de verdade a integridade do join com tabela_loja (não deixa isso como
        # suposição pro LLM) — loja_id usado em tabela_entrada/tabela_saida que não existe
        # no cadastro de lojas geraria CNPJ nulo se alguém montasse o relatório final via join.
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select count(distinct e.loja_id) as lojas_orfas from "{schema}".tabela_entrada e '
                    f"where not exists (select 1 from \"{schema}\".tabela_loja l where l.loja_id = e.loja_id) and to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"
                )
            },
        )
        lojas_orfas_entrada = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select count(distinct s.loja_id) as lojas_orfas from "{schema}".tabela_saida s '
                    f"where not exists (select 1 from \"{schema}\".tabela_loja l where l.loja_id = s.loja_id) and to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY');"
                )
            },
        )
        lojas_orfas_saida = _sql_result_rows(resultado)

        # --- Consultas agregadas pras 4 análises estatísticas novas (Pareto,
        # série temporal, frequência de CFOP/NCM, comparação entre lojas) — tudo
        # calculado em Python a partir daqui, sem passar pelo LLM. ---
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select produto_codigo as produto_codigo, max(produto_descricao) as produto_descricao, '
                    f'sum(valor_lancado) as valor from "{schema}".tabela_entrada '
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "group by produto_codigo order by valor desc limit 10;"
                )
            },
        )
        pareto_produto_entrada = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select produto_codigo as produto_codigo, max(produto_descricao) as produto_descricao, '
                    f'sum(valor_lancado) as valor from "{schema}".tabela_saida '
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "group by produto_codigo order by valor desc limit 10;"
                )
            },
        )
        pareto_produto_saida = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select data_movimento as mes, sum(valor_lancado) as valor, count(*) as registros '
                    f'from "{schema}".tabela_entrada '
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "group by data_movimento order by to_date(data_movimento, 'MM/YYYY');"
                )
            },
        )
        serie_mensal_entrada = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select data_movimento as mes, sum(valor_lancado) as valor, count(*) as registros '
                    f'from "{schema}".tabela_saida '
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "group by data_movimento order by to_date(data_movimento, 'MM/YYYY');"
                )
            },
        )
        serie_mensal_saida = _sql_result_rows(resultado)

        # Frequência combinada (entrada+saida) de CFOP e NCM — a base da análise de
        # aderência estatística (códigos "raros" sinalizados em Python mais abaixo).
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select cfop, sum(qtd) as qtd from ("
                    f"select cfop as cfop, count(*) as qtd from \"{schema}\".tabela_entrada "
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') group by cfop "
                    "union all "
                    f"select cfop as cfop, count(*) as qtd from \"{schema}\".tabela_saida "
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') group by cfop"
                    ") t group by cfop order by qtd desc;"
                )
            },
        )
        frequencia_cfop = _sql_result_rows(resultado)

        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select ncm, sum(qtd) as qtd from ("
                    f"select ncm as ncm, count(*) as qtd from \"{schema}\".tabela_entrada "
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') group by ncm "
                    "union all "
                    f"select ncm as ncm, count(*) as qtd from \"{schema}\".tabela_saida "
                    f"where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') group by ncm"
                    ") t group by ncm order by qtd desc;"
                )
            },
        )
        frequencia_ncm = _sql_result_rows(resultado)

        # Comparação entre lojas: registros + valor (entrada+saida somados) por
        # loja, via LEFT JOIN a partir do cadastro (pra não perder loja sem
        # movimento em um dos dois lados).
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    f'select l.loja_id, l.loja_fantasia, '
                    "coalesce(e.registros, 0) + coalesce(s.registros, 0) as registros, "
                    "coalesce(e.valor, 0) + coalesce(s.valor, 0) as valor "
                    f'from "{schema}".tabela_loja l '
                    "left join (select loja_id as loja_id, count(*) as registros, sum(valor_lancado) as valor "
                    f"from \"{schema}\".tabela_entrada where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "group by loja_id) e on e.loja_id = l.loja_id "
                    "left join (select loja_id as loja_id, count(*) as registros, sum(valor_lancado) as valor "
                    f"from \"{schema}\".tabela_saida where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "group by loja_id) s on s.loja_id = l.loja_id "
                    "order by valor desc;"
                )
            },
        )
        comparacao_lojas = _sql_result_rows(resultado)

        # Top 10 produtos mais movimentados (entrada+saida combinadas por valor) —
        # base pra validação temporal de preço abaixo. É uma classificação própria,
        # diferente do Pareto de entrada/saida separado da seção 2 (lá são dois
        # rankings por direção; aqui é um só, pelo total movimentado).
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select produto_codigo, max(produto_descricao) as produto_descricao, sum(valor) as valor from ("
                    f"select produto_codigo as produto_codigo, produto_descricao as produto_descricao, valor_lancado as valor "
                    f"from \"{schema}\".tabela_entrada where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "union all "
                    f"select produto_codigo, produto_descricao, valor_lancado "
                    f"from \"{schema}\".tabela_saida where to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY')"
                    ") t group by produto_codigo order by valor desc limit 10;"
                )
            },
        )
        top10_movimentados = _sql_result_rows(resultado)
        codigos_top10 = _sql_in_lista([l["produto_codigo"] for l in top10_movimentados if l.get("produto_codigo") is not None])

        # Preço unitário (valor/quantidade) mês a mês, só pra esses 10 produtos —
        # base da validação temporal de preço. Mantém "origem" (entrada/saida)
        # como parte do agrupamento — preço de compra e preço de venda são
        # grandezas diferentes, não fazem sentido somados/misturados no mesmo preço.
        resultado = await client.call_tool(
            "execute_sql",
            {
                "sql": (
                    "select produto_codigo, max(produto_descricao) as produto_descricao, origem, mes, sum(valor) as valor, sum(quantidade) as quantidade from ("
                    f"select produto_codigo as produto_codigo, produto_descricao as produto_descricao, 'entrada' as origem, data_movimento as mes, valor_lancado as valor, quantidade as quantidade "
                    f"from \"{schema}\".tabela_entrada where produto_codigo in {codigos_top10} and to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY') "
                    "union all "
                    f"select produto_codigo, produto_descricao, 'saida' as origem, data_movimento, valor_lancado, quantidade "
                    f"from \"{schema}\".tabela_saida where produto_codigo in {codigos_top10} and to_date(data_movimento, 'MM/YYYY') between to_date('{periodo_inicial}', 'MM/YYYY') and to_date('{periodo_final}', 'MM/YYYY')"
                    ") t group by produto_codigo, origem, mes order by produto_codigo, origem, to_date(mes, 'MM/YYYY');"
                )
            },
        )
        precos_top10_movimentados = _sql_result_rows(resultado)


    # --- Parte mecânica: tabelas de comparação de campos + barras de completude,
    # calculadas em Python a partir dos resumos SQL — sem passar pelo LLM. ---
    resumo_entrada_linha = _linha_unica(resumo_entrada)
    resumo_saida_linha = _linha_unica(resumo_saida)
    orfas_entrada = _linha_unica(lojas_orfas_entrada).get("lojas_orfas", 0) or 0
    orfas_saida = _linha_unica(lojas_orfas_saida).get("lojas_orfas", 0) or 0

    linhas_entrada, barras_entrada = _tabela_e_barras(resumo_entrada_linha, orfas_entrada)
    linhas_saida, barras_saida = _tabela_e_barras(resumo_saida_linha, orfas_saida)

    # Campos documentados ausentes nas tabelas: se algum campo referenciado nas
    # consultas acima não existisse na tabela do cliente, o SQL já teria falhado
    # antes de chegar aqui — então, chegando até aqui, nenhum campo está ausente.
    campos_ausentes: list[str] = []
    # CNPJ fica de fora daqui — o status dele reflete integridade do join (lojas
    # órfãs), não taxa de preenchimento, e já aparece com o motivo certo na tabela
    # principal.
    campos_com_nulos = [
        f"{origem}: {l['campo']} ({l['pct']:.1f}% preenchido)" if l["pct"] is not None else f"{origem}: {l['campo']} (sem registros no período)"
        for origem, linhas in (("Entrada", linhas_entrada), ("Saída", linhas_saida))
        for l in linhas
        if l["campo"] != "CNPJ" and l["status"] != "ok"
    ]

    # --- As 4 análises estatísticas novas — 100% calculadas em Python a partir das
    # consultas agregadas acima, sem passar pelo LLM. ---
    pareto_entrada_tabela, pareto_entrada_barras = _pareto_produtos(pareto_produto_entrada, resumo_entrada_linha.get("valor_total"))
    pareto_saida_tabela, pareto_saida_barras = _pareto_produtos(pareto_produto_saida, resumo_saida_linha.get("valor_total"))

    serie_entrada_tabela, serie_entrada_barras = _serie_mensal(serie_mensal_entrada)
    serie_saida_tabela, serie_saida_barras = _serie_mensal(serie_mensal_saida)

    freq_cfop_tabela, pct_cfop_nao_raro = _frequencia_codigo(frequencia_cfop, "cfop")
    freq_ncm_tabela, pct_ncm_nao_raro = _frequencia_codigo(frequencia_ncm, "ncm")

    lojas_tabela, lojas_barras, pct_lojas_ok = _comparacao_lojas(comparacao_lojas)

    validacao_preco_tabela = _validacao_preco_produtos(precos_top10_movimentados)

    # top10_movimentados já vem ordenado por valor desc (order by valor desc limit
    # 10) — o gráfico pega só os primeiros TOP_PRODUTOS_GRAFICO_PRECO códigos, um
    # gráfico por produto+origem (entrada e saída são grandezas de preço
    # diferentes, cada uma no seu gráfico); a tabela acima continua com os 10
    # produtos completos. Ordena entrada antes de saída de cada produto, pra ficar
    # fácil comparar as duas lado a lado na grade.
    series_preco_produtos = _series_preco_produtos(precos_top10_movimentados)
    codigos_grafico_preco = [str(l["produto_codigo"]) for l in top10_movimentados[:TOP_PRODUTOS_GRAFICO_PRECO]]
    chaves_grafico_preco = [
        (codigo, origem)
        for codigo in codigos_grafico_preco
        for origem in ("entrada", "saida")
        if (codigo, origem) in series_preco_produtos
    ]
    grafico_preco = grade_graficos_html([
        grafico_pequeno_html(series_preco_produtos[chave][0], series_preco_produtos[chave][1], cor=cor_serie(i))
        for i, chave in enumerate(chaves_grafico_preco)
    ])

    if resumo_entrada_linha:
        total_entradas = resumo_entrada_linha.get("total_linhas")

    else:
        total_entradas = None

    if resumo_saida_linha:
        total_saidas = resumo_saida_linha.get("total_linhas")
    else:
        total_saidas = None

    # --- Índice de qualidade de dados: média ponderada de 4 componentes, todos
    # calculados em Python (nada de estimativa do LLM) — pra ficar auditável, cada
    # componente já apareceu com seu próprio detalhe nas seções acima.
    completude_valores = [l["pct"] for l in linhas_entrada + linhas_saida if l["campo"] != "CNPJ" and l["pct"] is not None]
    completude_media = statistics.mean(completude_valores) if completude_valores else 0.0
    lojas_distintas_total = (resumo_entrada_linha.get("lojas_distintas") or 0) + (resumo_saida_linha.get("lojas_distintas") or 0)
    orfas_total = orfas_entrada + orfas_saida
    integridade_join = 100.0 if orfas_total == 0 else max(0.0, 100.0 * (1 - orfas_total / (lojas_distintas_total or 1)))
    aderencia_cfop_ncm = (pct_cfop_nao_raro + pct_ncm_nao_raro) / 2

    indice_qualidade, componentes_indice = calcular_indice_composto([
        ("Campos preenchidos corretamente", completude_media, 0.4),
        ("Lojas cadastradas corretamente", integridade_join, 0.2),
        ("Códigos CFOP/NCM usuais (poucos raros)", aderencia_cfop_ncm, 0.2),
        ("Lojas com volume de dados parecido entre si", pct_lojas_ok, 0.2),
    ])

    # --- Parte que exige interpretar documentação em texto livre: só isso vai pro
    # LLM, como saída estruturada (nada de HTML, nada de número que já calculamos
    # acima). instrucoes_estaticas é igual pra qualquer cliente desta tese, então
    # entra com prompt caching; dados_dinamicos muda a cada cliente/execução. ---
    instrucoes_estaticas = f"""Você é analista de qualidade de dados. Sua tarefa é avaliar se a extração das
tabelas `tabela_entrada` e `tabela_saida` do cliente informado na mensagem seguinte (tese
tese_exemplo) está de acordo com a documentação abaixo. Você está
checando completude/qualidade da extração — NÃO decida sobre elegibilidade tributária
(isso não está documentado aqui, então não invente critério de elegibilidade).

Os percentuais de completude de cada campo já foram calculados fora daqui (não é sua
tarefa recalculá-los) — seu trabalho é só avaliar o que depende de interpretar a
documentação abaixo: a regra de exportação, os requisitos do relatório, o formato dos
valores de NCM/CFOP amostrados, e uma conclusão geral.

## Documentação do layout esperado (Confluence)
{doc_layout}

## Documentação do modelo de dados (Confluence)
{doc_modelo}

## Requisitos do que deve conter no relatório (Confluence)
{doc_requisitos}

## Regras de como a planilha deve ser exportada (Confluence)
{doc_regra_exportacao}

Ao avaliar:
- regra_exportacao: aponte se a extração permite atender a regra de exportação
documentada, ou o que falta para atender.
- valores_fora_formato: aponte qualquer valor de NCM, CFOP ou outro campo, dentre os
amostrados na mensagem seguinte, que esteja claramente fora do formato/lista esperado
pela documentação. Lista vazia se nenhum.
- requisitos: para cada requisito documentado acima sobre o que deve conter no
relatório, diga se está atendido pelos dados extraídos deste cliente (usando os
resumos e amostras da mensagem seguinte). Verifique também se os NCMs e CFOPs que
retornam do banco são os solicitados nos requisitos das regras gerais.
- conclusao: uma frase dizendo se os dados extraídos estão prontos para virar o
relatório final.

Detalhes:
-Não invente nada que não esteja nos dados (mensagem seguinte) ou na documentação acima;
-Não analise CSTs;
-Utilize uma linguagem que alguém fora do setor de tecnologia possa compreender;
-A verificação entre os valores do banco e SPED não deve ser verificado aqui;
-Você sabe que o CNPJ da filial não está nas tabelas de entradas e saídas (vem via
join com a tabela_loja) — isso já foi conferido separadamente, não é um ponto de ajuste;
-Quem lê o relatório final é tributarista, não entende de tecnologia: nunca mencione
nome de tabela, coluna, banco de dados, schema, join ou qualquer outro detalhe de
como/onde o dado é armazenado ou obtido — fale só se a informação está disponível e
correta em relação ao que a documentação pede."""

    dados_dinamicos = f"""## Dados do cliente
Tese: {calculo}
Cliente: {cliente['nome_fantasia']}
Schema: {schema}
Período analisado: {periodo_inicial} a {periodo_final}

## Resumo real da tabela_entrada (schema {schema})
{resumo_entrada}

## Resumo real da tabela_saida (schema {schema})
{resumo_saida}

## Se tem registros nos duplicados de saídas, há produtos duplicados, portanto, não foi realizado o agrupamento de forma correta conforme regras gerais, exceto para os clientes em SCHEMAS_COM_CHAVE_NFE_NA_SAIDA, que não devem ser salvos de modo agrupado na tabela de saídas
{duplicados_saida}

## Se tem registros nos duplicados de entradas, há produtos duplicados, portanto, não foi realizado o agrupamento de forma correta conforme regras gerais
{duplicados_entradas}

## Se o cliente estiver em SCHEMAS_COM_CHAVE_NFE_NA_SAIDA e o parâmetro for diferente de nulo, comparar se a quantidade de saídas é a mesma da quantidade do chave_saida, se não é nulo já é suficiente pra dizer que os campos de chave e numero de nota existem 
{chave_saida}

## Cadastro de lojas (dimensão, para conferir se CNPJ está disponível via join)
{lojas}

## NCMs e CFOP saídas. Se o CFOP que está na saída não está na lista de CFOP a serem ignoradas nas regras gerais, então está correto ter a CFOP no relatório de saídas
{ncms_saida}

## NCMs e CFOPs entradas. Se o CFOP que está na entrada não está na lista de CFOP a serem ignoradas nas regras gerais, então está correto ter a CFOP no relatório de entradas
{ncms_entrada}

## Integridade do join tabela_entrada/tabela_saida -> tabela_loja (contagem de loja_id sem cadastro correspondente)
Entrada: {orfas_entrada}
Saída: {orfas_saida}

Gere agora a análise para este cliente, no formato estruturado solicitado, usando
somente os dados acima."""

    analise = await gerar_analise_estruturada(
        instrucoes_estaticas,
        dados_dinamicos,
        contexto={
            "cliente": cliente["nome_fantasia"],
            "schema": schema,
            "total_linhas_entrada": resumo_entrada_linha.get("total_linhas"),
            "total_linhas_saida": resumo_saida_linha.get("total_linhas"),
        },
    )

    # --- Monta o HTML final: tabelas/barras calculadas em Python + julgamentos do LLM. ---
    total_campos = len(linhas_entrada) + len(linhas_saida)
    contagem_status = {"ok": 0, "atencao": 0, "nao_conforme": 0}
    for l in linhas_entrada + linhas_saida:
        contagem_status[l["status"]] += 1

    if contagem_status["nao_conforme"] > 0:
        status_geral, status_geral_texto = "nao_conforme", "❌ Não conforme"
    elif contagem_status["atencao"] > 0:
        status_geral, status_geral_texto = "atencao", "⚠️ Atenção"
    else:
        status_geral, status_geral_texto = "ok", "✅ Conforme"

    total_registros = (resumo_entrada_linha.get("total_linhas") or 0) + (resumo_saida_linha.get("total_linhas") or 0)
    valor_total_geral = (resumo_entrada_linha.get("valor_total") or 0) + (resumo_saida_linha.get("valor_total") or 0)

    # --- Cartões de resumo (estilo dashboard) — visão geral antes de entrar nos
    # detalhes de cada seção; tudo já calculado acima, nada novo aqui. ---
    cards_topo = cards_resumo_html([
        ("Período analisado", f"{periodo_inicial} a {periodo_final}", None),
        ("Registros analisados", f"{total_registros:,}".replace(",", "."), None),
        ("Valor total movimentado", formatar_moeda(valor_total_geral), None),
        ("Índice de qualidade de dados", f"{indice_qualidade:.1f}%", cor_por_status(status_de_percentual(indice_qualidade))),
        ("Status geral dos campos", status_geral_texto, cor_por_status(status_geral)),
    ])

    corpo = f"""<h1>Relatório de Conformidade — {NOME_TESE_AMIGAVEL} — {cliente['nome_fantasia']}</h1>
{cards_topo}

<section class="card">
<h2>1. Relação de preenchimento dos campos</h2>
<p>Compara os campos que deveriam estar no relatório, segundo a documentação, com o que foi de fato encontrado nos dados deste cliente — em entrada (compras) e saída (vendas).</p>


<h3>Entrada (compras) - Total {total_entradas} registros </h3>
{tabela_campos_html(linhas_entrada)}

<h3>Saída (vendas) - Total {total_saidas} registros</h3>
{tabela_campos_html(linhas_saida)}
</section>

<section class="card">
<h2>2. Produtos que mais pesam no valor total</h2>
<p>Os 10 produtos que sozinhos representam a maior fatia do valor lançado — útil pra saber onde focar uma conferência manual, já que poucos produtos costumam concentrar a maior parte do valor.</p>
<h3>Entrada — os 10 produtos de maior valor</h3>
{tabela_generica_html(["Código do produto", "Descrição", "Valor lançado", "% do total", "% acumulado até aqui"], pareto_entrada_tabela)}

<h3>Saída — os 10 produtos de maior valor</h3>
{tabela_generica_html(["Código do produto", "Descrição", "Valor lançado", "% do total", "% acumulado até aqui"], pareto_saida_tabela)}
</section>

<section class="card">
<h2>3. Validação temporal de preço dos produtos mais movimentados</h2>
<p>Acompanha o preço unitário (valor lançado ÷ quantidade) dos 10 produtos com maior valor movimentado (somando entrada e saída só pra escolher quais produtos entram aqui) — preço de compra (entrada) e preço de venda (saída) são analisados separadamente, mês a mês, já que são grandezas diferentes. Os gráficos abaixo mostram essa evolução em R$ pros {TOP_PRODUTOS_GRAFICO_PRECO} produtos de maior valor entre esses 10, cada grupo produto/origem na sua própria escala (produtos de preços bem diferentes não caberiam legíveis compartilhando um mesmo eixo); passe o mouse num ponto do gráfico pra ver o preço daquele mês. A tabela abaixo traz o detalhe mês a mês dos 10 produtos; nela, variações acima de {VARIACAO_PRECO_LIMIAR_PCT:.0f}% em relação ao mês anterior do mesmo produto e mesma origem aparecem marcadas como "Variação alta": pode ser um reajuste de preço legítimo, mas também pode ser erro de lançamento (unidade de medida trocada, produto errado, etc.) — vale conferir.</p>
{grafico_preco}
{tabela_generica_html(["Produto", "Descrição", "Origem", "Mês", "Preço unitário", "Variação vs mês anterior", "Status"], validacao_preco_tabela)}
</section>

<section class="card">
<h2>4. Evolução mês a mês</h2>
<h3>Entrada por mês</h3>
{tabela_generica_html(["Mês", "Valor lançado", "Registros", "Variação em relação ao mês anterior"], serie_entrada_tabela)}
{"".join(barra_magnitude_html(rotulo, valor, pct) for rotulo, valor, pct in serie_entrada_barras)}

<h3>Saída por mês</h3>
{tabela_generica_html(["Mês", "Valor lançado", "Registros", "Variação em relação ao mês anterior"], serie_saida_tabela)}
{"".join(barra_magnitude_html(rotulo, valor, pct) for rotulo, valor, pct in serie_saida_barras)}
</section>

<section class="card">
<h2>5. Códigos CFOP e NCM utilizados</h2>
<p>Mostra os códigos de CFOP e NCM encontrados e com que frequência cada um aparece. Códigos usados em menos de {RARO_LIMIAR_PCT:.0f}% dos registros (somando entrada e saída) aparecem marcados como "Raro" — pode ser um sinal de erro de lançamento, mesmo sem existir uma lista fixa do que seria "certo" pra comparar.</p>
<h3>CFOP</h3>
{tabela_generica_html(["CFOP", "Registros", "% do total", "Status"], freq_cfop_tabela)}
<h3>NCM</h3>
{tabela_generica_html(["NCM", "Registros", "% do total", "Status"], freq_ncm_tabela)}
</section>

<section class="card">
<h2>6. Comparação entre lojas</h2>
<p>Lojas com bem menos registros do que as outras aparecem marcadas como possível problema na captura dos dados (por exemplo: loja sem movimento no período, ou falha na extração).</p>
{tabela_generica_html(["Loja", "Registros", "Valor total", "Status"], lojas_tabela)}
</section>

<section class="card">
<h2>7. Regras para exportar o relatório</h2>
{lista_html(analise.regra_exportacao)}
</section>

<section class="card">
<h2>8. Pontos de atenção</h2>
<h3>Campos documentados que não foram encontrados nos dados</h3>
{lista_html(campos_ausentes)}
<h3>Campos com muitos valores em branco</h3>
{lista_html(campos_com_nulos)}
<h3>Valores fora do formato esperado</h3>
{lista_html(analise.valores_fora_formato)}
</section>

<section class="card">
<h2>9. O que o relatório final precisa ter</h2>
{tabela_requisitos_html(analise.requisitos)}
</section>

<section class="card">
<h2>Resumo executivo</h2>
<ul>
<li>Total de campos verificados: {total_campos} ({len(linhas_entrada)} campos em entrada + {len(linhas_saida)} em saída).</li>
<li>Status: {contagem_status["ok"]} ✅ Conforme, {contagem_status["atencao"]} ⚠️ Atenção, {contagem_status["nao_conforme"]} ❌ Não conforme.</li>
<li>{analise.conclusao}</li>
</ul>
</section>

<section class="card">
<h2>Índice de Qualidade de Dados</h2>
{indice_qualidade_html(indice_qualidade, componentes_indice)}
</section>"""

    titulo = f"Relatório de Conformidade — {cliente['nome_fantasia']}"
    html = montar_documento_html(titulo, corpo)

    caminho = Path(__file__).parent / f"relatorio_conformidade_{schema}.html"
    caminho.write_text(html, encoding="utf-8")

    return corpo


async def main():
    from agente_orquestrador import listar_clientes

    calculo = "tese_exemplo"
    clientes = await listar_clientes(calculo)
    print(f"Clientes em '{calculo}':")
    for i, c in enumerate(clientes, 1):
        print(f"  {i}. {c['nome_fantasia']} (id={c['id_cliente']})")
    idx = int(input("\nSelecione o cliente (número): ")) - 1
    cliente = clientes[idx]


    print(f"\nVerificando conformidade para '{cliente['nome_fantasia']}'...\n")
    resultado = await verificar_conformidade_tese_exemplo(calculo, cliente)
    print(resultado)
    print(f"\nRelatório salvo em: relatorio_conformidade_{cliente['schema_dw']}.html")


if __name__ == "__main__":
    asyncio.run(main())
