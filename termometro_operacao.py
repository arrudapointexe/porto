import json
import os
from datetime import datetime

import pandas as pd

from operacao_db import carregar_snapshots_dia, salvar_snapshot_motoristas

DIRETORIO_BASE = os.path.dirname(os.path.abspath(__file__))
ARQUIVO_IMILE = os.path.join(DIRETORIO_BASE, "latencia_consolidada.xlsx")

STATUS_ROTA_IMILE = {
    "out for delivery",
    "em rota de entrega",
    "delivering",
    "driver inventory",
    "assign da",
    "assigned",
    "atribuido",
    "atribuído",
}


def _normalizar_motorista(nome):
    s = str(nome or "").strip()
    if not s or s.lower() in {"nan", "none", "-", "(vazio)", "(sem motorista)"}:
        return "(Sem Motorista)"
    return s


def _normalizar_cidade_simples(texto):
    t = str(texto or "").strip().upper()
    for a, b in (
        ("Á", "A"), ("À", "A"), ("Â", "A"), ("Ã", "A"),
        ("É", "E"), ("Ê", "E"), ("Í", "I"),
        ("Ó", "O"), ("Ô", "O"), ("Õ", "O"), ("Ú", "U"), ("Ç", "C"),
    ):
        t = t.replace(a, b)
    return " ".join(t.split())


def _resolver_base_operacional_imile(base_val, cidade_val):
    """Regra operacional: São Gonçalo do Rio Abaixo é da base ITR, mas pertence ao grupo/termômetro de JML."""
    cid = _normalizar_cidade_simples(cidade_val)
    if "SAO GONCALO DO RIO ABAIXO" in cid:
        return "JML"
    b = str(base_val or "").strip().upper()
    return b or "IMILE"


def _extrair_registros_imile(df_imile):
    if df_imile is None or df_imile.empty:
        return []

    df = df_imile.copy()
    df.columns = df.columns.astype(str).str.strip()

    if "Type" in df.columns:
        df = df[df["Type"].astype(str).str.upper() != "CLOSED"]

    col_awb = next((c for c in df.columns if "waybill" in c.lower() and "status" not in c.lower()), None)
    col_mot = next((c for c in df.columns if "driver name" in c.lower() or c.lower() == "motorista"), None)
    col_status = next((c for c in df.columns if "last scan type" in c.lower()), None) or next(
        (c for c in df.columns if "waybill status" in c.lower()), None
    )
    col_base = next((c for c in df.columns if c.lower() == "base"), None)
    col_cid_c = next((c for c in df.columns if "consignee city" in c.lower()), None)
    col_cid_d = next((c for c in df.columns if "destination city" in c.lower()), None)

    if not col_awb:
        return []

    if col_cid_c and col_cid_d:
        serie_cid = df[col_cid_c].fillna(df[col_cid_d])
    elif col_cid_c:
        serie_cid = df[col_cid_c]
    elif col_cid_d:
        serie_cid = df[col_cid_d]
    else:
        serie_cid = pd.Series("", index=df.index)

    serie_base_orig = df[col_base] if col_base else pd.Series("IMILE", index=df.index)

    df["_awb"] = df[col_awb].astype(str).str.strip()
    df["_mot"] = df[col_mot].apply(_normalizar_motorista) if col_mot else "(Sem Motorista)"
    df["_base"] = [_resolver_base_operacional_imile(b, c) for b, c in zip(serie_base_orig, serie_cid)]
    df["_st"] = df[col_status].astype(str).str.strip().str.lower() if col_status else ""
    df["_em_rota"] = df["_st"].isin(STATUS_ROTA_IMILE) & (df["_mot"] != "(Sem Motorista)")

    registros = []
    for (base, mot), grp in df.groupby(["_base", "_mot"]):
        awbs_rota = grp.loc[grp["_em_rota"], "_awb"].dropna().astype(str).tolist()
        total_piso = int((~grp["_em_rota"]).sum())
        if len(awbs_rota) == 0 and total_piso == 0:
            continue
        registros.append({
            "base": base,
            "motorista": mot,
            "total_em_rota": len(awbs_rota),
            "total_piso": total_piso,
            "awbs_rota": awbs_rota,
        })
    return registros


