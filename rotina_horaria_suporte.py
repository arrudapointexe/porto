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

import config as cfg
import gerar_vencimentos
import shopee_expedicao
import termometro_operacao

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


def _destino_grupo_imile(base):
    b = str(base or "").strip().upper()
    if b == "ITR":
        return cfg.CHAT_ID_GP_ITR
    if b == "SNB":
        return cfg.CHAT_ID_GP_SNB
    return cfg.CHAT_ID_GP_JML


def _destino_lideranca():
    return getattr(cfg, "CHAT_ID_LIDERANCA_PVD", "553171463005@c.us")


def executar_envio_horario_suporte(usar_shopee_local=False, baixar_shopee=True):
    """
    Executa a rodada horária (11h-22h) de acompanhamento operacional via WhatsApp Bot:
      1) EM ROTA (iMile e Shopee) -> enviado DIRETO aos grupos de suporte por base + Termômetro
         (São Gonçalo do Rio Abaixo da base ITR vai sempre no grupo de JML)
      2) RESTANTE / NA BASE (iMile e Shopee) -> enviado ao PVD da Liderança (CHAT_ID_LIDERANCA_PVD)
         separado por base, pronto para encaminhar ao grupo da liderança.
    Retorna: (ok: bool, resumo: str)
    """
    importlib.reload(cfg)
    importlib.reload(gerar_vencimentos)
    importlib.reload(termometro_operacao)
    importlib.reload(shopee_expedicao)

    hora_ini = datetime.now().strftime("%H:%M")
    print(f"\n[{hora_ini}] 🚀 Iniciando rodada horária (EM ROTA -> Grupos | NA BASE -> Liderança)...")

    if not _wpp_online():
        msg = "⚠️ WhatsApp Bot offline na porta 3001 — envio horário cancelado."
        print(msg)
        return False, msg

    erros = []
    envios_imile_rota = 0
    envios_imile_base = 0
    envios_shopee_rota = 0
    envios_shopee_base = 0
    destino_lider = _destino_lideranca()

    # ==========================================================
    # 1. IMILE — SEPARADO EM: (A) EM ROTA -> GP  |  (B) RESTANTE -> LIDERANÇA
    # ==========================================================
    try:
        termometro_operacao.registrar_snapshot_imile()
        separadas, msg_imile = gerar_vencimentos.gerar_imagens_vencimentos_separadas()
        if separadas is not None:
            # 1A. EM ROTA -> Grupos de suporte (por base)
            por_base_rota = {}
            for item in separadas.get("em_rota", []):
                if os.path.exists(item["path"]):
                    por_base_rota.setdefault(item["base"], []).append(item)

            for base, itens in por_base_rota.items():
                destino_gp = _destino_grupo_imile(base)
                analise_b = termometro_operacao.analisar_termometro("imile", base=base)
                resumo_ag_rota = termometro_operacao.resumir_aging_imile(base=base, escopo="em_rota")
                titulo_base = "iMile JML (+ São Gonçalo)" if base == "JML" else f"iMile {base}"
                txt_termometro = termometro_operacao.formatar_termometro_whatsapp(
                    analise_b, titulo_base, resumo_aging=resumo_ag_rota
                )
                for idx_img, item in enumerate(itens):
                    legenda = txt_termometro if idx_img == len(itens) - 1 else ""
                    ok, info = _enviar_imagem_wpp(destino_gp, item["path"], caption=legenda)
                    if ok:
                        envios_imile_rota += 1
                    else:
                        erros.append(f"iMile Em Rota {base}: {info}")
                    time.sleep(0.8)

            # 1B. RESTANTE (Na Base / Pendências) -> PVD da Liderança (separado por base)
            for item in separadas.get("restante", []):
                if not os.path.exists(item["path"]):
                    continue
                base = item["base"]
                titulo_base = "iMile JML (+ São Gonçalo)" if base == "JML" else f"iMile {base}"
                resumo_ag_rest = termometro_operacao.resumir_aging_imile(base=base, escopo="restante")
                legenda_lider = termometro_operacao.formatar_resumo_lideranca_whatsapp(titulo_base, resumo_ag_rest)
                ok, info = _enviar_imagem_wpp(destino_lider, item["path"], caption=legenda_lider)
                if ok:
                    envios_imile_base += 1
                else:
                    erros.append(f"iMile Liderança {base}: {info}")
                time.sleep(0.8)
        else:
            erros.append(f"iMile Aging: {msg_imile}")
    except Exception as e:
        erros.append(f"iMile: {e}")

    # ==========================================================
    # 2. SHOPEE — SEPARADO EM: (A) EM ROTA -> GP  |  (B) RESTANTE -> LIDERANÇA
    # ==========================================================
    try:
        df_shopee = shopee_expedicao.atualizar_expedicao_shopee(
            usar_ultimo_download=usar_shopee_local or (not baixar_shopee),
            sincronizar_sheets=not usar_shopee_local,
        )
        if df_shopee is not None and not df_shopee.empty:
            termometro_operacao.registrar_snapshot_shopee(df_shopee)
            sep_sp, _ = shopee_expedicao.gerar_prints_shopee_separados(df_shopee)

            # 2A. EM ROTA Shopee -> Grupo Shopee (separado por base JML / SNB)
            por_base_sp = {}
            for item in sep_sp.get("em_rota", []):
                if os.path.exists(item["path"]):
                    por_base_sp.setdefault(item["base"], []).append(item)

            for base_sp, itens in por_base_sp.items():
                analise_sp_b = termometro_operacao.analisar_termometro("shopee", base=base_sp)
                resumo_ag_sp = termometro_operacao.resumir_aging_shopee(df_shopee, base=base_sp, escopo="em_rota")
                titulo_sp = f"Shopee SPX — Base {base_sp}"
                txt_base_sp = termometro_operacao.formatar_termometro_whatsapp(
                    analise_sp_b, titulo_sp, resumo_aging=resumo_ag_sp
                )
                for idx_sp, item in enumerate(itens):
                    legenda = (
                        txt_base_sp
                        if idx_sp == len(itens) - 1
                        else f"🟧 *Shopee Em Rota ({base_sp}) — {item['titulo']}*"
                    )
                    ok, info = _enviar_imagem_wpp(cfg.CHAT_ID_GP_SHOPEE, item["path"], caption=legenda)
                    if ok:
                        envios_shopee_rota += 1
                    else:
                        erros.append(f"Shopee Em Rota {base_sp}: {info}")
                    time.sleep(0.8)

            # 2B. RESTANTE Shopee (Base / Expedir / Ocorrência) -> PVD da Liderança (por base JML / SNB)
            for item in sep_sp.get("restante", []):
                if not os.path.exists(item["path"]):
                    continue
                base_sp = item["base"]
                resumo_ag_rest = termometro_operacao.resumir_aging_shopee(df_shopee, base=base_sp, escopo="restante")
                legenda_lider = termometro_operacao.formatar_resumo_lideranca_whatsapp(
                    f"Shopee {base_sp}", resumo_ag_rest
                )
                ok, info = _enviar_imagem_wpp(destino_lider, item["path"], caption=legenda_lider)
                if ok:
                    envios_shopee_base += 1
                else:
                    erros.append(f"Shopee Liderança {base_sp}: {info}")
                time.sleep(0.8)
        else:
            erros.append("Shopee: nenhum arquivo Forward Order encontrado.")
    except Exception as e:
        erros.append(f"Shopee: {e}")

    resumo = (
        f"✅ Rodada horária ({hora_ini}) concluída!\n"
        f"• 🚚 iMile Em Rota (Grupos): {envios_imile_rota} envio(s)\n"
        f"• 🏢 iMile Na Base (PVD Liderança): {envios_imile_base} envio(s)\n"
        f"• 🟧 Shopee Em Rota (Grupo): {envios_shopee_rota} envio(s)\n"
        f"• 🏢 Shopee Na Base (PVD Liderança): {envios_shopee_base} envio(s)"
    )
    if erros:
        resumo += "\n\n⚠️ Avisos:\n" + "\n".join(f"- {e}" for e in erros[:6])
    print(resumo)
    total_ok = envios_imile_rota + envios_imile_base + envios_shopee_rota + envios_shopee_base
    return total_ok > 0, resumo


if __name__ == "__main__":
    local = "--local" in sys.argv
    executar_envio_horario_suporte(usar_shopee_local=local)
