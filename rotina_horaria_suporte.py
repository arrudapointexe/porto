import importlib
import os
import sys
import time
from datetime import datetime

import requests

if sys.stdout and getattr(sys.stdout, "encoding", "").lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from config import (
    CHAT_ID_GP_ITR,
    CHAT_ID_GP_JML,
    CHAT_ID_GP_SHOPEE,
    CHAT_ID_GP_SNB,
)
import gerar_vencimentos
importlib.reload(gerar_vencimentos)
from gerar_vencimentos import gerar_imagens_vencimentos
from shopee_expedicao import (
    BASE_POR_ROTA_SHOPEE,
    atualizar_expedicao_shopee,
    gerar_prints_em_rota_shopee,
)
from termometro_operacao import (
    analisar_termometro,
    formatar_termometro_whatsapp,
    registrar_snapshot_imile,
    registrar_snapshot_shopee,
    resumir_aging_imile,
    resumir_aging_shopee,
)

WHATSAPP_API_URL = os.getenv("WHATSAPP_API_URL", "http://127.0.0.1:3001").rstrip("/")


def _wpp_online():
    try:
        r = requests.get(f"{WHATSAPP_API_URL}/health", timeout=5)
        return r.status_code == 200
    except Exception:
        return False


def _enviar_imagem_wpp(chat_id, caminho_img, caption=""):
    if not caminho_img or not os.path.exists(caminho_img):
        return False, "Imagem não encontrada"
    try:
        r = requests.post(
            f"{WHATSAPP_API_URL}/send_image",
            json={
                "chatId": chat_id,
                "imagePath": os.path.abspath(caminho_img),
                "caption": caption or "",
            },
            timeout=45,
        )
        if r.status_code == 200 and r.json().get("success"):
            return True, "OK"
        return False, f"HTTP {r.status_code}: {r.text[:160]}"
    except Exception as e:
        return False, str(e)


def _enviar_texto_wpp(chat_id, texto):
    if not texto:
        return False, "Texto vazio"
    try:
        r = requests.post(
            f"{WHATSAPP_API_URL}/send_message",
            json={"chatId": chat_id, "message": texto},
            timeout=30,
        )
        if r.status_code == 200 and r.json().get("success"):
            return True, "OK"
        return False, f"HTTP {r.status_code}: {r.text[:160]}"
    except Exception as e:
        return False, str(e)


def _detectar_base_e_destino_imile(nome_arquivo):
    nome = os.path.basename(nome_arquivo).upper()
    if "ITR" in nome:
        return "ITR", CHAT_ID_GP_ITR
    if "SANTA_BARBARA" in nome or "SNB" in nome:
        return "SNB", CHAT_ID_GP_SNB
    return "JML", CHAT_ID_GP_JML


