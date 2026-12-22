import glob
import os
import re
import sys
import zipfile
from datetime import datetime

import pandas as pd
import requests
from playwright.sync_api import sync_playwright

if sys.stdout and getattr(sys.stdout, "encoding", "").lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from imile_utils import sessao_shopee

DIRETORIO_BASE = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(DIRETORIO_BASE, "downloads_shopee")
USER_DATA_DIR = r"C:\PerfilBotShopee"
ARQUIVO_SAIDA_SHOPEE = os.path.join(DIRETORIO_BASE, "shopee_consolidado.xlsx")
ARQUIVO_CEPS = os.path.join(DIRETORIO_BASE, "base_ceps.xlsx")
SHOPEE_WORKER_URL = os.getenv("SHOPEE_WORKER_URL", "http://127.0.0.1:3002")

MAPEAMENTO_STATUS_SHOPEE = {
    "Hub_Received": "Em Base",
    "Hub_Assigned": "Expedir",
    "Hub_Assigning": "Expedir",
    "Delivering": "Em Rota",
    "OnHold": "Ocorrência",
    "Delivered": "Entregue",
    "Completed": "Entregue",
    "Failed Delivery": "Ocorrência",
    "Cancelled": "Ocorrência",
    "Return to Hub": "Ocorrência",
}

ROTAS_SHOPEE = {
    "Joao_Monlevade": ["João Monlevade"],
    "Barao_SB_Catas": ["Barão de Cocais", "Santa Bárbara", "Catas Altas"],
    "Interior": [
        "Nova Era",
        "Bela Vista de Minas",
        "São Gonçalo do Rio Abaixo",
        "Rio Piracicaba",
        "São Domingos do Prata",
        "São José do Goiabal",
        "Dionísio",
        "Alvinópolis",
        "Dom Silvério",
        "Bom Jesus do Amparo",
        "Sem-Peixe",
        "Sem Peixe",
    ],
}


def _normalizar_chave(texto):
    t = str(texto or "").strip().lower()
    for a, b in (
        ("á", "a"), ("à", "a"), ("â", "a"), ("ã", "a"),
        ("é", "e"), ("ê", "e"), ("í", "i"),
        ("ó", "o"), ("ô", "o"), ("õ", "o"), ("ú", "u"), ("ç", "c"),
    ):
        t = t.replace(a, b)
    return re.sub(r"\s+", " ", t)


def _encontrar_coluna(df, nomes_exatos, tokens_parciais=None):
    mapa = {_normalizar_chave(c): c for c in df.columns}
    for n in nomes_exatos:
        k = _normalizar_chave(n)
        if k in mapa:
            return mapa[k]
    for tok in (tokens_parciais or []):
        kt = _normalizar_chave(tok)
        for k, col_orig in mapa.items():
            if kt in k:
                return col_orig
    return None


def carregar_mapa_ceps(caminho_excel=ARQUIVO_CEPS):
    if not os.path.exists(caminho_excel):
        return {}
    try:
        df_ceps = pd.read_excel(caminho_excel, dtype=str)
        df_ceps.columns = df_ceps.columns.astype(str).str.strip()
        if "CEPs" in df_ceps.columns and "Responsavel" in df_ceps.columns:
            col_cep, col_cid = "CEPs", "Responsavel"
        else:
            col_cep, col_cid = df_ceps.columns[0], df_ceps.columns[min(2, len(df_ceps.columns) - 1)]
        df_ceps[col_cep] = df_ceps[col_cep].astype(str).str.replace(r"\D", "", regex=True)
        return dict(zip(df_ceps[col_cep], df_ceps[col_cid].astype(str).str.strip()))
    except Exception as e:
        print(f"[SHOPEE EXP] Aviso ao ler base_ceps.xlsx: {e}")
        return {}


def ler_planilha_shopee_segura(caminho):
    if not caminho or not os.path.exists(caminho):
        return pd.DataFrame()
    if caminho.lower().endswith(".csv"):
        for sep, enc in ((",", "utf-8-sig"), (",", "utf-8"), (",", "latin1"), (";", "utf-8-sig"), (";", "latin1")):
            try:
                df = pd.read_csv(caminho, sep=sep, encoding=enc, dtype=str)
                if len(df.columns) > 2:
                    return df
            except Exception:
                continue
        return pd.DataFrame()
    try:
        return pd.read_excel(caminho, dtype=str)
    except Exception:
        return pd.DataFrame()


