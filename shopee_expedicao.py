import glob
import json
import os
import re
import sys
import time
import unicodedata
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
ARQUIVO_IMILE_REF = os.path.join(DIRETORIO_BASE, "latencia_consolidada.xlsx")
ARQUIVO_OVERRIDE_MOTORISTAS = os.path.join(DIRETORIO_BASE, "motoristas_shopee_cidades.json")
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
        "Nova União",
        "Sem-Peixe",
        "Sem Peixe",
    ],
    "Barao_SB_Catas": ["Barão de Cocais", "Santa Bárbara", "Catas Altas"],
}

BASE_POR_ROTA_SHOPEE = {
    "Joao_Monlevade": "JML",
    "Interior": "JML",
    "JML_Outros_Motoristas": "JML",
    "Barao_SB_Catas": "SNB",
}

ORDEM_STATUS_SHOPEE = ["Em Rota", "Ocorrência", "Expedir", "Em Base"]


def _normalizar_nome_motorista(nome):
    s = unicodedata.normalize("NFKD", str(nome or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).upper()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^A-Z0-9\s]", " ", s)
    return " ".join(s.split())


def carregar_mapa_motoristas_cidade(caminho_imile=ARQUIVO_IMILE_REF, caminho_override=ARQUIVO_OVERRIDE_MOTORISTAS):
    """
    Constrói mapa normalizado (Motorista -> Cidade) usando:
      1) latencia_consolidada.xlsx (motoristas em comum com a iMile)
      2) motoristas_shopee_cidades.json (overrides opcionais para motoristas exclusivos Shopee)
    Permite classificar a cidade e a base (JML vs SNB) mesmo quando o export Shopee não traz coluna de CEP.
    """
    mapa = {}
    if caminho_imile and os.path.exists(caminho_imile):
        try:
            dfi = pd.read_excel(caminho_imile, dtype=str)
            dfi.columns = dfi.columns.astype(str).str.strip()
            if "Type" in dfi.columns:
                dfi = dfi[dfi["Type"].astype(str).str.upper() != "CLOSED"]
            col_m = next((c for c in dfi.columns if "driver name" in c.lower()), None)
            col_c1 = next((c for c in dfi.columns if "consignee city" in c.lower()), None)
            col_c2 = next((c for c in dfi.columns if "destination city" in c.lower()), None)
            if col_m and (col_c1 or col_c2):
                serie_c = dfi[col_c1].fillna(dfi[col_c2]) if (col_c1 and col_c2) else dfi[col_c1 or col_c2]
                dfi["_cid"] = serie_c.fillna("").astype(str).str.strip()
                dfi = dfi[dfi["_cid"] != ""]
                for mot, grp in dfi.dropna(subset=[col_m]).groupby(col_m):
                    cid_moda = grp["_cid"].mode()
                    if cid_moda.empty:
                        continue
                    cid = str(cid_moda.iloc[0]).strip()
                    n = _normalizar_nome_motorista(mot)
                    toks = n.split()
                    if not toks:
                        continue
                    chaves = {n}
                    if len(toks) >= 3:
                        chaves.add(" ".join(toks[:3]))
                    if len(toks) >= 2:
                        chaves.add(" ".join(toks[:2]))
                        chaves.add(f"{toks[0]} {toks[-1]}")
                    for k in chaves:
                        if len(k) >= 6 and k not in mapa:
                            mapa[k] = cid
        except Exception as e:
            print(f"[SHOPEE EXP] Aviso ao ler mapa de motoristas da iMile: {e}")

    if caminho_override and os.path.exists(caminho_override):
        try:
            with open(caminho_override, "r", encoding="utf-8") as f:
                ov = json.load(f)
            if isinstance(ov, dict):
                for mot, cid in ov.items():
                    n = _normalizar_nome_motorista(mot)
                    toks = n.split()
                    if n and cid:
                        mapa[n] = str(cid).strip()
                        if len(toks) >= 2:
                            mapa[" ".join(toks[:2])] = str(cid).strip()
        except Exception as e:
            print(f"[SHOPEE EXP] Aviso ao ler motoristas_shopee_cidades.json: {e}")

    return mapa