def _extrair_registros_shopee(df_shopee):
    if df_shopee is None or df_shopee.empty:
        return []

    df = df_shopee.copy()
    if "Tracking Number" not in df.columns or "Status" not in df.columns:
        return []

    df["_awb"] = df["Tracking Number"].astype(str).str.strip()
    df["_mot"] = df["Motorista"].apply(_normalizar_motorista) if "Motorista" in df.columns else "(Sem Motorista)"
    if "Base_Envio" in df.columns:
        df["_base"] = df["Base_Envio"].astype(str).str.strip().str.upper()
    elif "Base" in df.columns:
        df["_base"] = df["Base"].astype(str).str.strip().str.upper()
    else:
        df["_base"] = "JML"
    df["_em_rota"] = (df["Status"].astype(str).str.strip() == "Em Rota") & (df["_mot"] != "(Sem Motorista)")

    registros = []
    for (base, mot), grp in df.groupby(["_base", "_mot"]):
        awbs_rota = grp.loc[grp["_em_rota"], "_awb"].dropna().astype(str).tolist()
        total_piso = int((~grp["_em_rota"]).sum())
        if len(awbs_rota) == 0 and total_piso == 0:
            continue
        registros.append({
            "base": base,
            "motorista": mot,
            "total_em_rota": len(awbs_rota),
            "total_piso": total_piso,
            "awbs_rota": awbs_rota,
        })
    return registros


def registrar_snapshot_imile(caminho_excel=ARQUIVO_IMILE):
    if not os.path.exists(caminho_excel):
        return None
    try:
        df = pd.read_excel(caminho_excel, dtype=str)
        regs = _extrair_registros_imile(df)
        return salvar_snapshot_motoristas("imile", regs)
    except Exception as e:
        print(f"[TERMOMETRO] Aviso ao gravar snapshot iMile: {e}")
        return None


def registrar_snapshot_shopee(df_shopee):
    if df_shopee is None or df_shopee.empty:
        return None
    try:
        regs = _extrair_registros_shopee(df_shopee)
        return salvar_snapshot_motoristas("shopee", regs)
    except Exception as e:
        print(f"[TERMOMETRO] Aviso ao gravar snapshot Shopee: {e}")
        return None


def _agrupar_snapshots_por_horario(linhas):
    por_ts = {}
    for row in linhas:
        ts = row["data_hora"]
        por_ts.setdefault(ts, []).append(row)
    horarios = sorted(por_ts.keys())
    return horarios, por_ts


def _mapa_awbs_por_motorista(linhas_ts):
    mapa = {}
    total_rota = 0
    total_piso = 0
    for r in linhas_ts:
        mot = r["motorista"]
        total_rota += int(r["total_em_rota"] or 0)
        total_piso += int(r["total_piso"] or 0)
        try:
            awbs = set(json.loads(r.get("awbs_rota_json") or "[]"))
        except Exception:
            awbs = set()
        if mot != "(Sem Motorista)" and awbs:
            mapa.setdefault(mot, set()).update(awbs)
    return mapa, total_rota, total_piso


