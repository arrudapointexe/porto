import html as html_lib
import importlib
import os
import re
import sys
import time
from datetime import datetime

import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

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


def _wpp_para_tg_html(texto):
    """Converte marcação simples do WhatsApp (*negrito*) para HTML seguro do Telegram."""
    esc = html_lib.escape(str(texto or ""))
    esc = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", esc)
    return esc


def _enviar_imagem_telegram(chat_id, caminho_img, caption=""):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return False, "TELEGRAM_BOT_TOKEN não configurado"
    if not caminho_img or not os.path.exists(caminho_img):
        return False, "Imagem não encontrada"

    cap_html = _wpp_para_tg_html(caption) if caption else ""
    cap_longa = len(cap_html) > 1000
    cap_envio = "" if cap_longa else cap_html

    url_photo = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(caminho_img, "rb") as f:
            data = {"chat_id": str(chat_id)}
            if cap_envio:
                data["caption"] = cap_envio
                data["parse_mode"] = "HTML"
            r = requests.post(url_photo, data=data, files={"photo": f}, timeout=60)
        if r.status_code == 200 and r.json().get("ok"):
            if cap_longa:
                _enviar_texto_telegram(chat_id, caption)
            return True, "OK"

        # Fallback: imagens muito altas podem dar PHOTO_INVALID_DIMENSIONS -> envia como documento
        url_doc = f"https://api.telegram.org/bot{token}/sendDocument"
        with open(caminho_img, "rb") as f:
            data = {"chat_id": str(chat_id)}
            if cap_envio:
                data["caption"] = cap_envio
                data["parse_mode"] = "HTML"
            r2 = requests.post(url_doc, data=data, files={"document": f}, timeout=60)
        if r2.status_code == 200 and r2.json().get("ok"):
            if cap_longa:
                _enviar_texto_telegram(chat_id, caption)
            return True, "OK (doc)"
        return False, f"TG HTTP {r.status_code}: {r.text[:160]}"
    except Exception as e:
        return False, str(e)


def _enviar_texto_telegram(chat_id, texto):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not texto:
        return False, "Token ou texto vazio"
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": str(chat_id),
                "text": _wpp_para_tg_html(texto),
                "parse_mode": "HTML",
            },
            timeout=30,
        )
        if r.status_code == 200 and r.json().get("ok"):
            return True, "OK"
        return False, f"TG HTTP {r.status_code}: {r.text[:160]}"
    except Exception as e:
        return False, str(e)