def _parsear_datas_shopee(serie):
    s = serie.astype(str).str.strip()
    s = s.replace({"": pd.NA, "nan": pd.NA, "None": pd.NA, "/": pd.NA, "0": pd.NA, "-": pd.NA})
    dt = pd.to_datetime(s, format="%d-%m-%Y %H:%M", errors="coerce")
    falhas = dt.isna() & s.notna()
    if falhas.any():
        dt.loc[falhas] = pd.to_datetime(s[falhas], format="%d-%m-%Y %H:%M:%S", errors="coerce")
    falhas = dt.isna() & s.notna()
    if falhas.any():
        dt.loc[falhas] = pd.to_datetime(s[falhas], dayfirst=True, errors="coerce")
    return dt


def processar_dataframe_shopee(df_bruto, mapa_ceps=None, data_referencia=None):
    """
    Normaliza o Forward Order da Shopee SPX, filtra pedidos da nossa estação,
    mapeia Cidade por CEP e calcula o Aging em dias a partir de Current Station Received Time.
    """
    if df_bruto is None or df_bruto.empty:
        return pd.DataFrame()

    df = df_bruto.copy()
    df.columns = df.columns.astype(str).str.strip()

    col_br = _encontrar_coluna(df, ["SLS Tracking Number", "Tracking Number"], ["tracking number", "rastreamento"])
    col_station = _encontrar_coluna(df, ["Current Station", "Estação Atual", "Estacao Atual"], ["current station"])
    col_dest_station = _encontrar_coluna(df, ["Destination Station", "Estação de Destino"], ["destination station"])
    col_cep = _encontrar_coluna(df, ["Zipcode Name", "Postal Code", "CEP"], ["zipcode", "postal", "cep"])
    col_driver = _encontrar_coluna(df, ["Driver Name", "Motorista", "Entregador"], ["driver name", "motorista"])
    col_driver_phone = _encontrar_coluna(df, ["Driver Phone", "Telefone do Motorista"], ["driver phone"])
    col_status = _encontrar_coluna(df, ["Status", "Order Status"], ["status"])
    col_rec_time = _encontrar_coluna(
        df,
        ["Current Station Received Time", "Received Time", "Hora de Recebimento na Estação Atual"],
        ["current station received", "received time", "recebimento"],
    )
    col_deliv_time = _encontrar_coluna(df, ["Delivering Time"], ["delivering time"])
    col_attempts = _encontrar_coluna(df, ["Delivery Attempts"], ["delivery attempts", "tentativas"])
    col_onhold_reason = _encontrar_coluna(df, ["OnHoldReason", "OnHold Reason"], ["onholdreason", "onhold reason"])
    col_sla_date = _encontrar_coluna(df, ["SLA Target Date"], ["sla target"])
    col_sla_tag = _encontrar_coluna(df, ["SLA Tag"], ["sla tag"])
    col_addr = _encontrar_coluna(df, ["Buyer Address", "Endereço"], ["buyer address", "endereco"])

    if not col_br or not col_status:
        return pd.DataFrame()

    # Filtra estação atual Monlevade/JML (quando presente)
    if col_station:
        mask_st = df[col_station].astype(str).str.contains("Monlevade|JML", case=False, na=False)
        if mask_st.any():
            df = df[mask_st].copy()

    mapa = mapa_ceps if mapa_ceps is not None else carregar_mapa_ceps()

    # Mapeia CEP -> Cidade
    if col_cep:
        df["CEP"] = df[col_cep].astype(str).str.replace(r"\D", "", regex=True)
        df["Cidade"] = df["CEP"].map(mapa).fillna("")
    else:
        df["CEP"] = ""
        df["Cidade"] = ""

    # Exclui coletas/reversas destinadas a outros estados/hubs (mantém entrega local da nossa estação ou CEP mapeado)
    if col_dest_station:
        dest_str = df[col_dest_station].astype(str)
        mask_local = (
            dest_str.str.contains("Monlevade|JML", case=False, na=False)
            | (df["Cidade"] != "")
            | (dest_str.str.strip().isin(["", "nan", "None"]))
        )
        df = df[mask_local].copy()

    if df.empty:
        return pd.DataFrame()

    df["Cidade"] = df["Cidade"].replace("", "OUTROS_CEPS")

    # Calcula Aging (dias desde recebimento na estação atual)
    hoje_ref = pd.Timestamp(data_referencia or datetime.now()).normalize()
    if col_rec_time:
        dt_rec = _parsear_datas_shopee(df[col_rec_time])
        df["Data_Recebimento"] = dt_rec.dt.strftime("%d/%m/%Y %H:%M").fillna("")
        aging_dias = (hoje_ref - dt_rec.dt.normalize()).dt.days
        df["aging"] = aging_dias.clip(lower=0).fillna(0).astype(int)
    else:
        df["Data_Recebimento"] = ""
        df["aging"] = 0

    df["Status_Original"] = df[col_status].astype(str).str.strip()
    df["Status"] = df["Status_Original"].replace(MAPEAMENTO_STATUS_SHOPEE)

    if col_driver:
        df["Motorista"] = df[col_driver].fillna("").astype(str).str.strip()
        df.loc[df["Motorista"].str.lower().isin(["", "nan", "none", "-"]), "Motorista"] = "(Sem Motorista)"
    else:
        df["Motorista"] = "(Sem Motorista)"

    out = pd.DataFrame({
        "Tracking Number": df[col_br].astype(str).str.strip(),
        "Base": "XPT-JML",
        "Cidade": df["Cidade"].astype(str).str.strip(),
        "CEP": df["CEP"],
        "Motorista": df["Motorista"],
        "Telefone Motorista": df[col_driver_phone].fillna("").astype(str).str.strip() if col_driver_phone else "",
        "Status": df["Status"],
        "Status_Original": df["Status_Original"],
        "Data_Recebimento": df["Data_Recebimento"],
        "aging": df["aging"],
        "Delivering Time": df[col_deliv_time].fillna("").astype(str).str.strip() if col_deliv_time else "",
        "Tentativas": df[col_attempts].fillna("0").astype(str).str.strip() if col_attempts else "0",
        "Motivo Ocorrencia": df[col_onhold_reason].fillna("").astype(str).str.strip() if col_onhold_reason else "",
        "SLA Target": df[col_sla_date].fillna("").astype(str).str.strip() if col_sla_date else "",
        "SLA Tag": df[col_sla_tag].fillna("").astype(str).str.strip() if col_sla_tag else "",
        "Endereco": df[col_addr].fillna("").astype(str).str.strip() if col_addr else "",
    })

    out = out[out["Tracking Number"].str.len() > 5].drop_duplicates(subset=["Tracking Number"], keep="first")
    return out.reset_index(drop=True)