def analisar_termometro(operacao, base=None, data_dia=None, min_pacotes_travado=10, minutos_travado=95):
    """
    Calcula o Termômetro de Produtividade & Alerta de Motorista Travado para a operação ('imile' ou 'shopee').
    Retorna dict estruturado com ritmo/hora, entregas estimadas no dia, top acelerando e motoristas travados.
    """
    linhas = carregar_snapshots_dia(operacao, data_dia=data_dia, base=base)
    horarios, por_ts = _agrupar_snapshots_por_horario(linhas)

    if not horarios:
        return {
            "tem_dados": False,
            "operacao": operacao,
            "base": base or "GERAL",
            "hora_atual": datetime.now().strftime("%H:%M"),
            "em_rota_atual": 0,
            "piso_atual": 0,
            "entregas_dia": 0,
            "entregas_ultima_hora": 0,
            "ritmo_hora": 0.0,
            "pct_entregue": 0.0,
            "top_motoristas": [],
            "travados": [],
            "serie_horaria": [],
        }

    ts_atual = horarios[-1]
    dt_atual = datetime.strptime(ts_atual, "%Y-%m-%d %H:%M:%S")
    mapa_atual, rota_atual, piso_atual = _mapa_awbs_por_motorista(por_ts[ts_atual])

    # Série temporal para gráfico da Torre de Controle
    serie_horaria = []
    entregas_acumuladas_por_mot = {}
    awbs_vistos_dia = set()
    prev_mapa = None
    for ts in horarios:
        m_ts, r_ts, p_ts = _mapa_awbs_por_motorista(por_ts[ts])
        for awb_set in m_ts.values():
            awbs_vistos_dia.update(awb_set)
        if prev_mapa is not None:
            todos_ativos_agora = set().union(*m_ts.values()) if m_ts else set()
            for mot, awbs_ant in prev_mapa.items():
                baixados = awbs_ant - todos_ativos_agora
                if baixados:
                    entregas_acumuladas_por_mot[mot] = entregas_acumuladas_por_mot.get(mot, 0) + len(baixados)
        prev_mapa = m_ts
        serie_horaria.append({
            "hora": ts[11:16],
            "data_hora": ts,
            "em_rota": r_ts,
            "piso": p_ts,
        })

    ativos_agora_todos = set().union(*mapa_atual.values()) if mapa_atual else set()
    entregas_dia = len(awbs_vistos_dia - ativos_agora_todos)
    total_universo = len(awbs_vistos_dia)
    pct_entregue = round((entregas_dia / total_universo) * 100, 1) if total_universo > 0 else 0.0

    # Seleciona snapshot de ~1h atrás (entre 40 e 90 min, ou o mais próximo de 60 min)
    ts_1h = None
    melhor_diff_1h = 999999
    for ts in horarios[:-1]:
        dt_c = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        mins = (dt_atual - dt_c).total_seconds() / 60.0
        if mins >= 25:
            diff = abs(mins - 60.0)
            if diff < melhor_diff_1h:
                melhor_diff_1h = diff
                ts_1h = ts

    entregas_ultima_hora = 0
    ritmo_hora = 0.0
    ganhos_1h = []
    if ts_1h:
        dt_1h = datetime.strptime(ts_1h, "%Y-%m-%d %H:%M:%S")
        horas_decorridas = max(0.25, (dt_atual - dt_1h).total_seconds() / 3600.0)
        mapa_1h, _, _ = _mapa_awbs_por_motorista(por_ts[ts_1h])
        for mot, awbs_1h in mapa_1h.items():
            baixados_1h = len(awbs_1h - ativos_agora_todos)
            if baixados_1h > 0:
                entregas_ultima_hora += baixados_1h
                restantes = len(mapa_atual.get(mot, set()))
                ganhos_1h.append({"motorista": mot, "entregas_1h": baixados_1h, "restantes": restantes})
        ritmo_hora = round(entregas_ultima_hora / horas_decorridas, 1)
        ganhos_1h.sort(key=lambda x: (-x["entregas_1h"], x["restantes"]))

    # Seleciona snapshot de ~2h atrás (>= minutos_travado) para detectar motoristas TRAVADOS
    ts_2h = None
    melhor_diff_2h = 999999
    for ts in horarios[:-1]:
        dt_c = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        mins = (dt_atual - dt_c).total_seconds() / 60.0
        if mins >= minutos_travado:
            diff = abs(mins - 120.0)
            if diff < melhor_diff_2h:
                melhor_diff_2h = diff
                ts_2h = ts

    travados = []
    if ts_2h:
        dt_2h = datetime.strptime(ts_2h, "%Y-%m-%d %H:%M:%S")
        horas_parado = round((dt_atual - dt_2h).total_seconds() / 3600.0, 1)
        mapa_2h, _, _ = _mapa_awbs_por_motorista(por_ts[ts_2h])
        for mot, awbs_now in mapa_atual.items():
            if len(awbs_now) < min_pacotes_travado:
                continue
            awbs_antes = mapa_2h.get(mot)
            if not awbs_antes or len(awbs_antes) < min_pacotes_travado:
                continue
            baixados_janela = len(awbs_antes - ativos_agora_todos)
            if baixados_janela == 0:
                travados.append({
                    "motorista": mot,
                    "restantes": len(awbs_now),
                    "horas_sem_baixa": horas_parado,
                })
        travados.sort(key=lambda x: -x["restantes"])

    top_dia = [
        {
            "motorista": mot,
            "entregas_dia": qtd,
            "restantes": len(mapa_atual.get(mot, set())),
        }
        for mot, qtd in sorted(entregas_acumuladas_por_mot.items(), key=lambda x: -x[1])[:10]
    ]

    return {
        "tem_dados": True,
        "operacao": operacao,
        "base": base or "GERAL",
        "hora_atual": dt_atual.strftime("%H:%M"),
        "qtd_snapshots": len(horarios),
        "em_rota_atual": rota_atual,
        "piso_atual": piso_atual,
        "entregas_dia": entregas_dia,
        "entregas_ultima_hora": entregas_ultima_hora,
        "ritmo_hora": ritmo_hora,
        "pct_entregue": pct_entregue,
        "top_1h": ganhos_1h[:5],
        "top_motoristas": top_dia[:5],
        "travados": travados,
        "serie_horaria": serie_horaria,
    }