def _resolver_cidade_por_motorista(nome_mot, mapa_motoristas):
    if not nome_mot or not mapa_motoristas:
        return ""
    n = _normalizar_nome_motorista(nome_mot)
    if not n:
        return ""
    toks = n.split()
    candidatos = [n]
    if len(toks) >= 3:
        candidatos.append(" ".join(toks[:3]))
    if len(toks) >= 2:
        candidatos.append(" ".join(toks[:2]))
        candidatos.append(f"{toks[0]} {toks[-1]}")
    for k in candidatos:
        if k in mapa_motoristas:
            return mapa_motoristas[k]
    return ""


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


def processar_dataframe_shopee(df_bruto, mapa_ceps=None, data_referencia=None, mapa_motoristas=None):
    """
    Normaliza o Forward Order da Shopee SPX, filtra pedidos da nossa estação,
    mapeia Cidade (por CEP quando disponível, ou por Motorista via base iMile/override quando o export
    da Shopee omitir colunas de CEP) e calcula o Aging em dias sem movimentar (última movimentação real
    entre Current Station Received Time, Received Time, Pick Up Time, Delivering Time e OnHold Time).
    """
    if df_bruto is None or df_bruto.empty:
        return pd.DataFrame()

    df = df_bruto.copy()
    df.columns = df.columns.astype(str).str.strip()

    col_br = _encontrar_coluna(df, ["SLS Tracking Number", "Tracking Number"], ["tracking number", "rastreamento"])
    col_station = _encontrar_coluna(df, ["Current Station", "Estação Atual", "Estacao Atual"], ["current station"])
    col_dest_station = _encontrar_coluna(df, ["Destination Station", "Estação de Destino"], ["destination station"])
    col_cep = _encontrar_coluna(df, ["Zipcode Name", "Postal Code", "CEP"], ["zipcode", "postal", "cep"])
    col_cep_fb = (
        _encontrar_coluna(df.drop(columns=[col_cep]), ["Postal Code", "Zipcode Name", "CEP"], ["postal", "zipcode", "cep"])
        if col_cep
        else None
    )
    col_driver = _encontrar_coluna(df, ["Driver Name", "Motorista", "Entregador"], ["driver name", "motorista"])
    col_driver_phone = _encontrar_coluna(df, ["Driver Phone", "Telefone do Motorista"], ["driver phone"])
    col_status = _encontrar_coluna(df, ["Status", "Order Status"], ["status"])
    col_rec_time = _encontrar_coluna(
        df,
        ["Current Station Received Time", "Hora de Recebimento na Estação Atual", "Received Time"],
        ["current station received", "received time", "recebimento"],
    )
    col_rec_fallback = (
        _encontrar_coluna(
            df.drop(columns=[col_rec_time]),
            ["Received Time"],
            ["received time"],
        )
        if col_rec_time
        else None
    )
    col_pickup_time = _encontrar_coluna(df, ["Pick Up Time", "Pickup Time"], ["pick up time", "pickup time"])
    col_deliv_time = _encontrar_coluna(df, ["Delivering Time", "Horário de Entrega"], ["delivering time"])
    col_onhold_time = _encontrar_coluna(df, ["OnHold Time", "On Hold Time"], ["onhold time", "on hold time"])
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

    # Motorista normalizado (precisamos antes para fallback de cidade quando não há CEP)
    if col_driver:
        df["Motorista"] = df[col_driver].fillna("").astype(str).str.strip()
        df.loc[df["Motorista"].str.lower().isin(["", "nan", "none", "-"]), "Motorista"] = "(Sem Motorista)"
    else:
        df["Motorista"] = "(Sem Motorista)"

    # Mapeia CEP -> Cidade (só carrega base_ceps.xlsx se houver coluna de CEP preenchida!)
    tem_cep_valido = False
    if col_cep:
        serie_cep = df[col_cep].fillna("").astype(str).str.replace(r"\D", "", regex=True)
        if col_cep_fb:
            serie_cep_fb = df[col_cep_fb].fillna("").astype(str).str.replace(r"\D", "", regex=True)
            serie_cep = serie_cep.where(serie_cep.str.len() >= 5, serie_cep_fb)
        df["CEP"] = serie_cep
        tem_cep_valido = bool((df["CEP"].str.len() >= 5).any())
    else:
        df["CEP"] = ""

    if tem_cep_valido:
        mapa = mapa_ceps if mapa_ceps is not None else carregar_mapa_ceps()
        df["Cidade"] = df["CEP"].map(mapa).fillna("")
    else:
        df["Cidade"] = ""

    # Fallback inteligente: quando a Shopee omite CEP (export 55 colunas), deduz Cidade pelo Motorista!
    mask_sem_cid = df["Cidade"].astype(str).str.strip() == ""
    if mask_sem_cid.any():
        mapa_mot = mapa_motoristas if mapa_motoristas is not None else carregar_mapa_motoristas_cidade()
        if mapa_mot:
            df.loc[mask_sem_cid, "Cidade"] = df.loc[mask_sem_cid, "Motorista"].apply(
                lambda m: _resolver_cidade_por_motorista(m, mapa_mot)
            )

    # Exclui coletas/reversas destinadas a outros estados/hubs (mantém entrega local da nossa estação)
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

    # Rótulo claro quando não há CEP na planilha nem motorista mapeado
    sem_cid_mask = df["Cidade"].astype(str).str.strip() == ""
    if sem_cid_mask.any():
        df.loc[sem_cid_mask & (df["Motorista"] != "(Sem Motorista)"), "Cidade"] = "Sem Cidade (XPT-JML)"
        df.loc[sem_cid_mask & (df["Motorista"] == "(Sem Motorista)"), "Cidade"] = "Sem CEP na Planilha"

    # Mapeia Base_Envio (SNB para Barão/SB/Catas Altas; JML para Monlevade + Interior incluindo São Gonçalo)
    snb_norm = {_normalizar_chave(c) for c in ROTAS_SHOPEE["Barao_SB_Catas"]}
    df["Base_Envio"] = df["Cidade"].apply(lambda c: "SNB" if _normalizar_chave(c) in snb_norm else "JML")

    # Calcula Aging (dias sem movimentar) usando a ÚLTIMA movimentação real entre:
    # Current Station Received Time, Received Time, Pick Up Time (saída do motorista!), Delivering Time e OnHold Time.
    hoje_ref = pd.Timestamp(data_referencia or datetime.now()).normalize()
    dt_rec = _parsear_datas_shopee(df[col_rec_time]) if col_rec_time else pd.Series(pd.NaT, index=df.index)
    dt_rec_fb = _parsear_datas_shopee(df[col_rec_fallback]) if col_rec_fallback else pd.Series(pd.NaT, index=df.index)
    dt_rec_efetiva = dt_rec.fillna(dt_rec_fb)

    dt_pickup = _parsear_datas_shopee(df[col_pickup_time]) if col_pickup_time else pd.Series(pd.NaT, index=df.index)
    dt_deliv = _parsear_datas_shopee(df[col_deliv_time]) if col_deliv_time else pd.Series(pd.NaT, index=df.index)
    dt_onhold = _parsear_datas_shopee(df[col_onhold_time]) if col_onhold_time else pd.Series(pd.NaT, index=df.index)

    df_datas_mov = pd.concat([dt_rec_efetiva, dt_pickup, dt_deliv, dt_onhold], axis=1)
    dt_ultima_mov = df_datas_mov.max(axis=1)

    df["Data_Recebimento"] = dt_rec_efetiva.dt.strftime("%d/%m/%Y %H:%M").fillna("")
    df["Ultima_Movimentacao"] = dt_ultima_mov.dt.strftime("%d/%m/%Y %H:%M").fillna("")
    df["aging_chegada"] = (hoje_ref - dt_rec_efetiva.dt.normalize()).dt.days.clip(lower=0).fillna(0).astype(int)
    df["aging"] = (hoje_ref - dt_ultima_mov.dt.normalize()).dt.days.clip(lower=0).fillna(0).astype(int)

    df["Status_Original"] = df[col_status].astype(str).str.strip()
    df["Status"] = df["Status_Original"].replace(MAPEAMENTO_STATUS_SHOPEE)

    out = pd.DataFrame({
        "Tracking Number": df[col_br].astype(str).str.strip(),
        "Base": "XPT-JML",
        "Base_Envio": df["Base_Envio"],
        "Cidade": df["Cidade"].astype(str).str.strip(),
        "CEP": df["CEP"],
        "Motorista": df["Motorista"],
        "Telefone Motorista": df[col_driver_phone].fillna("").astype(str).str.strip() if col_driver_phone else "",
        "Status": df["Status"],
        "Status_Original": df["Status_Original"],
        "Data_Recebimento": df["Data_Recebimento"],
        "Ultima_Movimentacao": df["Ultima_Movimentacao"],
        "aging": df["aging"],
        "aging_chegada": df["aging_chegada"],
        "Delivering Time": df[col_deliv_time].fillna("").astype(str).str.strip() if col_deliv_time else "",
        "OnHold Time": df[col_onhold_time].fillna("").astype(str).str.strip() if col_onhold_time else "",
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
    time.sleep(1.5)

    with sync_playwright() as p:
        with sessao_shopee(p, user_data_dir=USER_DATA_DIR, headless_fallback=True) as page:
            page.set_default_navigation_timeout(60000)
            try:
                print("[SHOPEE EXP] 🌐 Acessando Rastreio de Pedidos SPX...")
                page.goto("https://spx.shopee.com.br/#/orderTracking", wait_until="domcontentloaded")
                page.wait_for_timeout(2500)

                if page.locator("text=Automated access to this page is restricted").count() > 0:
                    raise RuntimeError(
                        "SPX bloqueou acesso automatizado ('Automated access to this page is restricted'). "
                        "Exporte o Forward Order manualmente no navegador e salve em Downloads ou c:\\bots\\downloads_shopee (use /suporte_local)."
                    )

                btn_exportar = page.locator("button", has_text="Exportar").first
                try:
                    btn_exportar.wait_for(state="visible", timeout=25000)
                except Exception:
                    page.goto("https://spx.shopee.com.br/#/index", wait_until="domcontentloaded")
                    menu_pedidos = page.locator("span.sub-menu-title", has_text="Pedidos").first
                    menu_pedidos.wait_for(state="visible", timeout=60000)
                    menu_pedidos.click()
                    submenu_rastreio = page.locator("a[title='Rastreio de pedidos']").first
                    submenu_rastreio.wait_for(state="visible", timeout=15000)
                    submenu_rastreio.click()
                    btn_exportar.wait_for(state="visible", timeout=60000)

                item_avancado = page.locator("div.ssc-dropdown-item", has_text="Exportar Pedido Avançado").first
                btn_exportar.hover()
                try:
                    item_avancado.wait_for(state="visible", timeout=4000)
                except Exception:
                    btn_exportar.click()
                    item_avancado.wait_for(state="visible", timeout=10000)
                item_avancado.click()

                page.locator("div.s-tree-node__content").first.wait_for(state="visible", timeout=20000)
                for st_nome in ("Delivering", "OnHold", "Hub_Assigned", "Hub_Assigning", "Hub_Received"):
                    linha_st = page.locator("div.s-tree-node__content").filter(
                        has=page.locator(f"span.ssc-tree-node__label:text-is('{st_nome}')")
                    )
                    if linha_st.count() > 0:
                        linha_st.first.locator("label.ssc-checkbox-wrapper").click()

                conta_div = page.locator("div.ssc-form-item", has_text="Conta do pedido:")
                if conta_div.count() > 0:
                    conta_div.first.locator("span.ssc-tree-node__label", has_text="All").first.click()
                page.locator("button.ssc-btn-type-primary", has_text="Confirmar").first.click()

                page.wait_for_timeout(3000)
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
            except Exception as e:
                try:
                    page.screenshot(path=os.path.join(DIRETORIO_BASE, "error_shopee_expedicao.png"))
                except Exception:
                    pass
                raise e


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


def _encontrar_ultimo_forward_local():
    """Localiza o Forward Order mais recente em downloads_shopee ou na pasta Downloads do Windows."""
    candidatos = []
    pastas = [DOWNLOAD_DIR, os.path.join(os.path.expanduser("~"), "Downloads")]
    padroes = [
        "*forward*order*.csv",
        "*forward*order*.xlsx",
        "*forward*order*.zip",
    ]
    for pasta in pastas:
        if not pasta or not os.path.isdir(pasta):
            continue
        if pasta == DOWNLOAD_DIR:
            candidatos.extend(glob.glob(os.path.join(pasta, "*.csv")))
            candidatos.extend(glob.glob(os.path.join(pasta, "*.xlsx")))
            candidatos.extend(glob.glob(os.path.join(pasta, "*.zip")))
        else:
            for pad in padroes:
                candidatos.extend(glob.glob(os.path.join(pasta, pad)))

    if not candidatos:
        return None
    escolhido = max(candidatos, key=os.path.getmtime)
    if escolhido.lower().endswith(".zip"):
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        with zipfile.ZipFile(escolhido, "r") as zf:
            zf.extractall(DOWNLOAD_DIR)
        extraidos = glob.glob(os.path.join(DOWNLOAD_DIR, "*.csv")) + glob.glob(os.path.join(DOWNLOAD_DIR, "*.xlsx"))
        if extraidos:
            return max(extraidos, key=os.path.getmtime)
    return escolhido


def atualizar_expedicao_shopee(usar_ultimo_download=False, sincronizar_sheets=True):
    """
    Baixa (ou lê o último download local em downloads_shopee/Downloads) do Forward Order da Shopee,
    gera `shopee_consolidado.xlsx` com coluna `aging` (dias sem movimentar) e retorna o DataFrame.
    """
    caminho = None
    if usar_ultimo_download:
        caminho = _encontrar_ultimo_forward_local()
    if not caminho and not usar_ultimo_download:
        try:
            caminho = baixar_planilha_shopee_expedicao()
        except Exception as e:
            fallback = _encontrar_ultimo_forward_local()
            if fallback:
                print(f"[SHOPEE EXP] ⚠️ Download automático bloqueado/falhou ({e}). Usando arquivo local: {os.path.basename(fallback)}")
                caminho = fallback
            else:
                raise e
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


def _bucket_aging_shopee(dias, cap=7):
    try:
        d = int(float(dias))
    except Exception:
        d = 0
    if d < 0:
        d = 0
    return cap if d >= cap else d


def _classe_celula_aging_shopee(ag, val):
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


def _montar_html_em_rota_shopee(df_rota, titulo, subtitulo_base="", cap_dias=7, tema="rota"):
    """
    Monta tabela HTML de Aging da Latência Shopee (colunas 0d, 1d, 2d, ..., 7d+ sem movimentar),
    agrupada por Status -> Cidade -> Motorista, ordenando e destacando os mais atrasados.
    tema='rota' (laranja Shopee, grupos de suporte) | tema='base' (vinho/âmbar escuro, liderança).
    """
    df_ativos = df_rota[df_rota["Status"].isin(ORDEM_STATUS_SHOPEE)].copy()
    if df_ativos.empty:
        return ""

    df_ativos["aging_num"] = pd.to_numeric(df_ativos["aging"], errors="coerce").fillna(0).clip(lower=0).astype(int)
    df_ativos["aging_col"] = df_ativos["aging_num"].apply(lambda x: _bucket_aging_shopee(x, cap=cap_dias))
    df_ativos["Motorista"] = (
        df_ativos["Motorista"]
        .fillna("(Na Base / Sem Motorista)")
        .astype(str)
        .str.strip()
        .replace({"": "(Na Base / Sem Motorista)", "(Sem Motorista)": "(Na Base / Sem Motorista)"})
    )

    agings_presentes = {int(x) for x in df_ativos["aging_col"].dropna().unique()}
    agings_presentes.add(0)
    agings = sorted(agings_presentes)
    agings_desc = sorted(agings, reverse=True)

    grouped = df_ativos.groupby(["Status", "Cidade", "Motorista", "aging_col"]).size().reset_index(name="count")

    hora_str = datetime.now().strftime("%d/%m %H:%M")
    total_tudo = int(len(df_ativos))
    qtd_rota = int((df_ativos["Status"] == "Em Rota").sum())
    qtd_base = int(df_ativos["Status"].isin(["Em Base", "Expedir"]).sum())
    qtd_ocor = int((df_ativos["Status"] == "Ocorrência").sum())
    qtd_0d = int((df_ativos["aging_num"] == 0).sum())
    qtd_2p = int((df_ativos["aging_num"] >= 2).sum())
    qtd_4p = int((df_ativos["aging_num"] >= 4).sum())

    largura_min = max(680, 420 + len(agings) * 56)
    if tema == "base":
        grad_hdr = "linear-gradient(90deg, #7c2d12, #b45309)"
        prefixo_hdr = "🏢 SHOPEE NA BASE / EXPEDIR"
    else:
        grad_hdr = "linear-gradient(90deg, #ee4d2d, #ff6b35)"
        prefixo_hdr = "🟧 SHOPEE EM ROTA + OCORRÊNCIA"

    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8" />
    <style>
        body {{ margin: 0; padding: 12px; background: #0f172a; font-family: 'Segoe UI', Calibri, Arial, sans-serif; }}
        #card {{ display: inline-block; min-width: {largura_min}px; background: #ffffff; border-radius: 10px; overflow: hidden; box-shadow: 0 4px 18px rgba(0,0,0,0.28); }}
        .hdr {{ background: {grad_hdr}; color: #fff; padding: 12px 16px; display: flex; justify-content: space-between; align-items: center; gap: 24px; }}
        .hdr-title {{ font-size: 16.5px; font-weight: 800; }}
        .hdr-sub {{ font-size: 12px; opacity: 0.94; white-space: nowrap; }}
        .strip {{ background: #fff7ed; color: #7c2d12; padding: 8px 16px; font-size: 12.5px; font-weight: 600; border-bottom: 1px solid #fed7aa; display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }}
        .pill {{ padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 700; }}
        .pill-ok {{ background: #dcfce7; color: #166534; }}
        .pill-orange {{ background: #ffedd5; color: #c2410c; }}
        .pill-crit {{ background: #dc2626; color: #ffffff; }}
        .legenda {{ background: #ffffff; color: #475569; padding: 5px 16px; font-size: 11px; border-bottom: 1px solid #e2e8f0; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
        th {{ background: #1e293b; color: #fff; padding: 7px 6px; text-align: center; font-weight: 700; }}
        th.left {{ text-align: left; padding-left: 14px; }}
        th.th-warn {{ background: #713f12; }}
        th.th-orange {{ background: #9a3412; }}
        th.th-crit {{ background: #991b1b; }}
        td {{ padding: 5px 6px; border-bottom: 1px solid #e2e8f0; text-align: center; color: #0f172a; }}
        td.left {{ text-align: left; white-space: nowrap; }}
        tr.st-row td {{ background: #ffedd5; color: #9a3412; font-weight: 800; border-top: 2px solid #fdba74; }}
        tr.st-row td.left {{ padding-left: 10px; }}
        tr.cid-row td {{ background: #f8fafc; font-weight: 700; color: #0f172a; }}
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
        tr.tot td {{ background: #1e293b; color: #fff; font-weight: 800; padding: 8px 6px; }}
        tr.tot td.left {{ padding-left: 14px; }}
    </style>
</head>
<body>
    <div id="card">
        <div class="hdr">
            <div class="hdr-title">{prefixo_hdr} — {titulo}</div>
            <div class="hdr-sub">{subtitulo_base + ' • ' if subtitulo_base else ''}{hora_str}</div>
        </div>
        <div class="strip">
            <span>🚚 Em Rota: <b>{qtd_rota}</b></span>
            <span>📦 Base/Expedir: <b>{qtd_base}</b></span>
            <span>⚠️ Ocorrência: <b>{qtd_ocor}</b></span>
            <span class="pill pill-ok">0d (Hoje): {qtd_0d}</span>
            <span class="pill pill-orange">2d+: {qtd_2p}</span>
            <span class="pill pill-crit">🔥 4d+: {qtd_4p}</span>
        </div>
        <div class="legenda">
            Colunas = <b>dias sem movimentar</b> (último Pick Up/Delivering/OnHold/Recebimento) • Mais atrasados no topo (🔥 = 4d+ | ⚠️ = 2d–3d)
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
        rot = f"{cap_dias}d+" if ag >= cap_dias else f"{ag}d"
        html += f"<th class='{th_cls}' style='width:50px;'>{rot}</th>"
    html += "<th style='width:68px;'>Total</th></tr></thead><tbody>"

    def _chave_ord(cnts):
        return tuple(int(cnts.get(ag, 0)) for ag in agings_desc) + (sum(int(cnts.get(ag, 0)) for ag in agings_desc),)

    totais_gerais = {ag: 0 for ag in agings}

    for status in ORDEM_STATUS_SHOPEE:
        df_st = grouped[grouped["Status"] == status]
        if df_st.empty:
            continue
        st_cnt = {ag: int(df_st[df_st["aging_col"] == ag]["count"].sum()) for ag in agings}
        st_sum = sum(st_cnt.values())
        for ag in agings:
            totais_gerais[ag] += st_cnt[ag]

        html += f"<tr class='st-row'><td class='left'>▸ {status}</td>"
        for ag in agings:
            v = st_cnt[ag]
            cls = _classe_celula_aging_shopee(ag, v) if ag >= 2 else ""
            html += f"<td class='{cls}'>{v if v > 0 else ''}</td>"
        html += f"<td>{st_sum}</td></tr>"

        cids_info = []
        for cidade in df_st["Cidade"].unique():
            df_c = df_st[df_st["Cidade"] == cidade]
            c_cnt = {ag: int(df_c[df_c["aging_col"] == ag]["count"].sum()) for ag in agings}
            cids_info.append((cidade, c_cnt, df_c))
        cids_info.sort(key=lambda it: _chave_ord(it[1]), reverse=True)

        for cidade, c_cnt, df_c in cids_info:
            c_sum = sum(c_cnt.values())
            html += f"<tr class='cid-row'><td class='left'>📍 {cidade}</td>"
            for ag in agings:
                v = c_cnt[ag]
                cls = _classe_celula_aging_shopee(ag, v) if ag >= 2 else ""
                html += f"<td class='{cls}'>{v if v > 0 else ''}</td>"
            html += f"<td>{c_sum}</td></tr>"

            mots_info = []
            for mot in df_c["Motorista"].unique():
                df_m = df_c[df_c["Motorista"] == mot]
                m_cnt = {ag: int(df_m[df_m["aging_col"] == ag]["count"].sum()) for ag in agings}
                mots_info.append((mot, m_cnt))
            mots_info.sort(key=lambda it: _chave_ord(it[1]), reverse=True)

            for mot, m_cnt in mots_info:
                m_sum = sum(m_cnt.values())
                tem_4p = any(m_cnt.get(ag, 0) > 0 for ag in agings if ag >= 4)
                tem_2_3 = any(m_cnt.get(ag, 0) > 0 for ag in agings if ag in (2, 3))
                row_cls = "mot-row"
                icone = ""
                if tem_4p:
                    row_cls += " mot-crit"
                    icone = "🔥 "
                elif tem_2_3:
                    row_cls += " mot-warn"
                    icone = "⚠️ "

                html += f"<tr class='{row_cls}'><td class='left'>{icone}{mot}</td>"
                for ag in agings:
                    v = m_cnt[ag]
                    cls = _classe_celula_aging_shopee(ag, v)
                    html += f"<td class='{cls}'>{v if v > 0 else ''}</td>"
                html += f"<td class='tot-col'>{m_sum}</td></tr>"

    html += "<tr class='tot'><td class='left'>TOTAL GERAL</td>"
    for ag in agings:
        html += f"<td>{totais_gerais[ag]}</td>"
    html += f"<td>{total_tudo}</td></tr></tbody></table></div></body></html>"
    return html


def gerar_prints_shopee_separados(df_shopee=None):
    """
    Gera prints PNG da Shopee separados em:
      - 'em_rota'  : 'Em Rota' + 'Ocorrência' (por região/base -> grupos de suporte)
      - 'restante' : 'Expedir' + 'Em Base' (por base JML / SNB -> privado da liderança)
    """
    df = df_shopee if df_shopee is not None else carregar_shopee_consolidado()
    if df.empty:
        return {"em_rota": [], "restante": []}, "Sem dados consolidados da Shopee."

    resultado = {"em_rota": [], "restante": []}
    df_rota_all = df[df["Status"].isin(["Em Rota", "Ocorrência"])].copy()
    df_rest_all = df[df["Status"].isin(["Expedir", "Em Base"])].copy()

    titulo_map = {
        "Joao_Monlevade": "JML LOCAL (JOÃO MONLEVADE)",
        "Interior": "JML INTERIOR (INCL. SÃO GONÇALO)",
        "JML_Outros_Motoristas": "XPT-JML (DEMAIS MOTORISTAS SHOPEE)",
        "Barao_SB_Catas": "SNB (SANTA BÁRBARA / BARÃO / CATAS ALTAS)",
    }

    todas_cidades_rotas = {
        _normalizar_chave(c)
        for lista in ROTAS_SHOPEE.values()
        for c in lista
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 2400})
        try:
            # 1. EM ROTA + OCORRÊNCIA (por região/base)
            for nome_rota, cidades in ROTAS_SHOPEE.items():
                cidades_norm = {_normalizar_chave(c) for c in cidades}
                df_reg = df_rota_all[df_rota_all["Cidade"].apply(_normalizar_chave).isin(cidades_norm)]
                if df_reg.empty:
                    continue
                base_rota = BASE_POR_ROTA_SHOPEE.get(nome_rota, "JML")
                titulo = titulo_map.get(nome_rota, nome_rota.replace("_", " ").upper())
                html = _montar_html_em_rota_shopee(df_reg, titulo, subtitulo_base=f"Base {base_rota}", tema="rota")
                if not html:
                    continue
                caminho_png = os.path.join(DIRETORIO_BASE, f"em_rota_shopee_{nome_rota}.png")
                page.set_content(html)
                page.locator("#card").wait_for(state="visible", timeout=10000)
                page.locator("#card").screenshot(path=caminho_png)
                resultado["em_rota"].append({"base": base_rota, "rota": nome_rota, "titulo": titulo, "path": caminho_png})

            # 1B. Garante que NENHUM pacote Em Rota/Ocorrência fique de fora caso falte CEP/cidade
            df_outros_rota = df_rota_all[~df_rota_all["Cidade"].apply(_normalizar_chave).isin(todas_cidades_rotas)]
            if not df_outros_rota.empty:
                nome_rota = "JML_Outros_Motoristas"
                titulo = titulo_map[nome_rota]
                html = _montar_html_em_rota_shopee(df_outros_rota, titulo, subtitulo_base="Base JML", tema="rota")
                if html:
                    caminho_png = os.path.join(DIRETORIO_BASE, f"em_rota_shopee_{nome_rota}.png")
                    page.set_content(html)
                    page.locator("#card").wait_for(state="visible", timeout=10000)
                    page.locator("#card").screenshot(path=caminho_png)
                    resultado["em_rota"].append({"base": "JML", "rota": nome_rota, "titulo": titulo, "path": caminho_png})

            # 2. RESTANTE (Na Base / Expedir / Ocorrência -> Liderança, separado por base JML e SNB)
            for base_sp, titulo_base in (
                ("JML", "JML (+ SÃO GONÇALO)"),
                ("SNB", "SNB (SANTA BÁRBARA / BARÃO / CATAS ALTAS)"),
            ):
                if "Base_Envio" in df_rest_all.columns:
                    df_b = df_rest_all[df_rest_all["Base_Envio"].astype(str).str.upper() == base_sp]
                else:
                    snb_norm = {_normalizar_chave(c) for c in ROTAS_SHOPEE["Barao_SB_Catas"]}
                    if base_sp == "SNB":
                        df_b = df_rest_all[df_rest_all["Cidade"].apply(_normalizar_chave).isin(snb_norm)]
                    else:
                        df_b = df_rest_all[~df_rest_all["Cidade"].apply(_normalizar_chave).isin(snb_norm)]
                if df_b.empty:
                    continue
                html = _montar_html_em_rota_shopee(
                    df_b, titulo_base, subtitulo_base=f"Liderança • Base {base_sp}", tema="base"
                )
                if not html:
                    continue
                caminho_png = os.path.join(DIRETORIO_BASE, f"base_shopee_{base_sp}.png")
                page.set_content(html)
                page.locator("#card").wait_for(state="visible", timeout=10000)
                page.locator("#card").screenshot(path=caminho_png)
                resultado["restante"].append({"base": base_sp, "rota": f"Base_{base_sp}", "titulo": titulo_base, "path": caminho_png})
        finally:
            browser.close()

    return resultado, "OK"


def gerar_prints_em_rota_shopee(df_shopee=None):
    """Compatibilidade: retorna lista [(nome_rota, caminho_png)] apenas do bloco EM ROTA."""
    sep, msg = gerar_prints_shopee_separados(df_shopee=df_shopee)
    return [(it["rota"], it["path"]) for it in sep["em_rota"]], msg


if __name__ == "__main__":
    usar_local = "--local" in sys.argv
    df_res = atualizar_expedicao_shopee(usar_ultimo_download=usar_local, sincronizar_sheets=not usar_local)
    print(f"Total Shopee: {len(df_res)} | Em Rota: {(df_res['Status'] == 'Em Rota').sum() if not df_res.empty else 0}")
    if not df_res.empty:
        imgs, msg = gerar_prints_em_rota_shopee(df_res)
        print("Prints gerados:", imgs)
