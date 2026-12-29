import os
import sys
import unicodedata
from datetime import datetime

import numpy as np
import pandas as pd
from playwright.sync_api import sync_playwright

if sys.stdout and getattr(sys.stdout, "encoding", "").lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from config import (
    ITR_INT_CITIES,
    ITR_LOC_CITIES,
    JML_INT_CITIES,
    JML_LOC_CITIES,
    SNB_INT_CITIES,
    SNB_LOC_CITIES,
)

DIRETORIO_BASE = os.path.dirname(os.path.abspath(__file__))
TODAS_CIDADES = (
    ITR_LOC_CITIES
    + ITR_INT_CITIES
    + JML_LOC_CITIES
    + JML_INT_CITIES
    + SNB_LOC_CITIES
    + SNB_INT_CITIES
)

# Cidades cuja operação na iMile pertence à base ITR, mas o acompanhamento vai no grupo de JML
CIDADES_ITR_PARA_JML = {"SAO GONCALO DO RIO ABAIXO"}


def remover_acentos(t):
    if pd.isna(t):
        return ""
    s = str(t).replace("\ufffd", "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.upper().strip()


def unvowel(t):
    if pd.isna(t):
        return ""
    t = remover_acentos(t)
    for v in "AEIOU":
        t = t.replace(v, "")
    return "".join(c for c in t if c.isalnum())


MAPA_CIDADES = {unvowel(c): remover_acentos(c) for c in TODAS_CIDADES}
MAPA_CIDADES_EXATO = {remover_acentos(c): remover_acentos(c) for c in TODAS_CIDADES}


def normalizar_cidade(texto):
    if pd.isna(texto):
        return ""
    limpo = remover_acentos(texto)
    if limpo in MAPA_CIDADES_EXATO:
        return MAPA_CIDADES_EXATO[limpo]
    k = unvowel(limpo)
    return MAPA_CIDADES.get(k, limpo)


def resolver_base_envio_imile(base_original, cidade_norm):
    """
    Separa estritamente as bases (JML, ITR, SNB), aplicando a regra operacional:
    São Gonçalo do Rio Abaixo é da base ITR na iMile, mas vai para o grupo de JML.
    """
    cid = str(cidade_norm or "").strip().upper()
    if cid in CIDADES_ITR_PARA_JML:
        return "JML"
    b = str(base_original or "").strip().upper()
    if b in {"JML", "ITR", "SNB"}:
        return b
    if cid in {normalizar_cidade(c) for c in SNB_LOC_CITIES + SNB_INT_CITIES}:
        return "SNB"
    if cid in {normalizar_cidade(c) for c in ITR_LOC_CITIES + ITR_INT_CITIES}:
        return "ITR"
    return "JML"


TRADUCOES_STATUS = {
    "assign da": "ATRIBUÍDO",
    "assigned": "ATRIBUÍDO",
    "atribuido": "ATRIBUÍDO",
    "atribuído": "ATRIBUÍDO",
    "out for delivery": "EM ROTA",
    "em rota de entrega": "EM ROTA",
    "delivering": "EM ROTA",
    "driver inventory": "EM ROTA",
    "problem": "OCORRÊNCIA",
    "abnormal": "OCORRÊNCIA",
    "problem parcel": "OCORRÊNCIA",
    "delivery failed": "OCORRÊNCIA",
    "failed delivery": "OCORRÊNCIA",
    "ndr": "OCORRÊNCIA",
    "onhold": "OCORRÊNCIA",
    "on hold": "OCORRÊNCIA",
    "ocorrencia": "OCORRÊNCIA",
    "ocorrência": "OCORRÊNCIA",
    "arrive": "Recebido no DS",
    "arrived at delivery station": "Recebido no DS",
    "arrived at ds": "Recebido no DS",
    "receive": "Recebido",
    "received": "Recebido",
    "inventory scan": "Inventário (Base)",
    "shelf scan": "Prateleira (Base)",
    "consolidate(bag)": "Consolidado (Bag)",
    "offloading": "Descarregado",
    "unloaded": "Descarregado",
    "back to warehouse": "Retorno",
    "return": "Retorno",
    "returned": "Retorno",
}

ORDEM_STATUS = [
    "EM ROTA",
    "OCORRÊNCIA",
    "ATRIBUÍDO",
    "Inventário (Base)",
    "Recebido no DS",
    "Recebido",
    "Descarregado",
    "Prateleira (Base)",
    "Consolidado (Bag)",
    "Retorno",
]


def formatar_status(st):
    st_lower = str(st or "").lower().strip()
    return TRADUCOES_STATUS.get(st_lower, str(st or "Sem Status").strip().title())


def _bucket_aging(dias, cap=7):
    """Agrupa dias >= cap em `cap` (exibido como '7d+') para manter a tabela compacta e legível."""
    try:
        d = int(float(dias))
    except Exception:
        d = 0
    if d < 0:
        d = 0
    return cap if d >= cap else d


def _rotulo_coluna_aging(ag, cap=7):
    return f"{cap}d+" if ag >= cap else f"{ag}d"


def _classe_celula_aging(ag, val):
    if not val or val <= 0:
        return ""
    if ag == 0:
        return "ag-0"
    if ag == 1:
        return "ag-1"
    if ag == 2:
        return "ag-2"
    if ag in (3, 4):
        return "ag-34"
    return "ag-5p"


def _chave_ordenacao_atraso(row_counts, agings_desc):
    """Ordena motoristas/cidades mais atrasados primeiro (maior aging desc -> total desc)."""
    return tuple(int(row_counts.get(ag, 0)) for ag in agings_desc) + (
        sum(int(row_counts.get(ag, 0)) for ag in agings_desc),
    )


def gerar_tabela_html(df, titulo="AGING LATÊNCIA IMILE", subtitulo_base="", cap_dias=7, tema="rota"):
    """
    Gera tabela HTML visual de Aging da Latência (dias sem movimentar nas colunas: 0d, 1d, 2d, ..., 7d+),
    destacando os motoristas e pacotes mais atrasados no topo e com mapa de calor.
    tema='rota' (azul, grupos de suporte) | tema='base' (índigo, liderança).
    """
    if df is None or df.empty:
        return ""

    d = df.copy()
    d["aging_num"] = pd.to_numeric(d["aging"], errors="coerce").fillna(0).clip(lower=0).astype(int)
    d["aging_col"] = d["aging_num"].apply(lambda x: _bucket_aging(x, cap=cap_dias))
    d["Driver Name"] = (
        d["Driver Name"]
        .fillna("(Na Base / Sem Motorista)")
        .astype(str)
        .str.strip()
        .replace({"": "(Na Base / Sem Motorista)", "nan": "(Na Base / Sem Motorista)", "None": "(Na Base / Sem Motorista)"})
    )

    # Colunas de aging: SEMPRE inclui 0d (hoje) + todos os dias que existem no recorte (1d..6d, 7d+)
    agings_presentes = {int(x) for x in d["aging_col"].dropna().unique()}
    agings_presentes.add(0)
    agings = sorted(agings_presentes)
    agings_desc = sorted(agings, reverse=True)

    grouped = d.groupby(["Waybill Status", "City", "Driver Name", "aging_col"]).size().reset_index(name="count")

    total_tudo = int(len(d))
    total_0d = int((d["aging_num"] == 0).sum())
    total_1d = int((d["aging_num"] == 1).sum())
    total_2_3d = int(d["aging_num"].isin([2, 3]).sum())
    total_4p = int((d["aging_num"] >= 4).sum())
    hora_str = datetime.now().strftime("%d/%m %H:%M")

    largura_min = max(660, 420 + len(agings) * 56)
    if tema == "base":
        grad_hdr = "linear-gradient(90deg, #312e81, #4f46e5)"
        icone_hdr = "🏢"
        st_bg = "#e0e7ff"
        st_fg = "#312e81"
        st_bd = "#a5b4fc"
    else:
        grad_hdr = "linear-gradient(90deg, #002060, #1d4ed8)"
        icone_hdr = "🚚"
        st_bg = "#dbeafe"
        st_fg = "#1e3a8a"
        st_bd = "#93c5fd"

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
    body {{ margin: 0; padding: 12px; background: #0f172a; font-family: 'Segoe UI', Calibri, Arial, sans-serif; }}
    #card {{ display: inline-block; min-width: {largura_min}px; background: #ffffff; border-radius: 10px; overflow: hidden; box-shadow: 0 4px 18px rgba(0,0,0,0.28); }}
    .hdr {{ background: {grad_hdr}; color: #ffffff; padding: 12px 16px; display: flex; justify-content: space-between; align-items: center; gap: 24px; }}
    .hdr-left {{ display: flex; align-items: center; gap: 10px; }}
    .hdr-title {{ font-size: 16.5px; font-weight: 800; letter-spacing: 0.2px; }}
    .hdr-sub {{ font-size: 12px; opacity: 0.92; text-align: right; white-space: nowrap; }}
    .strip {{ background: #f8fafc; color: #0f172a; padding: 8px 16px; font-size: 12.5px; font-weight: 600; border-bottom: 1px solid #cbd5e1; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }}
    .pill {{ padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 700; }}
    .pill-ok {{ background: #dcfce7; color: #166534; }}
    .pill-warn {{ background: #fef9c3; color: #854d0e; }}
    .pill-orange {{ background: #ffedd5; color: #c2410c; }}
    .pill-crit {{ background: #dc2626; color: #ffffff; }}
    .legenda {{ background: #ffffff; color: #475569; padding: 5px 16px; font-size: 11px; border-bottom: 1px solid #e2e8f0; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th {{ background: #0f172a; color: #ffffff; padding: 7px 6px; text-align: center; font-weight: 700; border-bottom: 2px solid #1e293b; }}
    th.left {{ text-align: left; padding-left: 14px; }}
    th.th-warn {{ background: #713f12; }}
    th.th-orange {{ background: #9a3412; }}
    th.th-crit {{ background: #991b1b; }}
    td {{ padding: 5px 6px; border-bottom: 1px solid #e2e8f0; text-align: center; color: #0f172a; }}
    td.left {{ text-align: left; white-space: nowrap; }}
    tr.st-row td {{ background: {st_bg}; color: {st_fg}; font-weight: 800; border-top: 2px solid {st_bd}; }}
    tr.st-row td.left {{ padding-left: 10px; }}
    tr.cid-row td {{ background: #f1f5f9; color: #0f172a; font-weight: 700; }}
    tr.cid-row td.left {{ padding-left: 22px; }}
    tr.mot-row td.left {{ padding-left: 36px; font-weight: 500; }}
    tr.mot-crit {{ background: #fff5f5; }}
    tr.mot-crit td.left {{ color: #991b1b; font-weight: 700; }}
    tr.mot-warn {{ background: #fffbeb; }}
    tr.mot-warn td.left {{ color: #92400e; font-weight: 600; }}
    td.ag-0 {{ background: #f0fdf4; color: #166534; font-weight: 600; }}
    td.ag-1 {{ background: #fef9c3; color: #854d0e; font-weight: 700; }}
    td.ag-2 {{ background: #ffedd5; color: #c2410c; font-weight: 800; }}
    td.ag-34 {{ background: #fee2e2; color: #b91c1c; font-weight: 800; }}
    td.ag-5p {{ background: #dc2626; color: #ffffff; font-weight: 800; border-radius: 3px; }}
    td.tot-col {{ font-weight: 800; background: #f8fafc; border-left: 1px solid #cbd5e1; }}
    tr.total-geral td {{ background: #0f172a; color: #ffffff; font-weight: 800; padding: 8px 6px; border-top: 2px solid #0f172a; }}
    tr.total-geral td.left {{ padding-left: 14px; }}
</style>
</head>
<body>
<div id="card">
    <div class="hdr">
        <div class="hdr-left">
            <div class="hdr-title">{icone_hdr} {titulo}</div>
        </div>
        <div class="hdr-sub">{subtitulo_base + ' • ' if subtitulo_base else ''}{hora_str}</div>
    </div>
    <div class="strip">
        <span>📦 Total: <b>{total_tudo}</b></span>
        <span class="pill pill-ok">0d (Hoje): {total_0d}</span>
        <span class="pill pill-warn">1d: {total_1d}</span>
        <span class="pill pill-orange">2d–3d: {total_2_3d}</span>
        <span class="pill pill-crit">🔥 4d+ Críticos: {total_4p}</span>
    </div>
    <div class="legenda">
        Colunas = <b>dias sem movimentar</b> (último scan) • Motoristas mais atrasados aparecem no topo (🔥 = 4d+ | ⚠️ = 2d–3d)
    </div>
    <table>
        <thead>
            <tr>
                <th class="left">STATUS / CIDADE / MOTORISTA</th>
"""

    for ag in agings:
        th_cls = ""
        if ag == 1:
            th_cls = "th-warn"
        elif ag == 2:
            th_cls = "th-orange"
        elif ag >= 3:
            th_cls = "th-crit"
        html += f"<th class='{th_cls}' style='width:50px;'>{_rotulo_coluna_aging(ag, cap=cap_dias)}</th>"
    html += "<th style='width:68px;'>Total</th></tr></thead><tbody>"

    total_geral_agings = {ag: 0 for ag in agings}
    total_geral_tudo = 0

    status_existentes = list(d["Waybill Status"].dropna().unique())
    status_ordenados = [s for s in ORDEM_STATUS if s in status_existentes] + [
        s for s in sorted(status_existentes) if s not in ORDEM_STATUS
    ]

    for status in status_ordenados:
        df_status = grouped[grouped["Waybill Status"] == status]
        if df_status.empty:
            continue

        st_counts = {ag: int(df_status[df_status["aging_col"] == ag]["count"].sum()) for ag in agings}
        status_tot = sum(st_counts.values())
        for ag in agings:
            total_geral_agings[ag] += st_counts[ag]
        total_geral_tudo += status_tot

        html += f"<tr class='st-row'><td class='left'>▸ {status}</td>"
        for ag in agings:
            v = st_counts[ag]
            cls = _classe_celula_aging(ag, v) if ag >= 2 else ""
            html += f"<td class='{cls}'>{v if v > 0 else ''}</td>"
        html += f"<td>{status_tot}</td></tr>"

        # Ordena cidades colocando as com maior atraso primeiro
        cidades_info = []
        for cidade in df_status["City"].unique():
            df_c = df_status[df_status["City"] == cidade]
            c_counts = {ag: int(df_c[df_c["aging_col"] == ag]["count"].sum()) for ag in agings}
            cidades_info.append((cidade, c_counts, df_c))
        cidades_info.sort(key=lambda item: _chave_ordenacao_atraso(item[1], agings_desc), reverse=True)

        for cidade, c_counts, df_cidade in cidades_info:
            cidade_tot = sum(c_counts.values())
            cid_label = (
                f"{cidade} (Base ITR)"
                if str(cidade).strip().upper() in CIDADES_ITR_PARA_JML
                else cidade
            )
            html += f"<tr class='cid-row'><td class='left'>📍 {cid_label}</td>"
            for ag in agings:
                v = c_counts[ag]
                cls = _classe_celula_aging(ag, v) if ag >= 2 else ""
                html += f"<td class='{cls}'>{v if v > 0 else ''}</td>"
            html += f"<td>{cidade_tot}</td></tr>"

            # Ordena motoristas pelos mais atrasados primeiro
            mots_info = []
            for motorista in df_cidade["Driver Name"].unique():
                df_m = df_cidade[df_cidade["Driver Name"] == motorista]
                m_counts = {ag: int(df_m[df_m["aging_col"] == ag]["count"].sum()) for ag in agings}
                mots_info.append((motorista, m_counts))
            mots_info.sort(key=lambda item: _chave_ordenacao_atraso(item[1], agings_desc), reverse=True)

            for motorista, m_counts in mots_info:
                mot_tot = sum(m_counts.values())
                tem_4p = any(m_counts.get(ag, 0) > 0 for ag in agings if ag >= 4)
                tem_2_3 = any(m_counts.get(ag, 0) > 0 for ag in agings if ag in (2, 3))

                row_cls = "mot-row"
                icone = ""
                if tem_4p:
                    row_cls += " mot-crit"
                    icone = "🔥 "
                elif tem_2_3:
                    row_cls += " mot-warn"
                    icone = "⚠️ "

                html += f"<tr class='{row_cls}'><td class='left'>{icone}{motorista}</td>"
                for ag in agings:
                    v = m_counts[ag]
                    cls = _classe_celula_aging(ag, v)
                    html += f"<td class='{cls}'>{v if v > 0 else ''}</td>"
                html += f"<td class='tot-col'>{mot_tot}</td></tr>"

    html += "<tr class='total-geral'><td class='left'>TOTAL GERAL</td>"
    for ag in agings:
        v = total_geral_agings[ag]
        html += f"<td>{v if v > 0 else '0'}</td>"
    html += f"<td>{total_geral_tudo}</td></tr>"
    html += "</tbody></table></div></body></html>"
    return html


def preparar_dataframe_imile_por_base(caminho_excel=None):
    """Lê latencia_consolidada.xlsx, filtra ativos, normaliza cidade/status/aging e aplica Base_Envio (São Gonçalo -> JML)."""
    caminho = caminho_excel or os.path.join(DIRETORIO_BASE, "latencia_consolidada.xlsx")
    if not os.path.exists(caminho):
        return None, "Arquivo latencia_consolidada.xlsx não encontrado."

    df = pd.read_excel(caminho)
    col_status = next((c for c in df.columns if "last scan type" in c.lower()), None) or "Waybill Status"
    if "aging" not in df.columns or col_status not in df.columns or "Driver Name" not in df.columns:
        return None, "Colunas necessárias não encontradas na planilha."

    if "Consignee City" in df.columns and "Destination City" in df.columns:
        df["City"] = df["Consignee City"].fillna(df["Destination City"])
    elif "Destination City" in df.columns:
        df["City"] = df["Destination City"]
    elif "Consignee City" in df.columns:
        df["City"] = df["Consignee City"]
    else:
        return None, "Nenhuma coluna de cidade encontrada."

    df["City"] = df["City"].apply(normalizar_cidade)

    if "Type" in df.columns:
        df = df[df["Type"].astype(str).str.upper() != "CLOSED"].copy()

    df["aging"] = pd.to_numeric(df["aging"], errors="coerce").fillna(0).clip(lower=0).astype(int)
    df["Waybill Status"] = df[col_status].apply(formatar_status)
    df["Driver Name"] = (
        df["Driver Name"]
        .fillna("(Na Base / Sem Motorista)")
        .astype(str)
        .str.strip()
        .replace({"": "(Na Base / Sem Motorista)", "nan": "(Na Base / Sem Motorista)", "None": "(Na Base / Sem Motorista)"})
    )

    col_base = next((c for c in df.columns if c.lower() == "base"), None)
    if col_base:
        df["Base_Envio"] = [
            resolver_base_envio_imile(b, c) for b, c in zip(df[col_base], df["City"])
        ]
    else:
        df["Base_Envio"] = [resolver_base_envio_imile("", c) for c in df["City"]]

    return df, "OK"


def gerar_imagens_vencimentos_separadas(caminho_excel=None):
    """
    Gera prints PNG separados em dois blocos distintos e por base (JML, ITR, SNB),
    sempre enviando São Gonçalo do Rio Abaixo (base ITR) no bloco de JML:
      - 'em_rota'  : APENAS pacotes 'EM ROTA' -> vão direto nos grupos de suporte
      - 'restante' : Todos os demais status (Na Base / Pendências) -> vão no privado para a liderança
    """
    df, msg = preparar_dataframe_imile_por_base(caminho_excel=caminho_excel)
    if df is None:
        return None, msg
    if df.empty:
        return {"em_rota": [], "restante": []}, "Nenhum pacote ativo encontrado."

    jml_loc = {normalizar_cidade(c) for c in JML_LOC_CITIES}
    jml_int = {normalizar_cidade(c) for c in JML_INT_CITIES}
    itr_loc = {normalizar_cidade(c) for c in ITR_LOC_CITIES}
    itr_int = {normalizar_cidade(c) for c in ITR_INT_CITIES}
    snb_all = {normalizar_cidade(c) for c in SNB_LOC_CITIES + SNB_INT_CITIES}

    df_rota = df[df["Waybill Status"].isin({"EM ROTA", "OCORRÊNCIA"})].copy()
    df_rest = df[~df["Waybill Status"].isin({"EM ROTA", "OCORRÊNCIA"})].copy()

    recortes_em_rota = [
        (
            "JML",
            "aging_em_rota_JML_D0.png",
            "EM ROTA — JML LOCAL (JOÃO MONLEVADE)",
            "Base JML",
            df_rota[(df_rota["Base_Envio"] == "JML") & (df_rota["City"].isin(jml_loc))],
        ),
        (
            "JML",
            "aging_em_rota_JML_D1.png",
            "EM ROTA — JML INTERIOR (INCL. SÃO GONÇALO)",
            "Base JML (+ São Gonçalo ITR)",
            df_rota[(df_rota["Base_Envio"] == "JML") & (df_rota["City"].isin(jml_int))],
        ),
        (
            "ITR",
            "aging_em_rota_ITR_D0.png",
            "EM ROTA — ITR LOCAL (ITABIRA)",
            "Base ITR",
            df_rota[(df_rota["Base_Envio"] == "ITR") & (df_rota["City"].isin(itr_loc))],
        ),
        (
            "ITR",
            "aging_em_rota_ITR_D1.png",
            "EM ROTA — ITR INTERIOR",
            "Base ITR",
            df_rota[(df_rota["Base_Envio"] == "ITR") & (df_rota["City"].isin(itr_int))],
        ),
        (
            "SNB",
            "aging_em_rota_SNB.png",
            "EM ROTA — SNB (SANTA BÁRBARA / BARÃO / CATAS ALTAS)",
            "Base SNB",
            df_rota[(df_rota["Base_Envio"] == "SNB") & (df_rota["City"].isin(snb_all))],
        ),
    ]

    # Restante (Na Base / Pendências -> Liderança): 1 print consolidado por base com todas as cidades da base
    recortes_restante = [
        (
            "JML",
            "aging_base_JML.png",
            "NA BASE / PENDÊNCIAS — JML (+ SÃO GONÇALO)",
            "Liderança • Base JML",
            df_rest[df_rest["Base_Envio"] == "JML"],
        ),
        (
            "ITR",
            "aging_base_ITR.png",
            "NA BASE / PENDÊNCIAS — ITR",
            "Liderança • Base ITR",
            df_rest[df_rest["Base_Envio"] == "ITR"],
        ),
        (
            "SNB",
            "aging_base_SNB.png",
            "NA BASE / PENDÊNCIAS — SNB",
            "Liderança • Base SNB",
            df_rest[df_rest["Base_Envio"] == "SNB"],
        ),
    ]

    resultado = {"em_rota": [], "restante": []}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 2400})
        try:
            for base, nome_arquivo, titulo, subtitulo, df_grupo in recortes_em_rota:
                if df_grupo.empty:
                    continue
                html = gerar_tabela_html(df_grupo, titulo=titulo, subtitulo_base=subtitulo, tema="rota")
                if not html:
                    continue
                caminho_saida = os.path.join(DIRETORIO_BASE, nome_arquivo)
                page.set_content(html)
                page.locator("#card").wait_for(state="visible", timeout=10000)
                page.locator("#card").screenshot(path=caminho_saida)
                resultado["em_rota"].append({"base": base, "titulo": titulo, "path": caminho_saida})

            for base, nome_arquivo, titulo, subtitulo, df_grupo in recortes_restante:
                if df_grupo.empty:
                    continue
                html = gerar_tabela_html(df_grupo, titulo=titulo, subtitulo_base=subtitulo, tema="base")
                if not html:
                    continue
                caminho_saida = os.path.join(DIRETORIO_BASE, nome_arquivo)
                page.set_content(html)
                page.locator("#card").wait_for(state="visible", timeout=10000)
                page.locator("#card").screenshot(path=caminho_saida)
                resultado["restante"].append({"base": base, "titulo": titulo, "path": caminho_saida})
        finally:
            browser.close()

    return resultado, "Sucesso"


def gerar_imagens_vencimentos(caminho_excel=None):
    """Compatibilidade com /vencimento no Telegram: retorna lista única com Em Rota + Na Base."""
    separadas, msg = gerar_imagens_vencimentos_separadas(caminho_excel=caminho_excel)
    if separadas is None:
        return None, msg
    lista = [item["path"] for item in separadas["em_rota"]] + [item["path"] for item in separadas["restante"]]
    return lista, msg


if __name__ == "__main__":
    imgs, msg = gerar_imagens_vencimentos()
    print(imgs)
    print(msg)