def _montar_resumo_aging_df(df_sub, col_mot, col_aging="aging", cap=7):
    """Resume distribuição de dias sem movimentar (0d..7d+) e top motoristas mais atrasados."""
    if df_sub is None or df_sub.empty or col_aging not in df_sub.columns:
        return None
    d = df_sub.copy()
    d["_ag"] = pd.to_numeric(d[col_aging], errors="coerce").fillna(0).clip(lower=0).astype(int)
    d["_bucket"] = d["_ag"].clip(upper=cap)
    d["_mot"] = d[col_mot].apply(_normalizar_motorista) if col_mot and col_mot in d.columns else "(Sem Motorista)"

    contagem = d["_bucket"].value_counts().to_dict()
    por_dia = {int(k): int(v) for k, v in sorted(contagem.items())}
    if 0 not in por_dia:
        por_dia[0] = 0
        por_dia = dict(sorted(por_dia.items()))

    atrasados_2p = int((d["_ag"] >= 2).sum())
    criticos_4p = int((d["_ag"] >= 4).sum())

    # Top motoristas com pacotes >= 2 dias sem movimentar (priorizando maior atraso e maior volume)
    d_atr = d[(d["_ag"] >= 2) & (d["_mot"] != "(Sem Motorista)")]
    top_atrasados = []
    if not d_atr.empty:
        for mot, grp in d_atr.groupby("_mot"):
            top_atrasados.append({
                "motorista": mot,
                "qtd": int(len(grp)),
                "max_dias": int(grp["_ag"].max()),
                "qtd_4p": int((grp["_ag"] >= 4).sum()),
            })
        top_atrasados.sort(key=lambda x: (-x["qtd_4p"], -x["max_dias"], -x["qtd"]))

    return {
        "total": int(len(d)),
        "cap": cap,
        "por_dia": por_dia,
        "atrasados_2p": atrasados_2p,
        "criticos_4p": criticos_4p,
        "top_atrasados": top_atrasados[:5],
    }


def resumir_aging_imile(base=None, caminho_excel=ARQUIVO_IMILE, escopo="todos"):
    """escopo: 'todos' | 'em_rota' | 'restante'."""
    if not os.path.exists(caminho_excel):
        return None
    try:
        df = pd.read_excel(caminho_excel, dtype=str)
        df.columns = df.columns.astype(str).str.strip()
        if "Type" in df.columns:
            df = df[df["Type"].astype(str).str.upper() != "CLOSED"]
        if df.empty or "aging" not in df.columns:
            return None
        col_base = next((c for c in df.columns if c.lower() == "base"), None)
        col_cid_c = next((c for c in df.columns if "consignee city" in c.lower()), None)
        col_cid_d = next((c for c in df.columns if "destination city" in c.lower()), None)
        col_mot = next((c for c in df.columns if "driver name" in c.lower() or c.lower() == "motorista"), None)
        col_status = next((c for c in df.columns if "last scan type" in c.lower()), None) or next(
            (c for c in df.columns if "waybill status" in c.lower()), None
        )

        if col_cid_c and col_cid_d:
            serie_cid = df[col_cid_c].fillna(df[col_cid_d])
        elif col_cid_c:
            serie_cid = df[col_cid_c]
        elif col_cid_d:
            serie_cid = df[col_cid_d]
        else:
            serie_cid = pd.Series("", index=df.index)

        serie_base = df[col_base] if col_base else pd.Series("IMILE", index=df.index)
        df["_base_op"] = [_resolver_base_operacional_imile(b, c) for b, c in zip(serie_base, serie_cid)]
        if base:
            df = df[df["_base_op"] == str(base).strip().upper()]

        if col_status and escopo in ("em_rota", "restante"):
            st_lower = df[col_status].astype(str).str.strip().str.lower()
            mask_rota = st_lower.isin({
                "out for delivery", "em rota de entrega", "delivering", "driver inventory",
                "problem", "abnormal", "problem parcel", "delivery failed", "failed delivery",
                "ndr", "onhold", "on hold", "ocorrencia", "ocorrência",
            })
            df = df[mask_rota] if escopo == "em_rota" else df[~mask_rota]

        return _montar_resumo_aging_df(df, col_mot=col_mot, col_aging="aging")
    except Exception as e:
        print(f"[TERMOMETRO] Aviso ao resumir aging iMile: {e}")
        return None


