"""
Módulo compartilhado para relatórios de conformidade (extração x layout documentado),
reaproveitável entre teses. Cada tese (ex: verificacao_conformidade_tese.py) fornece
só o que é específico dela — SQL, mapeamento de campos do próprio layout, documentação —
e usa as peças daqui pra montar o relatório final:

- Toda a parte mecânica (percentuais de completude, status, tabelas, barras) é
  calculada em Python a partir dos dados já extraídos — não passa pelo LLM.
- O LLM só é chamado pra julgamentos que exigem interpretar documentação em texto
  livre (regra de exportação, requisitos, formato de valores, conclusão), e devolve
  isso como saída estruturada (AnaliseConformidade) em vez de HTML — mais barato e
  sem risco de tag malformada.
- `gerar_analise_estruturada` já separa instruções estáticas (documentação, iguais
  pra qualquer cliente da mesma tese — marcadas com prompt caching) dos dados
  dinâmicos (do cliente específico), e desliga o "thinking" (a tarefa não exige
  raciocínio profundo).
"""

import json
import time
from html import escape
from pathlib import Path

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

# --- Instrumentação de custo/tokens ---
# Preços do Sonnet 5 vigentes (tabela promocional até 2026-08-31 — ajustar aqui
# quando o preço normal ($3/$15) voltar a valer). cache_read ~0.1x e
# cache_creation ~1.25x (TTL de 5 min) do preço de input, por definição da API.
_PRECO_INPUT_POR_MTOK = 2.00
_PRECO_OUTPUT_POR_MTOK = 10.00
_PRECO_CACHE_READ_POR_MTOK = 0.20
_PRECO_CACHE_CREATION_POR_MTOK = 2.50

_LOG_CUSTO = Path(__file__).parent / "custo_llm.jsonl"