def executar_envio_horario_suporte(usar_shopee_local=False, baixar_shopee=True, canal="whatsapp", chat_id_telegram=None):
    """
    Executa a rodada de acompanhamento operacional (iMile + Shopee):
      - canal='whatsapp': EM ROTA + OCORRÊNCIA vai direto aos grupos; RESTANTE vai ao PVD da Liderança
      - canal='telegram': envia todos os prints (Em Rota + Na Base) + Termômetro direto no Telegram
    Retorna: (ok: bool, resumo: str)
    """
    importlib.reload(cfg)
    importlib.reload(gerar_vencimentos)
    importlib.reload(termometro_operacao)
    importlib.reload(shopee_expedicao)

    usar_tg = str(canal or "whatsapp").strip().lower() == "telegram"
    tg_chat = str(chat_id_telegram or cfg.CHAT_ID_ALVO)

    hora_ini = datetime.now().strftime("%H:%M")
    destino_label = f"Telegram ({tg_chat})" if usar_tg else "WhatsApp (EM ROTA -> Grupos | NA BASE -> Liderança)"
    print(f"\n[{hora_ini}] 🚀 Iniciando rodada de suporte via {destino_label}...")

    if not usar_tg and not _wpp_online():
        msg = "⚠️ WhatsApp Bot offline na porta 3001 — envio horário cancelado."
        print(msg)
        return False, msg

    def _enviar_img(dest_wpp, path_img, caption=""):
        if usar_tg:
            return _enviar_imagem_telegram(tg_chat, path_img, caption=caption)
        return _enviar_imagem_wpp(dest_wpp, path_img, caption=caption)

    erros = []
    envios_imile_rota = 0
    envios_imile_base = 0
    envios_shopee_rota = 0
    envios_shopee_base = 0
    destino_lider = _destino_lideranca()

    # ==========================================================
    # 1. IMILE — SEPARADO EM: (A) EM ROTA + OCORRÊNCIA  |  (B) RESTANTE (LIDERANÇA)
    # ==========================================================
    try:
        termometro_operacao.registrar_snapshot_imile()
        separadas, msg_imile = gerar_vencimentos.gerar_imagens_vencimentos_separadas()
        if separadas is not None:
            # 1A. EM ROTA + OCORRÊNCIA -> Grupos de suporte (ou Telegram)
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
                    legenda = txt_termometro if idx_img == len(itens) - 1 else f"🚚 *{item['titulo']}*"
                    ok, info = _enviar_img(destino_gp, item["path"], caption=legenda)
                    if ok:
                        envios_imile_rota += 1
                    else:
                        erros.append(f"iMile Em Rota {base}: {info}")
                    time.sleep(0.5 if usar_tg else 0.8)

            # 1B. RESTANTE (Na Base / Pendências) -> PVD da Liderança (ou Telegram)
            for item in separadas.get("restante", []):
                if not os.path.exists(item["path"]):
                    continue
                base = item["base"]
                titulo_base = "iMile JML (+ São Gonçalo)" if base == "JML" else f"iMile {base}"
                resumo_ag_rest = termometro_operacao.resumir_aging_imile(base=base, escopo="restante")
                legenda_lider = termometro_operacao.formatar_resumo_lideranca_whatsapp(titulo_base, resumo_ag_rest)
                ok, info = _enviar_img(destino_lider, item["path"], caption=legenda_lider)
                if ok:
                    envios_imile_base += 1
                else:
                    erros.append(f"iMile Liderança {base}: {info}")
                time.sleep(0.5 if usar_tg else 0.8)
        else:
            erros.append(f"iMile Aging: {msg_imile}")
    except Exception as e:
        erros.append(f"iMile: {e}")

    # ==========================================================
    # 2. SHOPEE — SEPARADO EM: (A) EM ROTA + OCORRÊNCIA  |  (B) RESTANTE (LIDERANÇA)
    # ==========================================================
    try:
        df_shopee = shopee_expedicao.atualizar_expedicao_shopee(
            usar_ultimo_download=usar_shopee_local or (not baixar_shopee),
            sincronizar_sheets=not usar_shopee_local,
        )
        if df_shopee is not None and not df_shopee.empty:
            termometro_operacao.registrar_snapshot_shopee(df_shopee)
            sep_sp, _ = shopee_expedicao.gerar_prints_shopee_separados(df_shopee)

            # 2A. EM ROTA + OCORRÊNCIA Shopee -> Grupo Shopee (ou Telegram)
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
                        else f"🟧 *Shopee Em Rota + Ocorrência ({base_sp}) — {item['titulo']}*"
                    )
                    ok, info = _enviar_img(cfg.CHAT_ID_GP_SHOPEE, item["path"], caption=legenda)
                    if ok:
                        envios_shopee_rota += 1
                    else:
                        erros.append(f"Shopee Em Rota {base_sp}: {info}")
                    time.sleep(0.5 if usar_tg else 0.8)

            # 2B. RESTANTE Shopee (Base / Expedir) -> PVD da Liderança (ou Telegram)
            for item in sep_sp.get("restante", []):
                if not os.path.exists(item["path"]):
                    continue
                base_sp = item["base"]
                resumo_ag_rest = termometro_operacao.resumir_aging_shopee(df_shopee, base=base_sp, escopo="restante")
                legenda_lider = termometro_operacao.formatar_resumo_lideranca_whatsapp(
                    f"Shopee {base_sp}", resumo_ag_rest
                )
                ok, info = _enviar_img(destino_lider, item["path"], caption=legenda_lider)
                if ok:
                    envios_shopee_base += 1
                else:
                    erros.append(f"Shopee Liderança {base_sp}: {info}")
                time.sleep(0.5 if usar_tg else 0.8)
        else:
            erros.append("Shopee: nenhum arquivo Forward Order encontrado em Downloads ou downloads_shopee.")
    except Exception as e:
        erros.append(f"Shopee: {e}")

    canal_txt = "Telegram" if usar_tg else "WhatsApp"
    resumo = (
        f"✅ Rodada ({hora_ini} • {canal_txt}) concluída!\n"
        f"• 🚚 iMile Em Rota + Ocorrência: {envios_imile_rota} print(s)\n"
        f"• 🏢 iMile Na Base (Liderança): {envios_imile_base} print(s)\n"
        f"• 🟧 Shopee Em Rota + Ocorrência: {envios_shopee_rota} print(s)\n"
        f"• 🏢 Shopee Na Base (Liderança): {envios_shopee_base} print(s)"
    )
    if erros:
        resumo += "\n\n⚠️ Avisos:\n" + "\n".join(f"- {e}" for e in erros[:6])
    print(resumo)
    total_ok = envios_imile_rota + envios_imile_base + envios_shopee_rota + envios_shopee_base
    return total_ok > 0, resumo


if __name__ == "__main__":
    local = "--local" in sys.argv
    executar_envio_horario_suporte(usar_shopee_local=local)