def resumir_aging_shopee(df_shopee, base=None, escopo="todos"):
    """escopo: 'todos' | 'em_rota' | 'restante'."""
    if df_shopee is None or df_shopee.empty:
        return None
    try:
        df = df_shopee.copy()
        if base and "Base_Envio" in df.columns:
            df = df[df["Base_Envio"].astype(str).str.upper() == str(base).strip().upper()]
        elif base and "Base" in df.columns:
            df = df[df["Base"].astype(str).str.upper() == str(base).strip().upper()]

        if "Status" in df.columns:
            if escopo == "em_rota":
                df = df[df["Status"].astype(str).str.strip().isin(["Em Rota", "Ocorrência"])]
            elif escopo == "restante":
                df = df[df["Status"].astype(str).str.strip().isin(["Expedir", "Em Base"])]
        return _montar_resumo_aging_df(df, col_mot="Motorista", col_aging="aging")
    except Exception as e:
        print(f"[TERMOMETRO] Aviso ao resumir aging Shopee: {e}")
        return None


def formatar_resumo_lideranca_whatsapp(titulo, resumo_aging=None):
    """Formata legenda enxuta para os prints de Na Base / Pendências enviados ao privado da liderança."""
    hora = datetime.now().strftime("%H:%M")
    linhas = [f"🏢 *LIDERANÇA — NA BASE / PENDÊNCIAS ({titulo})* ({hora})"]
    if not resumo_aging or not resumo_aging.get("por_dia"):
        linhas.append("🟢 Sem pendências na base no momento.")
        return "\n".join(linhas)

    cap = int(resumo_aging.get("cap", 7))
    partes = []
    for d, q in resumo_aging["por_dia"].items():
        if d == 0 or q > 0:
            rot = f"{cap}d+" if d >= cap else f"{d}d"
            partes.append(f"*{rot}:* {q}")
    linhas.append(
        f"📦 Total parado: *{resumo_aging['total']}* | 🔥 Críticos (4d+): *{resumo_aging['criticos_4p']}*"
    )
    linhas.append("⏱️ " + " | ".join(partes))
    return "\n".join(linhas)


def formatar_termometro_whatsapp(analise, titulo, resumo_aging=None):
    """Formata mensagem concisa do Termômetro + resumo de Aging (dias sem movimentar) para o WhatsApp."""
    if not analise or not analise.get("tem_dados"):
        linhas = [f"🌡️ *TERMÔMETRO {titulo}*", "Coletando 1º snapshot do dia para calcular ritmo..."]
    else:
        linhas = [
            f"🌡️ *TERMÔMETRO {titulo}* ({analise['hora_atual']})",
            f"🚚 Em Rota: *{analise['em_rota_atual']}* | 📦 Piso: *{analise['piso_atual']}*",
        ]

        if analise.get("qtd_snapshots", 0) >= 2:
            linhas.append(
                f"✅ Baixas hoje: *{analise['entregas_dia']}* ({analise['pct_entregue']}%) | ⚡ Ritmo: *{analise['ritmo_hora']} pct/h*"
            )
            if analise.get("top_1h"):
                top_txt = ", ".join(
                    f"{m['motorista'].split(' ')[0].title()} (+{m['entregas_1h']})"
                    for m in analise["top_1h"][:3]
                )
                linhas.append(f"🚀 Acelerando (últ. 1h): {top_txt}")

            if analise.get("travados"):
                linhas.append("")
                linhas.append("🚨 *MOTORISTAS TRAVADOS (0 baixas há ≥2h):*")
                for t in analise["travados"][:6]:
                    linhas.append(f"• {t['motorista']} — *{t['restantes']}* pcts ({t['horas_sem_baixa']}h sem baixa)")
            else:
                linhas.append("🟢 Nenhum motorista travado (≥10 pcts sem baixa há 2h).")
        else:
            linhas.append("⏳ _1º registro do dia salvo — ritmo e alertas de travados aparecem a partir da próxima hora._")

    if resumo_aging and resumo_aging.get("por_dia"):
        cap = int(resumo_aging.get("cap", 7))
        partes_ag = []
        for d, q in resumo_aging["por_dia"].items():
            if d == 0 or q > 0:
                rot = f"{cap}d+" if d >= cap else f"{d}d"
                partes_ag.append(f"*{rot}:* {q}")
        linhas.append("")
        linhas.append("⏱️ *Latência (dias sem movimentar):*")
        linhas.append(" | ".join(partes_ag))
        if resumo_aging.get("top_atrasados"):
            linhas.append("🔥 *Mais atrasados (≥2d sem mov.):*")
            for m in resumo_aging["top_atrasados"][:4]:
                linhas.append(f"• {m['motorista']} — *{m['qtd']}* pct(s) (até *{m['max_dias']}d*)")

    return "\n".join(linhas)
