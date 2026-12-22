import os
from datetime import datetime

import pandas as pd
import plotly.express as px
import streamlit as st

from operacao_db import carregar_logs_at_bot, inicializar_db_operacao
from shopee_expedicao import (
    ARQUIVO_SAIDA_SHOPEE,
    atualizar_expedicao_shopee,
    carregar_shopee_consolidado,
)
from termometro_operacao import (
    ARQUIVO_IMILE,
    analisar_termometro,
    registrar_snapshot_imile,
    registrar_snapshot_shopee,
)

st.set_page_config(
    page_title="Torre de Controle — iMile & Shopee",
    page_icon="🛰️",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    .stApp { background-color: #0b1120; color: #f8fafc; }
    h1, h2, h3 { color: #f8fafc !important; }
    [data-testid="stMetric"] {
        background: linear-gradient(145deg, #162033, #0f172a);
        border: 1px solid #263449;
        border-radius: 12px;
        padding: 14px 16px;
    }
    [data-testid="stMetricValue"] { color: #38bdf8 !important; font-weight: 700; }
    [data-testid="stMetricLabel"] { color: #94a3b8 !important; }
    </style>
    """,
    unsafe_allow_html=True,
)

STATUS_ROTA_IMILE = {
    "out for delivery", "em rota de entrega", "delivering",
    "driver inventory", "assign da", "assigned", "atribuido", "atribuído",
}


def _mtime_str(caminho):
    if not os.path.exists(caminho):
        return "Não encontrado"
    return datetime.fromtimestamp(os.path.getmtime(caminho)).strftime("%d/%m %H:%M")


def _faixa_aging(dias):
    d = int(dias or 0)
    if d <= 0:
        return "D0"
    if d == 1:
        return "D1"
    if d == 2:
        return "D2"
    return "D3+"


@st.cache_data(ttl=45)
def carregar_imile():
    if not os.path.exists(ARQUIVO_IMILE):
        return pd.DataFrame()
    df = pd.read_excel(ARQUIVO_IMILE, dtype=str)
    df.columns = df.columns.astype(str).str.strip()
    if "Type" in df.columns:
        df = df[df["Type"].astype(str).str.upper() != "CLOSED"]
    col_status = next((c for c in df.columns if "last scan type" in c.lower()), None) or next(
        (c for c in df.columns if "waybill status" in c.lower()), None
    )
    col_awb = next((c for c in df.columns if "waybill" in c.lower() and "status" not in c.lower()), df.columns[0])
    col_mot = next((c for c in df.columns if "driver name" in c.lower() or c.lower() == "motorista"), None)
    col_cid = next((c for c in df.columns if "consignee city" in c.lower()), None) or next(
        (c for c in df.columns if "destination city" in c.lower()), None
    )
    df["AWB"] = df[col_awb].astype(str).str.strip()
    df["Base"] = df["Base"].astype(str).str.strip().str.upper() if "Base" in df.columns else "IMILE"
    df["Status"] = df[col_status].astype(str).str.strip() if col_status else "N/A"
    df["Motorista"] = df[col_mot].fillna("(Sem Motorista)").astype(str).str.strip() if col_mot else "(Sem Motorista)"
    df.loc[df["Motorista"].str.lower().isin(["", "nan", "none", "-"]), "Motorista"] = "(Sem Motorista)"
    df["Cidade"] = df[col_cid].fillna("N/A").astype(str).str.strip() if col_cid else "N/A"
    df["aging"] = pd.to_numeric(df["aging"], errors="coerce").fillna(0).astype(int) if "aging" in df.columns else 0
    df["Faixa"] = df["aging"].apply(_faixa_aging)
    df["Em_Rota"] = df["Status"].str.lower().isin(STATUS_ROTA_IMILE) & (df["Motorista"] != "(Sem Motorista)")
    return df


@st.cache_data(ttl=45)
def carregar_shopee():
    df = carregar_shopee_consolidado()
    if df.empty:
        return df
    df = df.copy()
    df["aging"] = pd.to_numeric(df.get("aging", 0), errors="coerce").fillna(0).astype(int)
    df["Faixa"] = df["aging"].apply(_faixa_aging)
    df["Em_Rota"] = df["Status"].astype(str).str.strip() == "Em Rota"
    return df


def main():
    inicializar_db_operacao()

    st.title("🛰️ Torre de Controle Única — iMile & Shopee SPX")

    with st.sidebar:
        st.header("⚙️ Controles")
        st.caption(f"🟩 iMile: `{_mtime_str(ARQUIVO_IMILE)}`")
        st.caption(f"🟧 Shopee: `{_mtime_str(ARQUIVO_SAIDA_SHOPEE)}`")

        if st.button("🔄 Recarregar Painel", use_container_width=True):
            st.cache_data.clear()
            st.rerun()

        if st.button("📥 Atualizar Shopee agora", use_container_width=True):
            with st.spinner("Baixando Forward Order da Shopee SPX..."):
                df_novo = atualizar_expedicao_shopee(usar_ultimo_download=False, sincronizar_sheets=True)
                if not df_novo.empty:
                    registrar_snapshot_shopee(df_novo)
                    st.cache_data.clear()
                    st.success(f"Shopee atualizada: {len(df_novo)} pacotes!")
                else:
                    st.error("Não foi possível atualizar a Shopee.")

        if st.button("📤 Enviar Suporte WhatsApp agora", use_container_width=True):
            with st.spinner("Gerando prints e disparando no WhatsApp..."):
                from rotina_horaria_suporte import executar_envio_horario_suporte
                ok, resumo = executar_envio_horario_suporte(usar_shopee_local=True)
                if ok:
                    st.success(resumo)
                else:
                    st.error(resumo)

        st.markdown("---")
        dias_log = st.selectbox("Período Logs Robô AT:", [1, 7, 14, 30], index=1, format_func=lambda d: "Hoje" if d == 1 else f"Últimos {d} dias")

    df_imile = carregar_imile()
    df_shopee = carregar_shopee()
    logs_at = carregar_logs_at_bot(dias=dias_log)
    df_logs = pd.DataFrame(logs_at) if logs_at else pd.DataFrame()

    analise_imile = analisar_termometro("imile")
    analise_shopee = analisar_termometro("shopee")

    tab_geral, tab_imile, tab_shopee, tab_at, tab_termo = st.tabs([
        "🌐 Visão Geral",
        "🟩 iMile (Latência & Aging)",
        "🟧 Shopee SPX (Em Rota & Aging)",
        "🤖 Inteligência Robô de AT",
        "🌡️ Termômetro & Travados",
    ])

    # ==========================================================
    # ABA 1: VISÃO GERAL UNIFICADA
    # ==========================================================
    with tab_geral:
        im_tot = len(df_imile)
        im_rota = int(df_imile["Em_Rota"].sum()) if not df_imile.empty else 0
        im_crit = int((df_imile["aging"] >= 3).sum()) if not df_imile.empty else 0

        sp_tot = len(df_shopee)
        sp_rota = int(df_shopee["Em_Rota"].sum()) if not df_shopee.empty else 0
        sp_crit = int((df_shopee["aging"] >= 2).sum()) if not df_shopee.empty else 0

        tot_travados = len(analise_imile.get("travados", [])) + len(analise_shopee.get("travados", []))
        entregas_hoje = int(analise_imile.get("entregas_dia", 0)) + int(analise_shopee.get("entregas_dia", 0))

        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("📦 Ativos Totais (Rede)", f"{im_tot + sp_tot:,}".replace(",", "."))
        c2.metric("🚚 Em Rota (iMile + Shopee)", f"{im_rota + sp_rota:,}".replace(",", "."))
        c3.metric("🔥 Críticos (iMile ≥3d / Shopee ≥2d)", f"{im_crit + sp_crit:,}".replace(",", "."))
        c4.metric("✅ Baixas Estimadas Hoje", f"{entregas_hoje:,}".replace(",", "."))
        c5.metric("🚨 Motoristas Travados", tot_travados)

        st.markdown("---")
        g1, g2 = st.columns(2)
        with g1:
            st.subheader("🟩 Distribuição de Aging — iMile")
            if not df_imile.empty:
                ag_im = df_imile.groupby(["Faixa", "Base"]).size().reset_index(name="Pacotes")
                fig_im = px.bar(
                    ag_im, x="Faixa", y="Pacotes", color="Base", barmode="group",
                    text_auto=True, category_orders={"Faixa": ["D0", "D1", "D2", "D3+"]},
                )
                fig_im.update_traces(textfont_size=14)
                fig_im.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
                st.plotly_chart(fig_im, use_container_width=True)
            else:
                st.info("Sem dados da iMile em `latencia_consolidada.xlsx`.")

        with g2:
            st.subheader("🟧 Distribuição de Aging — Shopee SPX")
            if not df_shopee.empty:
                ag_sp = df_shopee.groupby(["Faixa", "Status"]).size().reset_index(name="Pacotes")
                fig_sp = px.bar(
                    ag_sp, x="Faixa", y="Pacotes", color="Status", barmode="stack",
                    text_auto=True, category_orders={"Faixa": ["D0", "D1", "D2", "D3+"]},
                )
                fig_sp.update_traces(textfont_size=14)
                fig_sp.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
                st.plotly_chart(fig_sp, use_container_width=True)
            else:
                st.info("Sem dados da Shopee. Clique em 'Atualizar Shopee agora' na barra lateral.")

        st.markdown("---")
        st.subheader("🚨 Alertas de Motoristas Travados (0 baixas há ≥2h)")
        trav_rows = []
        for t in analise_imile.get("travados", []):
            trav_rows.append({"Operação": "🟩 iMile", "Motorista": t["motorista"], "Pacotes Em Rota": t["restantes"], "Horas sem Baixa": t["horas_sem_baixa"]})
        for t in analise_shopee.get("travados", []):
            trav_rows.append({"Operação": "🟧 Shopee", "Motorista": t["motorista"], "Pacotes Em Rota": t["restantes"], "Horas sem Baixa": t["horas_sem_baixa"]})
        if trav_rows:
            st.dataframe(pd.DataFrame(trav_rows), use_container_width=True, hide_index=True)
        else:
            st.success("🟢 Nenhum motorista travado detectado no momento!")

    # ==========================================================
    # ABA 2: IMILE
    # ==========================================================
    with tab_imile:
        if df_imile.empty:
            st.warning("Arquivo `latencia_consolidada.xlsx` não encontrado ou vazio.")
        else:
            f1, f2, f3, f4 = st.columns(4)
            bases_disp = sorted(df_imile["Base"].dropna().unique().tolist())
            sel_bases = f1.multiselect("Base", bases_disp, default=bases_disp, key="im_b")
            cidades_disp = sorted(df_imile["Cidade"].dropna().unique().tolist())
            sel_cids = f2.multiselect("Cidade", cidades_disp, key="im_c")
            mots_disp = sorted(df_imile["Motorista"].dropna().unique().tolist())
            sel_mots = f3.multiselect("Motorista", mots_disp, key="im_m")
            aging_min = f4.slider("Aging mínimo (dias)", 0, max(5, int(df_imile["aging"].max())), 0, key="im_ag")

            df_im_f = df_imile.copy()
            if sel_bases:
                df_im_f = df_im_f[df_im_f["Base"].isin(sel_bases)]
            if sel_cids:
                df_im_f = df_im_f[df_im_f["Cidade"].isin(sel_cids)]
            if sel_mots:
                df_im_f = df_im_f[df_im_f["Motorista"].isin(sel_mots)]
            df_im_f = df_im_f[df_im_f["aging"] >= aging_min]

            k1, k2, k3, k4 = st.columns(4)
            k1.metric("Total Filtrado", len(df_im_f))
            k2.metric("Em Rota", int(df_im_f["Em_Rota"].sum()))
            k3.metric("Em Base / Piso", int((~df_im_f["Em_Rota"]).sum()))
            k4.metric("Aging ≥ 3 dias", int((df_im_f["aging"] >= 3).sum()))

            st.subheader("📋 Motoristas Em Rota × Aging (iMile)")
            df_im_rota = df_im_f[df_im_f["Em_Rota"]]
            if not df_im_rota.empty:
                pt_im = pd.pivot_table(
                    df_im_rota, values="AWB", index=["Base", "Motorista"],
                    columns="Faixa", aggfunc="count", fill_value=0,
                )
                for fx in ["D0", "D1", "D2", "D3+"]:
                    if fx not in pt_im.columns:
                        pt_im[fx] = 0
                pt_im = pt_im[["D0", "D1", "D2", "D3+"]]
                pt_im["Total"] = pt_im.sum(axis=1)
                st.dataframe(pt_im.sort_values(by=["D3+", "D2", "Total"], ascending=False).reset_index(), use_container_width=True, hide_index=True)

            busca_im = st.text_input("🔎 Buscar Waybill / Motorista / Cidade (iMile):", key="busca_im")
            df_im_show = df_im_f
            if busca_im.strip():
                q = busca_im.strip().lower()
                df_im_show = df_im_f[
                    df_im_f["AWB"].str.lower().str.contains(q, na=False)
                    | df_im_f["Motorista"].str.lower().str.contains(q, na=False)
                    | df_im_f["Cidade"].str.lower().str.contains(q, na=False)
                ]
            cols_im = [c for c in ["AWB", "Base", "Cidade", "Status", "Motorista", "aging", "Faixa"] if c in df_im_show.columns]
            st.dataframe(df_im_show[cols_im].head(300), use_container_width=True, hide_index=True)

    # ==========================================================
    # ABA 3: SHOPEE SPX (EM ROTA, PISO & AGING)
    # ==========================================================
    with tab_shopee:
        if df_shopee.empty:
            st.warning("Nenhum dado consolidado da Shopee ainda. Clique em **📥 Atualizar Shopee agora** na barra lateral.")
        else:
            s1, s2, s3, s4 = st.columns(4)
            st_disp = sorted(df_shopee["Status"].dropna().unique().tolist())
            sel_st = s1.multiselect("Status", st_disp, default=st_disp, key="sp_s")
            cid_sp = sorted(df_shopee["Cidade"].dropna().unique().tolist())
            sel_cid_sp = s2.multiselect("Cidade", cid_sp, key="sp_c")
            mot_sp = sorted(df_shopee["Motorista"].dropna().unique().tolist())
            sel_mot_sp = s3.multiselect("Motorista", mot_sp, key="sp_m")
            ag_sp_min = s4.slider("Aging mínimo (dias)", 0, max(5, int(df_shopee["aging"].max())), 0, key="sp_ag")

            df_sp_f = df_shopee.copy()
            if sel_st:
                df_sp_f = df_sp_f[df_sp_f["Status"].isin(sel_st)]
            if sel_cid_sp:
                df_sp_f = df_sp_f[df_sp_f["Cidade"].isin(sel_cid_sp)]
            if sel_mot_sp:
                df_sp_f = df_sp_f[df_sp_f["Motorista"].isin(sel_mot_sp)]
            df_sp_f = df_sp_f[df_sp_f["aging"] >= ag_sp_min]

            sk1, sk2, sk3, sk4 = st.columns(4)
            sk1.metric("Total Filtrado", len(df_sp_f))
            sk2.metric("🚚 Em Rota", int((df_sp_f["Status"] == "Em Rota").sum()))
            sk3.metric("📦 Em Base / Expedir", int(df_sp_f["Status"].isin(["Em Base", "Expedir"]).sum()))
            sk4.metric("🔥 Críticos (Aging ≥ 2d)", int((df_sp_f["aging"] >= 2).sum()))

            st.subheader("🚚 Em Rota Shopee — Motorista × Aging (D0 / D1 / D2 / D3+)")
            df_sp_rota = df_sp_f[df_sp_f["Status"] == "Em Rota"]
            if not df_sp_rota.empty:
                pt_sp = pd.pivot_table(
                    df_sp_rota, values="Tracking Number", index=["Cidade", "Motorista"],
                    columns="Faixa", aggfunc="count", fill_value=0,
                )
                for fx in ["D0", "D1", "D2", "D3+"]:
                    if fx not in pt_sp.columns:
                        pt_sp[fx] = 0
                pt_sp = pt_sp[["D0", "D1", "D2", "D3+"]]
                pt_sp["Total"] = pt_sp.sum(axis=1)
                st.dataframe(pt_sp.sort_values(by=["D3+", "D2", "Total"], ascending=False).reset_index(), use_container_width=True, hide_index=True)
            else:
                st.info("Nenhum pacote 'Em Rota' para o filtro selecionado.")

            busca_sp = st.text_input("🔎 Buscar BR / Motorista / Endereço (Shopee):", key="busca_sp")
            df_sp_show = df_sp_f
            if busca_sp.strip():
                q = busca_sp.strip().lower()
                df_sp_show = df_sp_f[
                    df_sp_f["Tracking Number"].str.lower().str.contains(q, na=False)
                    | df_sp_f["Motorista"].str.lower().str.contains(q, na=False)
                    | df_sp_f["Endereco"].str.lower().str.contains(q, na=False)
                ]
            cols_sp = [c for c in ["Tracking Number", "Cidade", "Status", "Motorista", "Data_Recebimento", "aging", "Faixa", "Tentativas", "Motivo Ocorrencia", "SLA Target"] if c in df_sp_show.columns]
            st.dataframe(df_sp_show[cols_sp].head(300), use_container_width=True, hide_index=True)

    # ==========================================================
    # ABA 4: INTELIGÊNCIA DO ROBÔ DE AT SHOPEE
    # ==========================================================
    with tab_at:
        if df_logs.empty:
            st.info("🤖 Ainda não há registros no histórico do Robô de AT neste período. Assim que os motoristas enviarem pedidos no WhatsApp, os dados aparecerão aqui automaticamente!")
        else:
            tot_cons = len(df_logs)
            tot_ats = int(df_logs["at_gerada"].fillna("").astype(str).str.startswith("AT").sum())
            sem_receb = int(df_logs["acao"].fillna("").astype(str).str.contains("recebido na base", case=False).sum())
            em_rota_outro = int((df_logs["categoria"] == "delivering").sum())
            ja_baixados = int((df_logs["categoria"] == "delivered").sum())

            a1, a2, a3, a4, a5 = st.columns(5)
            a1.metric("🔍 Consultas Totais", tot_cons)
            a2.metric("🎫 ATs Geradas", tot_ats)
            a3.metric("📥 Sem Recebimento Prévio", sem_receb)
            a4.metric("🚚 Em Rota de Outro Mot.", em_rota_outro)
            a5.metric("✅ Já Baixados", ja_baixados)

            st.markdown("---")
            ga1, ga2 = st.columns(2)
            with ga1:
                st.subheader("📊 Ações executadas pelo Robô de AT")
                df_acoes = df_logs["acao"].value_counts().reset_index()
                df_acoes.columns = ["Ação", "Qtd"]
                fig_ac = px.bar(df_acoes, x="Qtd", y="Ação", orientation="h", text_auto=True)
                fig_ac.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
                st.plotly_chart(fig_ac, use_container_width=True)

            with ga2:
                st.subheader("👤 Motoristas mais citados (Em Rota / Baixado)")
                df_resp = df_logs[df_logs["responsavel"].fillna("").str.strip() != ""]
                if not df_resp.empty:
                    top_r = df_resp.groupby(["responsavel", "categoria"]).size().reset_index(name="Qtd").sort_values("Qtd", ascending=False).head(12)
                    st.dataframe(top_r, use_container_width=True, hide_index=True)
                else:
                    st.info("Nenhum pacote em rota/baixado consultado neste período.")

            st.subheader("🧾 Histórico Completo de Consultas / ATs")
            busca_at = st.text_input("🔎 Filtrar por BR, AT ou Motorista:", key="busca_at")
            df_logs_show = df_logs
            if busca_at.strip():
                q = busca_at.strip().lower()
                df_logs_show = df_logs[
                    df_logs["codigo_br"].astype(str).str.lower().str.contains(q, na=False)
                    | df_logs["at_gerada"].astype(str).str.lower().str.contains(q, na=False)
                    | df_logs["responsavel"].astype(str).str.lower().str.contains(q, na=False)
                ]
            st.dataframe(
                df_logs_show[["data_hora", "codigo_br", "status_spx", "acao", "at_gerada", "responsavel", "erro", "tempo_s"]],
                use_container_width=True,
                hide_index=True,
            )

    # ==========================================================
    # ABA 5: TERMÔMETRO & RITMO DE ENTREGAS
    # ==========================================================
    with tab_termo:
        col_op, col_base = st.columns(2)
        op_sel = col_op.radio("Operação:", ["iMile", "Shopee"], horizontal=True)
        base_sel = None
        if op_sel == "iMile":
            base_opt = col_base.selectbox("Base iMile:", ["GERAL", "JML", "ITR", "SNB"])
            base_sel = None if base_opt == "GERAL" else base_opt

        an = analisar_termometro(op_sel.lower(), base=base_sel)
        if not an.get("tem_dados"):
            st.info(f"Ainda não há snapshots de hoje para {op_sel}. Clique no botão abaixo para gravar o 1º snapshot agora:")
            if st.button("📸 Gravar Snapshot Agora"):
                if op_sel == "iMile":
                    registrar_snapshot_imile()
                else:
                    registrar_snapshot_shopee(df_shopee)
                st.rerun()
        else:
            t1, t2, t3, t4 = st.columns(4)
            t1.metric("🚚 Em Rota Atual", an["em_rota_atual"])
            t2.metric("✅ Baixas Estimadas Hoje", f"{an['entregas_dia']} ({an['pct_entregue']}%)")
            t3.metric("⚡ Ritmo (última hora)", f"{an['ritmo_hora']} pct/h")
            t4.metric("🚨 Travados (≥2h sem baixa)", len(an["travados"]))

            if an.get("serie_horaria"):
                st.subheader("📉 Evolução do Backlog / Em Rota ao Longo do Dia")
                df_ser = pd.DataFrame(an["serie_horaria"])
                fig_ser = px.line(df_ser, x="hora", y=["em_rota", "piso"], markers=True)
                fig_ser.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", xaxis_title="Hora", yaxis_title="Pacotes")
                st.plotly_chart(fig_ser, use_container_width=True)

            tc1, tc2 = st.columns(2)
            with tc1:
                st.subheader("🚀 Acelerando na Última Hora")
                if an.get("top_1h"):
                    st.dataframe(pd.DataFrame(an["top_1h"]), use_container_width=True, hide_index=True)
                else:
                    st.info("Aguardando próximo snapshot para calcular ritmo da última hora.")
            with tc2:
                st.subheader("🚨 Motoristas Travados (0 baixas há ≥2h)")
                if an.get("travados"):
                    st.dataframe(pd.DataFrame(an["travados"]), use_container_width=True, hide_index=True)
                else:
                    st.success("🟢 Nenhum motorista travado!")


if __name__ == "__main__":
    main()