def executar_envio_horario_suporte(usar_shopee_local=False, baixar_shopee=True):
    """
    Executa a rodada horária (11h-22h) de acompanhamento operacional via WhatsApp Bot:
      1) iMile: Aging por região + Termômetro (ritmo/hora + motoristas travados) por base
      2) Shopee: Em Rota + Aging por região + Termômetro Shopee
    Retorna: (ok: bool, resumo: str)
    """
    hora_ini = datetime.now().strftime("%H:%M")
    print(f"\n[{hora_ini}] 🚀 Iniciando rodada horária de suporte (iMile + Shopee)...")

    if not _wpp_online():
        msg = "⚠️ WhatsApp Bot offline na porta 3001 — envio horário cancelado."
        print(msg)
        return False, msg

    erros = []
    envios_imile = 0
    envios_shopee = 0

    # ==========================================================
    # 1. IMILE — AGING + TERMÔMETRO POR BASE
    # ==========================================================
    try:
        importlib.reload(gerar_vencimentos)
        registrar_snapshot_imile()
        imagens_imile, msg_imile = gerar_vencimentos.gerar_imagens_vencimentos()
        if imagens_imile:
            por_base = {}
            for img in imagens_imile:
                if not os.path.exists(img):
                    continue
                base, destino = _detectar_base_e_destino_imile(img)
                por_base.setdefault((base, destino), []).append(img)

            for (base, destino), lista_imgs in por_base.items():
                analise_b = analisar_termometro("imile", base=base)
                resumo_ag_b = resumir_aging_imile(base=base)
                titulo_base = "iMile JML (+ São Gonçalo)" if base == "JML" else f"iMile {base}"
                txt_termometro = formatar_termometro_whatsapp(analise_b, titulo_base, resumo_aging=resumo_ag_b)
                for idx_img, img_path in enumerate(lista_imgs):
                    legenda = txt_termometro if idx_img == len(lista_imgs) - 1 else ""
                    ok, info = _enviar_imagem_wpp(destino, img_path, caption=legenda)
                    if ok:
                        envios_imile += 1
                    else:
                        erros.append(f"iMile {base} ({os.path.basename(img_path)}): {info}")
                    time.sleep(0.8)
        else:
            erros.append(f"iMile Aging: {msg_imile}")
    except Exception as e:
        erros.append(f"iMile: {e}")

    # ==========================================================
    # 2. SHOPEE — EM ROTA + AGING + TERMÔMETRO
    # ==========================================================
    try:
        df_shopee = atualizar_expedicao_shopee(
            usar_ultimo_download=usar_shopee_local or (not baixar_shopee),
            sincronizar_sheets=not usar_shopee_local,
        )
        if df_shopee is not None and not df_shopee.empty:
            registrar_snapshot_shopee(df_shopee)
            imagens_shopee, msg_sp = gerar_prints_em_rota_shopee(df_shopee)
            analise_sp = analisar_termometro("shopee")
            txt_termometro_sp = formatar_termometro_whatsapp(analise_sp, "Shopee SPX")

            if imagens_shopee:
                por_base_sp = {}
                for nome_rota, img_path in imagens_shopee:
                    base_sp = BASE_POR_ROTA_SHOPEE.get(nome_rota, "JML")
                    por_base_sp.setdefault(base_sp, []).append((nome_rota, img_path))

                for base_sp, lista_sp in por_base_sp.items():
                    analise_sp_b = analisar_termometro("shopee", base=base_sp)
                    resumo_ag_sp = resumir_aging_shopee(df_shopee, base=base_sp)
                    titulo_sp = f"Shopee SPX — Base {base_sp}"
                    txt_base_sp = formatar_termometro_whatsapp(analise_sp_b, titulo_sp, resumo_aging=resumo_ag_sp)
                    for idx_sp, (nome_rota, img_path) in enumerate(lista_sp):
                        legenda = (
                            txt_base_sp
                            if idx_sp == len(lista_sp) - 1
                            else f"🟧 *Shopee Aging Latência ({base_sp}) — {nome_rota.replace('_', ' ')}*"
                        )
                        ok, info = _enviar_imagem_wpp(CHAT_ID_GP_SHOPEE, img_path, caption=legenda)
                        if ok:
                            envios_shopee += 1
                        else:
                            erros.append(f"Shopee {base_sp}/{nome_rota}: {info}")
                        time.sleep(0.8)
            else:
                resumo_ag_sp = resumir_aging_shopee(df_shopee)
                txt_termometro_sp = formatar_termometro_whatsapp(analise_sp, "Shopee SPX", resumo_aging=resumo_ag_sp)
                ok, info = _enviar_texto_wpp(CHAT_ID_GP_SHOPEE, txt_termometro_sp)
                if ok:
                    envios_shopee += 1
                else:
                    erros.append(f"Shopee texto: {info}")
        else:
            erros.append("Shopee: nenhum dado consolidado encontrado.")
    except Exception as e:
        erros.append(f"Shopee: {e}")

    resumo = (
        f"✅ Rodada horária ({hora_ini}) concluída!\n"
        f"• 🟩 iMile (Aging + Termômetro): {envios_imile} envio(s)\n"
        f"• 🟧 Shopee (Em Rota/Aging + Termômetro): {envios_shopee} envio(s)"
    )
    if erros:
        resumo += "\n\n⚠️ Avisos:\n" + "\n".join(f"- {e}" for e in erros[:6])
    print(resumo)
    return (envios_imile + envios_shopee) > 0, resumo


if __name__ == "__main__":
    local = "--local" in sys.argv
    executar_envio_horario_suporte(usar_shopee_local=local)