def _pausar_worker_spx():
    """Solicita ao worker da porta 3002 que libere o perfil C:\\PerfilBotShopee antes do download."""
    try:
        requests.post(f"{SHOPEE_WORKER_URL}/fechar", timeout=8)
    except Exception:
        pass


def baixar_planilha_shopee_expedicao():
    """Baixa Forward Order atualizado do SPX usando sessao_shopee (com lock seguro)."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    for arq in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
        try:
            os.remove(arq)
        except Exception:
            pass

    _pausar_worker_spx()

    with sync_playwright() as p:
        with sessao_shopee(p, user_data_dir=USER_DATA_DIR, headless_fallback=True) as page:
            page.set_default_navigation_timeout(60000)
            print("[SHOPEE EXP] 🌐 Acessando portal SPX...")
            page.goto("https://spx.shopee.com.br/#/index", wait_until="domcontentloaded")

            menu_pedidos = page.locator("span.sub-menu-title", has_text="Pedidos").first
            menu_pedidos.wait_for(state="visible", timeout=60000)
            menu_pedidos.click()

            submenu_rastreio = page.locator("a[title='Rastreio de pedidos']").first
            submenu_rastreio.wait_for(state="visible", timeout=15000)
            submenu_rastreio.click()

            btn_exportar = page.locator("button", has_text="Exportar").first
            btn_exportar.wait_for(state="visible", timeout=60000)
            btn_exportar.hover()
            page.locator("div.ssc-dropdown-item", has_text="Exportar Pedido Avançado").click()

            for st_nome in ("Delivering", "OnHold", "Hub_Assigned", "Hub_Assigning", "Hub_Received"):
                linha_st = page.locator("div.s-tree-node__content").filter(
                    has=page.locator(f"span.ssc-tree-node__label:text-is('{st_nome}')")
                )
                linha_st.locator("label.ssc-checkbox-wrapper").click()

            conta_div = page.locator("div.ssc-form-item", has_text="Conta do pedido:")
            conta_div.locator("span.ssc-tree-node__label", has_text="All").first.click()
            page.locator("button.ssc-btn-type-primary", has_text="Confirmar").click()

            print("[SHOPEE EXP] ⏳ Aguardando SPX gerar Forward Order...")
            tarefa_row = page.locator("div.task-row", has_text="Forward Order").first
            botao_baixar = tarefa_row.locator("button", has_text="Baixar")
            botao_baixar.wait_for(state="visible", timeout=300000)

            with page.expect_download() as dl_info:
                botao_baixar.click()
            download = dl_info.value
            caminho_arq = os.path.join(DOWNLOAD_DIR, download.suggested_filename)
            download.save_as(caminho_arq)

            if caminho_arq.lower().endswith(".zip"):
                with zipfile.ZipFile(caminho_arq, "r") as zf:
                    zf.extractall(DOWNLOAD_DIR)
                arqs = glob.glob(os.path.join(DOWNLOAD_DIR, "*.xlsx")) + glob.glob(os.path.join(DOWNLOAD_DIR, "*.csv"))
                caminho_arq = max(arqs, key=os.path.getmtime) if arqs else caminho_arq

            print(f"[SHOPEE EXP] ✅ Arquivo baixado: {os.path.basename(caminho_arq)}")
            return caminho_arq


def sincronizar_shopee_google_sheets(df_shopee):
    """Envia resumo/dados da Shopee para a aba Shopee_Expedicao na planilha acareaBase."""
    if df_shopee is None or df_shopee.empty:
        return False
    try:
        from google_utils import get_gspread_client
        import gspread

        cliente = get_gspread_client()
        planilha = cliente.open(os.getenv("NOME_PLANILHA", "acareaBase"))
        try:
            aba = planilha.worksheet("Shopee_Expedicao")
        except gspread.exceptions.WorksheetNotFound:
            aba = planilha.add_worksheet(title="Shopee_Expedicao", rows="5000", cols="20")

        df_env = df_shopee.copy().fillna("").astype(str)
        df_env["Atualizado_Em"] = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        valores = [df_env.columns.tolist()] + df_env.values.tolist()
        aba.clear()
        aba.update("A1", valores)
        print(f"[SHOPEE EXP] ☁️ Sincronizados {len(df_env)} pacotes em 'acareaBase > Shopee_Expedicao'.")
        return True
    except Exception as e:
        print(f"[SHOPEE EXP] ⚠️ Aviso ao sincronizar Shopee_Expedicao no Sheets: {e}")
        return False


def atualizar_expedicao_shopee(usar_ultimo_download=False, sincronizar_sheets=True):
    """
    Baixa (ou lê o último download) do Forward Order da Shopee, gera `shopee_consolidado.xlsx`
    com coluna `aging` e retorna o DataFrame consolidado.
    """
    caminho = None
    if usar_ultimo_download:
        arqs = glob.glob(os.path.join(DOWNLOAD_DIR, "*.csv")) + glob.glob(os.path.join(DOWNLOAD_DIR, "*.xlsx"))
        if arqs:
            caminho = max(arqs, key=os.path.getmtime)
    if not caminho:
        caminho = baixar_planilha_shopee_expedicao()
    if not caminho:
        return pd.DataFrame()

    df_bruto = ler_planilha_shopee_segura(caminho)
    df_proc = processar_dataframe_shopee(df_bruto)
    if df_proc.empty:
        return df_proc

    tmp_path = ARQUIVO_SAIDA_SHOPEE.replace(".xlsx", "_tmp.xlsx")
    df_proc.to_excel(tmp_path, index=False)
    os.replace(tmp_path, ARQUIVO_SAIDA_SHOPEE)
    print(f"[SHOPEE EXP] ✅ Salvo '{ARQUIVO_SAIDA_SHOPEE}' com {len(df_proc)} pacotes.")

    if sincronizar_sheets:
        sincronizar_shopee_google_sheets(df_proc)

    return df_proc


def carregar_shopee_consolidado():
    if os.path.exists(ARQUIVO_SAIDA_SHOPEE):
        try:
            df = pd.read_excel(ARQUIVO_SAIDA_SHOPEE, dtype={"Tracking Number": str, "CEP": str})
            if not df.empty:
                df["aging"] = pd.to_numeric(df.get("aging", 0), errors="coerce").fillna(0).astype(int)
                return df
        except Exception:
            pass
    # Fallback: processa o CSV mais recente em downloads_shopee
    arqs = glob.glob(os.path.join(DOWNLOAD_DIR, "*.csv")) + glob.glob(os.path.join(DOWNLOAD_DIR, "*.xlsx"))
    if arqs:
        mais_recente = max(arqs, key=os.path.getmtime)
        return processar_dataframe_shopee(ler_planilha_shopee_segura(mais_recente))
    return pd.DataFrame()


def _faixa_aging_shopee(dias):
    d = int(dias or 0)
    if d <= 0:
        return "D0"
    if d == 1:
        return "D1"
    if d == 2:
        return "D2"
    return "D3+"


def _montar_html_em_rota_shopee(df_rota, titulo):
    """Monta tabela HTML compacta Em Rota Shopee por Motorista x Aging (D0, D1, D2, D3+)."""
    df_em_rota = df_rota[df_rota["Status"] == "Em Rota"].copy()
    if df_em_rota.empty:
        return ""

    df_em_rota["Faixa"] = df_em_rota["aging"].apply(_faixa_aging_shopee)
    faixas = ["D0", "D1", "D2", "D3+"]

    pt = pd.pivot_table(
        df_em_rota,
        values="Tracking Number",
        index=["Cidade", "Motorista"],
        columns="Faixa",
        aggfunc="count",
        fill_value=0,
    )
    for f in faixas:
        if f not in pt.columns:
            pt[f] = 0
    pt = pt[faixas]
    pt["Total"] = pt.sum(axis=1)

    hora_str = datetime.now().strftime("%d/%m %H:%M")
    totais_gerais = {f: int(pt[f].sum()) for f in faixas}
    total_tudo = int(pt["Total"].sum())
    qtd_base = int((df_rota["Status"].isin(["Em Base", "Expedir"])).sum())
    qtd_ocor = int((df_rota["Status"] == "Ocorrência").sum())

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8" />
        <style>
            body {{ margin: 0; padding: 12px; background: #0f172a; font-family: 'Segoe UI', Calibri, Arial, sans-serif; }}
            #card {{ display: inline-block; min-width: 680px; background: #ffffff; border-radius: 10px; overflow: hidden; box-shadow: 0 4px 16px rgba(0,0,0,0.25); }}
            .hdr {{ background: linear-gradient(90deg, #ee4d2d, #ff6b35); color: #fff; padding: 12px 16px; display: flex; justify-content: space-between; align-items: center; }}
            .hdr-title {{ font-size: 18px; font-weight: 700; }}
            .hdr-sub {{ font-size: 12px; opacity: 0.92; }}
            .strip {{ background: #fff7ed; color: #9a3412; padding: 7px 16px; font-size: 13px; font-weight: 600; border-bottom: 1px solid #fed7aa; }}
            table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
            th {{ background: #1e293b; color: #fff; padding: 7px 8px; text-align: right; }}
            th.left {{ text-align: left; padding-left: 14px; }}
            td {{ padding: 5px 8px; border-bottom: 1px solid #e2e8f0; text-align: right; color: #0f172a; }}
            td.left {{ text-align: left; }}
            tr.cid td {{ background: #ffedd5; font-weight: 700; color: #7c2d12; padding-left: 14px; }}
            tr.mot td.left {{ padding-left: 28px; }}
            td.crit {{ color: #dc2626; font-weight: 700; }}
            tr.tot td {{ background: #1e293b; color: #fff; font-weight: 700; padding: 8px; }}
            tr.tot td.left {{ padding-left: 14px; }}
        </style>
    </head>
    <body>
        <div id="card">
            <div class="hdr">
                <div class="hdr-title">🟧 SHOPEE EM ROTA + AGING — {titulo}</div>
                <div class="hdr-sub">{hora_str}</div>
            </div>
            <div class="strip">
                🚚 Em Rota: {total_tudo} &nbsp;|&nbsp; 📦 Em Base/Expedir: {qtd_base} &nbsp;|&nbsp; ⚠️ Ocorrência: {qtd_ocor} &nbsp;|&nbsp; 🔥 Críticos (D2+): {totais_gerais['D2'] + totais_gerais['D3+']}
            </div>
            <table>
                <thead>
                    <tr>
                        <th class="left">CIDADE / MOTORISTA</th>
                        <th style="width:55px;">D0</th>
                        <th style="width:55px;">D1</th>
                        <th style="width:55px;">D2</th>
                        <th style="width:55px;">D3+</th>
                        <th style="width:72px;">Total</th>
                    </tr>
                </thead>
                <tbody>
    """

    for cidade in sorted(df_em_rota["Cidade"].unique()):
        if cidade not in pt.index.get_level_values(0):
            continue
        sub = pt.loc[cidade].sort_values(by=["D3+", "D2", "Total"], ascending=False)
        cid_tot = {f: int(sub[f].sum()) for f in faixas}
        cid_sum = int(sub["Total"].sum())
        html += (
            f"<tr class='cid'><td class='left'>📍 {cidade}</td>"
            f"<td>{cid_tot['D0'] or ''}</td>"
            f"<td>{cid_tot['D1'] or ''}</td>"
            f"<td class='{'crit' if cid_tot['D2'] else ''}'>{cid_tot['D2'] or ''}</td>"
            f"<td class='{'crit' if cid_tot['D3+'] else ''}'>{cid_tot['D3+'] or ''}</td>"
            f"<td>{cid_sum}</td></tr>"
        )
        for mot, row in sub.iterrows():
            d0, d1, d2, d3, tot = int(row["D0"]), int(row["D1"]), int(row["D2"]), int(row["D3+"]), int(row["Total"])
            html += (
                f"<tr class='mot'><td class='left'>{mot}</td>"
                f"<td>{d0 or ''}</td>"
                f"<td>{d1 or ''}</td>"
                f"<td class='{'crit' if d2 else ''}'>{d2 or ''}</td>"
                f"<td class='{'crit' if d3 else ''}'>{d3 or ''}</td>"
                f"<td><b>{tot}</b></td></tr>"
            )

    html += (
        f"<tr class='tot'><td class='left'>TOTAL EM ROTA</td>"
        f"<td>{totais_gerais['D0']}</td>"
        f"<td>{totais_gerais['D1']}</td>"
        f"<td>{totais_gerais['D2']}</td>"
        f"<td>{totais_gerais['D3+']}</td>"
        f"<td>{total_tudo}</td></tr>"
        f"</tbody></table></div></body></html>"
    )
    return html