def _registrar_uso(resposta, contexto: dict) -> dict:
    """Registra tokens/custo de uma chamada em custo_llm.jsonl (append), junto do
    contexto informado (cliente, schema, registros etc). Não deixa falha de log
    quebrar o fluxo principal — é só observabilidade."""
    usage = getattr(resposta, "usage_metadata", None) or {}
    input_tokens = usage.get("input_tokens", 0) or 0
    output_tokens = usage.get("output_tokens", 0) or 0
    detalhes = usage.get("input_token_details", {}) or {}
    cache_read = detalhes.get("cache_read", 0) or 0
    # Quando a chamada CRIA o cache (em vez de só ler), o langchain_anthropic zera
    # "cache_creation" de propósito e move a contagem real pra
    # ephemeral_5m_input_tokens/ephemeral_1h_input_tokens (ver
    # langchain_anthropic.chat_models._create_usage_metadata) — sem checar isso
    # aqui, a chamada que cria o cache aparecia com cache_creation=0 (subfaturada).
    cache_creation = (
        detalhes.get("cache_creation", 0)
        or detalhes.get("ephemeral_5m_input_tokens", 0)
        or detalhes.get("ephemeral_1h_input_tokens", 0)
        or 0
    )
    # usage_metadata.input_tokens do langchain já inclui cache_read + cache_creation
    # (ver langchain_anthropic._create_usage_metadata) — subtrai pra achar a parte
    # cobrada a preço cheio.
    input_preco_cheio = max(0, input_tokens - cache_read - cache_creation)

    custo_usd = (
        input_preco_cheio / 1_000_000 * _PRECO_INPUT_POR_MTOK
        + cache_read / 1_000_000 * _PRECO_CACHE_READ_POR_MTOK
        + cache_creation / 1_000_000 * _PRECO_CACHE_CREATION_POR_MTOK
        + output_tokens / 1_000_000 * _PRECO_OUTPUT_POR_MTOK
    )

    registro = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        **contexto,
        "input_tokens_total": input_tokens,
        "input_tokens_preco_cheio": input_preco_cheio,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
        "output_tokens": output_tokens,
        "custo_usd": round(custo_usd, 6),
    }
    try:
        with open(_LOG_CUSTO, "a", encoding="utf-8") as f:
            f.write(json.dumps(registro, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return registro

# --- CSS compartilhado com os demais relatórios do projeto (mesma identidade visual
# usada em analise_exploratoria_apuracao.py) ---
CSS = """
.relatorio-root {
  --surface-1: #fcfcfb; --page: #f9f9f7; --text-primary: #0b0b0b;
  --text-secondary: #52514e; --text-muted: #898781; --gridline: #e1e0d9;
  --border: rgba(11,11,11,0.10);
  font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  background: var(--page); color: var(--text-primary);
}
@media (prefers-color-scheme: dark) {
  .relatorio-root {
    --surface-1: #1a1a19; --page: #0d0d0d; --text-primary: #ffffff;
    --text-secondary: #c3c2b7; --text-muted: #898781; --gridline: #2c2c2a;
    --border: rgba(255,255,255,0.10);
  }
}
.relatorio-root { padding: 24px; max-width: 1120px; margin: 0 auto; }
h1 { font-size: 24px; margin-bottom: 4px; }
h2 { font-size: 16px; margin: 0 0 8px; }
h3 { font-size: 13px; margin: 20px 0 8px; color: var(--text-secondary); }
.subtitle { color: var(--text-secondary); font-size: 13px; margin-bottom: 24px; }

/* Cartões de resumo (estilo dashboard) — visão geral no topo do relatório. */
.dash-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin: 20px 0 28px; }
.dash-card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
.dash-card-label { font-size: 11px; color: var(--text-muted); text-transform: uppercase; letter-spacing: .03em; margin-bottom: 6px; }
.dash-card-valor { font-size: 22px; font-weight: 700; }

/* Cada seção numerada vira um cartão — dá a divisão visual de um dashboard em
vez de um documento corrido. */
section.card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 12px; padding: 22px 26px; margin-bottom: 20px; }
section.card h2 { margin-top: 0; }
section.card > p:first-of-type { margin-top: 0; }

/* Gráfico de linha (SVG puro, sem lib externa) — eixo Y no valor real (não
normalizado), por isso cada série ganha seu próprio gráfico pequeno ("small
multiples") em vez de dividir um eixo só entre séries de escalas diferentes. */
.grafico-eixo { font-size: 9px; fill: var(--text-muted); }
.grafico-area { opacity: 0.15; }
.grafico-mini-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; margin: 8px 0 4px; }
.grafico-mini-card { border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px 6px; }
.grafico-mini-titulo { font-size: 12px; color: var(--text-secondary); font-weight: 600; margin-bottom: 2px; }
.grafico-mini-valor { font-size: 13px; font-weight: 700; text-align: right; margin-top: -6px; }

table { width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 12px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--gridline); }
th { color: var(--text-secondary); font-weight: 600; }
.status-ok { color: #1baf7a; font-weight: 600; }
.status-atencao { color: #fab219; font-weight: 600; }
.status-nao-conforme { color: #d03b3b; font-weight: 600; }
.compl-row { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 13px; }
.compl-label { flex: 0 0 160px; color: var(--text-secondary); }
.compl-bar { flex: 1; background: var(--gridline); height: 8px; border-radius: 4px; overflow: hidden; }
.compl-fill { height: 100%; background: #1baf7a; }
.compl-pct { flex: 0 0 42px; text-align: right; font-variant-numeric: tabular-nums; }
ul { padding-left: 20px; }

/* Barra de magnitude (Pareto, série temporal, frequência, lojas) — hue sequencial
azul, distinto do verde de status: aqui a cor não indica "bom/ruim", só tamanho
relativo do valor dentro da própria série. */
.mag-row { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 13px; }
.mag-label { flex: 0 0 180px; color: var(--text-secondary); }
.mag-bar { flex: 1; background: var(--gridline); height: 8px; border-radius: 4px; overflow: hidden; }
.mag-fill { height: 100%; background: #2a78d6; border-radius: 0 4px 4px 0; }
@media (prefers-color-scheme: dark) { .mag-fill { background: #3987e5; } }
.mag-valor { flex: 0 0 110px; text-align: right; font-variant-numeric: tabular-nums; }

/* Meter — índice de qualidade de dados (uma razão contra um limite, não uma série). */
.meter-tile { text-align: center; margin: 12px 0 20px; }
.meter-valor { font-size: 36px; font-weight: 600; }
.meter-track { background: var(--gridline); height: 14px; border-radius: 7px; overflow: hidden; margin: 10px 0; }
.meter-fill { height: 100%; border-radius: 7px; }
.meter-componentes { font-size: 12px; color: var(--text-secondary); }
.meter-componentes li { margin-bottom: 2px; }
"""

_EMOJI_STATUS = {
    "ok": "✅ Conforme",
    "atencao": "⚠️ Atenção",
    "nao_conforme": "❌ Não conforme",
}
_CLASSE_STATUS = {
    "ok": "status-ok",
    "atencao": "status-atencao",
    "nao_conforme": "status-nao-conforme",
}
_COR_STATUS = {"ok": "#1baf7a", "atencao": "#fab219", "nao_conforme": "#d03b3b"}

# Paleta pra séries de gráfico de linha (várias linhas no mesmo gráfico) — cores
# qualitativas (diferenciar categorias), não sequenciais (não é magnitude).
_PALETA_SERIES = ["#2a78d6", "#e07b39", "#1baf7a", "#c23b6b", "#8a5fd6", "#d6b32a", "#3ba3c2", "#d64545"]


def cor_por_status(status: str) -> str:
    return _COR_STATUS.get(status, _COR_STATUS["nao_conforme"])


class Requisito(BaseModel):
    requisito: str = Field(description="Texto do requisito, conforme documentado.")
    atendido: bool = Field(description="True se o requisito está sendo atendido pelos dados extraídos.")
    observacao: str | None = Field(
        default=None,
        description="Nota curta opcional — ex: motivo de não estar atendido, ou de não ser aplicável a este cliente.",
    )


class AnaliseConformidade(BaseModel):
    """Só os julgamentos que exigem interpretar documentação em texto livre — os
    percentuais de completude e status de cada campo já são calculados fora do LLM,
    em Python, a partir dos dados extraídos."""

    regra_exportacao: list[str] = Field(
        description="Bullet points confirmando se a extração permite atender a regra de exportação documentada, ou o que falta para atender."
    )
    valores_fora_formato: list[str] = Field(
        description="Valores de NCM, CFOP ou outro campo, dentre os amostrados, que estejam claramente fora do formato/lista esperado pela documentação. Lista vazia se nenhum."
    )
    requisitos: list[Requisito] = Field(
        description="Um item por requisito documentado sobre o que deve conter o relatório, avaliando se está atendido pelos dados extraídos deste cliente."
    )
    conclusao: str = Field(
        description="Uma frase concluindo se os dados extraídos estão prontos para virar o relatório final."
    )


def montar_documento_html(titulo: str, corpo_html: str) -> str:
    """Envolve o corpo HTML já montado (tabelas/barras em Python + julgamentos do
    LLM) num documento completo com o CSS compartilhado do projeto."""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{escape(titulo)}</title>
<style>{CSS}</style></head>
<body><div class="relatorio-root">
{corpo_html}
</div></body></html>"""


def status_de_percentual(pct: float | None) -> str:
    """>=99% ok, entre 90% e 99% atenção, abaixo de 90% (ou sem dado) não conforme."""
    if pct is None:
        return "nao_conforme"
    if pct >= 99:
        return "ok"
    if pct >= 90:
        return "atencao"
    return "nao_conforme"


def badge_status(status: str, texto: str | None = None) -> str:
    texto = texto or _EMOJI_STATUS.get(status, status)
    classe = _CLASSE_STATUS.get(status, "status-nao-conforme")
    return f'<span class="{classe}">{escape(texto)}</span>'


def linha_completude_html(label: str, pct: float | None) -> str:
    largura = f"{pct:.1f}" if pct is not None else "0"
    texto_pct = f"{pct:.1f}%" if pct is not None else "—"
    return (
        f'<div class="compl-row"><span class="compl-label">{escape(label)}</span>'
        f'<div class="compl-bar"><div class="compl-fill" style="width:{largura}%"></div></div>'
        f'<span class="compl-pct">{escape(texto_pct)}</span></div>'
    )


def tabela_campos_html(linhas: list[dict]) -> str:
    """`linhas`: cada item com campo, preenchidos_total, pct (float ou None) e
    status ("ok"/"atencao"/"nao_conforme"). Só o que importa pra quem lê o
    relatório final (tributarista) — sem nome de coluna/tabela do banco nem
    detalhe de onde o dado vem, isso é assunto interno da extração."""
    corpo = ""
    for l in linhas:
        pct_texto = f"{l['pct']:.1f}%" if l["pct"] is not None else "—"
        corpo += (
            f"<tr><td>{escape(l['campo'])}</td><td>{escape(l['preenchidos_total'])}</td>"
            f"<td>{escape(pct_texto)}</td><td>{badge_status(l['status'])}</td></tr>"
        )
    return (
        "<table><thead><tr><th>Campo</th><th>Registros preenchidos</th>"
        "<th>% completo</th><th>Status</th></tr></thead>"
        f"<tbody>{corpo}</tbody></table>"
    )


def tabela_requisitos_html(requisitos: list[Requisito]) -> str:
    corpo = ""
    for r in requisitos:
        status = "ok" if r.atendido else "nao_conforme"
        texto = "✅ Sim" if r.atendido else "❌ Não"
        obs = f" ({escape(r.observacao)})" if r.observacao else ""
        corpo += f"<tr><td>{escape(r.requisito)}</td><td>{badge_status(status, texto)}{obs}</td></tr>"
    return f"<table><thead><tr><th>Requisito</th><th>Atendido?</th></tr></thead><tbody>{corpo}</tbody></table>"


def lista_html(itens: list[str]) -> str:
    if not itens:
        return "<ul><li>Nenhum</li></ul>"
    return "<ul>" + "".join(f"<li>{escape(item)}</li>" for item in itens) + "</ul>"


def tabela_generica_html(colunas: list[str], linhas: list[list[str]]) -> str:
    """Tabela genérica pra qualquer análise tabular (Pareto, série temporal,
    frequência de CFOP/NCM, comparação entre lojas) — `linhas` já vem com o HTML de
    cada célula pronto (ex: badge_status já aplicado onde fizer sentido)."""
    if not linhas:
        return "<p>Sem dados.</p>"
    cabecalho = "".join(f"<th>{escape(c)}</th>" for c in colunas)
    corpo = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in linha) + "</tr>" for linha in linhas)
    return f"<table><thead><tr>{cabecalho}</tr></thead><tbody>{corpo}</tbody></table>"


def formatar_moeda(valor: float | None) -> str:
    if valor is None:
        return "—"
    return f"R$ {valor:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def calcular_indice_composto(componentes: list[tuple[str, float, float]]) -> tuple[float, list[tuple[str, float]]]:
    """`componentes`: lista de (nome, valor 0-100, peso). Retorna a nota final
    (média ponderada) e a lista (nome, valor) pra exibir junto — assim o índice
    final não é uma caixa preta, dá pra auditar de onde cada ponto veio."""
    soma_pesos = sum(peso for _, _, peso in componentes) or 1.0
    nota = sum(valor * peso for _, valor, peso in componentes) / soma_pesos
    return nota, [(nome, valor) for nome, valor, _ in componentes]


def barra_magnitude_html(label: str, valor_texto: str, pct_da_maior: float) -> str:
    """Barra de magnitude (não de status) — hue sequencial azul, tamanho relativo
    ao maior valor da própria série (`pct_da_maior` já normalizado 0-100)."""
    largura = max(0.0, min(100.0, pct_da_maior))
    return (
        f'<div class="mag-row"><span class="mag-label">{escape(label)}</span>'
        f'<div class="mag-bar"><div class="mag-fill" style="width:{largura:.1f}%"></div></div>'
        f'<span class="mag-valor">{escape(valor_texto)}</span></div>'
    )


def indice_qualidade_html(pct: float, componentes: list[tuple[str, float]]) -> str:
    """Stat tile + meter pro índice composto de qualidade de dados — `componentes`
    é a lista (nome, peso%) que fundamenta a nota, pra o número não ser uma caixa
    preta (cada componente já é auditável nas seções anteriores do relatório)."""
    status = status_de_percentual(pct)
    cor = cor_por_status(status)
    itens_componentes = "".join(f"<li>{escape(nome)}: {valor:.1f}%</li>" for nome, valor in componentes)
    return (
        '<div class="meter-tile">'
        f'<div class="meter-valor" style="color:{cor}">{pct:.1f}%</div>'
        f'<div class="meter-track"><div class="meter-fill" style="width:{max(0.0, min(100.0, pct)):.1f}%;background:{cor}"></div></div>'
        f'<ul class="meter-componentes">{itens_componentes}</ul>'
        "</div>"
    )


def cards_resumo_html(itens: list[tuple[str, str, str | None]]) -> str:
    """Cartões de resumo (visão geral estilo dashboard) pro topo do relatório.
    `itens`: lista de (rótulo, valor já formatado, cor opcional pro valor —
    ex: cor_por_status(status))."""
    corpo = "".join(
        f'<div class="dash-card"><div class="dash-card-label">{escape(label)}</div>'
        f'<div class="dash-card-valor"{f" style=\"color:{cor}\"" if cor else ""}>{escape(valor)}</div></div>'
        for label, valor, cor in itens
    )
    return f'<div class="dash-cards">{corpo}</div>'


def cor_serie(indice: int) -> str:
    """Cor da paleta qualitativa pra série de índice `indice` (cicla se passar do
    tamanho da paleta) — pra dar cor consistente e distinta a cada item de uma
    grade de gráficos pequenos (`grafico_pequeno_html`)."""
    return _PALETA_SERIES[indice % len(_PALETA_SERIES)]


def grafico_linha_html(
    pontos: list[tuple[str, float]],
    cor: str = _PALETA_SERIES[0],
    largura: int = 280,
    altura: int = 120,
    formatar_valor=lambda v: f"{v:.1f}",
) -> str:
    """Gráfico de linha simples (uma série, eixo Y no valor real — sem
    normalização) pra acompanhar uma métrica ao longo de um eixo X categórico
    (ex: preço de um produto mês a mês). Mostra o menor e o maior valor no eixo Y
    como referência e o rótulo de alguns pontos no eixo X; hover em cada ponto
    mostra o valor exato daquele ponto. `formatar_valor`: como exibir os números
    (ex: moeda) — usado no eixo Y e no hover."""
    if len(pontos) < 2:
        return "<p>Sem dados suficientes para o gráfico.</p>"

    pad_esq, pad_dir, pad_topo, pad_baixo = 4, 4, 14, 20
    largura_util = largura - pad_esq - pad_dir
    altura_util = altura - pad_topo - pad_baixo

    valores = [v for _, v in pontos]
    minimo, maximo = min(valores), max(valores)
    if minimo == maximo:
        minimo, maximo = minimo - 1, maximo + 1
    margem = (maximo - minimo) * 0.2
    minimo_eixo, maximo_eixo = minimo - margem, maximo + margem

    def x_de(idx: int) -> float:
        return pad_esq + idx / (len(pontos) - 1) * largura_util

    def y_de(valor: float) -> float:
        return pad_topo + altura_util - (valor - minimo_eixo) / (maximo_eixo - minimo_eixo) * altura_util

    coords = [(x_de(i), y_de(v)) for i, (_, v) in enumerate(pontos)]
    path_linha = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    base_y = pad_topo + altura_util
    path_area = f"{coords[0][0]:.1f},{base_y:.1f} {path_linha} {coords[-1][0]:.1f},{base_y:.1f}"

    partes = [f'<svg viewBox="0 0 {largura} {altura}" width="100%" height="{altura}">']
    partes.append(f'<polygon points="{path_area}" fill="{cor}" class="grafico-area" />')
    partes.append(f'<polyline points="{path_linha}" fill="none" stroke="{cor}" stroke-width="2" />')

    for (rotulo, v), (x, y) in zip(pontos, coords):
        partes.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="{cor}"><title>{escape(rotulo)}: {escape(formatar_valor(v))}</title></circle>'
        )

    # Rótulos do eixo X — mostra só um subconjunto pra não poluir um gráfico pequeno.
    passo_label = max(1, len(pontos) // 4)
    for i, (rotulo, _) in enumerate(pontos):
        if i % passo_label != 0 and i != len(pontos) - 1:
            continue
        partes.append(f'<text x="{x_de(i):.1f}" y="{altura - 6}" text-anchor="middle" class="grafico-eixo">{escape(rotulo)}</text>')

    # Menor e maior valor no eixo Y, só como referência.
    partes.append(f'<text x="{pad_esq}" y="{pad_topo + 4:.1f}" class="grafico-eixo">{escape(formatar_valor(maximo))}</text>')
    partes.append(f'<text x="{pad_esq}" y="{base_y - 2:.1f}" class="grafico-eixo">{escape(formatar_valor(minimo))}</text>')

    partes.append("</svg>")
    return "".join(partes)


def grafico_pequeno_html(titulo: str, pontos: list[tuple[str, float]], cor: str | None = None) -> str:
    """Card com um gráfico de linha (`grafico_linha_html`) mais um título e o
    valor mais recente em destaque — uma célula de uma grade de "small
    multiples" (várias séries com escalas bem diferentes entre si, que não
    caberiam legíveis compartilhando um eixo Y só)."""
    cor = cor or _PALETA_SERIES[0]
    ultimo_texto = formatar_moeda(pontos[-1][1]) if pontos else "—"
    return (
        '<div class="grafico-mini-card">'
        f'<div class="grafico-mini-titulo">{escape(titulo)}</div>'
        f'{grafico_linha_html(pontos, cor=cor, formatar_valor=formatar_moeda)}'
        f'<div class="grafico-mini-valor" style="color:{cor}">{escape(ultimo_texto)}</div>'
        "</div>"
    )


def grade_graficos_html(graficos: list[str]) -> str:
    """Envolve uma lista de `grafico_pequeno_html` numa grade responsiva."""
    if not graficos:
        return "<p>Sem dados suficientes para o gráfico.</p>"
    return f'<div class="grafico-mini-grid">{"".join(graficos)}</div>'


async def gerar_analise_estruturada(
    instrucoes_estaticas: str,
    dados_dinamicos: str,
    max_tokens: int = 4096,
    contexto: dict | None = None,
) -> AnaliseConformidade:
    """Chama o LLM pedindo só os julgamentos qualitativos (`AnaliseConformidade`)
    como saída estruturada — nada de HTML, nada de número que já é calculado em
    Python. `instrucoes_estaticas` (documentação + regras da tese, igual pra
    qualquer cliente) entra com prompt caching; `dados_dinamicos` (dados do
    cliente específico) fica de fora do cache de propósito.

    `contexto` (opcional): dict com o que identifica a chamada pra fins de custo
    (ex: cliente, schema, total de registros em entrada/saida) — vai junto do
    registro de tokens/custo em custo_llm.jsonl.
    """
    llm = ChatAnthropic(model="claude-sonnet-5", max_tokens=max_tokens, thinking={"type": "disabled"})
    modelo_estruturado = llm.with_structured_output(AnaliseConformidade, method="json_schema", include_raw=True)
    resultado = await modelo_estruturado.ainvoke([
        HumanMessage(content=[
            {"type": "text", "text": instrucoes_estaticas, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": dados_dinamicos},
        ])
    ])
    _registrar_uso(resultado["raw"], contexto or {})
    # include_raw=True passa a capturar erro de parsing em vez de levantar
    # (é o preço de ganhar acesso ao "raw" pra registrar uso) — relevanta aqui
    # pra manter o comportamento de antes (falhar alto em vez de devolver None).
    if resultado["parsing_error"] is not None:
        raise resultado["parsing_error"]
    return resultado["parsed"]