def gerar_prints_em_rota_shopee(df_shopee=None):
    """Gera prints PNG de Em Rota + Aging da Shopee por região para envio no WhatsApp."""
    df = df_shopee if df_shopee is not None else carregar_shopee_consolidado()
    if df.empty:
        return [], "Sem dados consolidados da Shopee."

    imagens = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1200, "height": 1600})
        try:
            for nome_rota, cidades in ROTAS_SHOPEE.items():
                cidades_norm = {_normalizar_chave(c) for c in cidades}
                df_reg = df[df["Cidade"].apply(_normalizar_chave).isin(cidades_norm)]
                if df_reg.empty or (df_reg["Status"] == "Em Rota").sum() == 0:
                    continue
                titulo = nome_rota.replace("_", " ").upper()
                html = _montar_html_em_rota_shopee(df_reg, titulo)
                if not html:
                    continue
                caminho_png = os.path.join(DIRETORIO_BASE, f"em_rota_shopee_{nome_rota}.png")
                page.set_content(html)
                page.locator("#card").wait_for(state="visible", timeout=10000)
                page.locator("#card").screenshot(path=caminho_png)
                imagens.append((nome_rota, caminho_png))
        finally:
            browser.close()

    return imagens, "OK"


if __name__ == "__main__":
    usar_local = "--local" in sys.argv
    df_res = atualizar_expedicao_shopee(usar_ultimo_download=usar_local, sincronizar_sheets=not usar_local)
    print(f"Total Shopee: {len(df_res)} | Em Rota: {(df_res['Status'] == 'Em Rota').sum() if not df_res.empty else 0}")
    if not df_res.empty:
        imgs, msg = gerar_prints_em_rota_shopee(df_res)
        print("Prints gerados:", imgs)
