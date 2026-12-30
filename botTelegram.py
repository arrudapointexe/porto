import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import subprocess
import sys
import os
import json
import html
import uuid
import base64
import urllib.parse
import requests
from playwright.sync_api import sync_playwright
import re
from dotenv import load_dotenv
import schedule
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import sync_time_patch  #offset time do googlinho

DIRETORIO_BASE_BOT = os.path.dirname(os.path.abspath(__file__))
try:
    os.chdir(DIRETORIO_BASE_BOT)
except Exception:
    pass
load_dotenv(os.path.join(DIRETORIO_BASE_BOT, ".env"))

#omports
from gerar_perdas import extrair_relatorio_diario_completo
from SLAimile import atualizar_bd_manha, extrair_e_comparar_sla
from acareacoes import rodar_automacao_acareacao, rodar_automacao_acareacao_incremental
from shopee import carregar_dicionario_ceps, baixar_planilha_shopee, gerar_relatorio_shopee
from SLAShopee_novo import executar_rotina_shopee_do_bot
from recebimento_shopee import executar_recebimento_volumetria
from SLA_Arrival import executar_rotina_sla_arrival
from config import CHAT_ID_ALVO, BASES_ACAREACOES, BASES_SLA, ITR_LOC_CITIES, ITR_INT_CITIES, JML_LOC_CITIES, JML_INT_CITIES
from shopee_at_automator import extrair_codigo_barras, gerar_at_shopee
from ranking_entregas import rotina_ranking_entregas



TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
bot = telebot.TeleBot(TOKEN)

URL_WEBHOOK_DRIVE_PADRAO = "https://script.google.com/macros/s/AKfycbxxI0is8bSiwhlLl17qWrKB2X2Q5wuEqdrsBaahqFhNzV5gmW1j_0toMLPVB_xmP4eU/exec"
URL_WEBHOOK_DRIVE = (os.getenv("URL_WEBHOOK_DRIVE") or URL_WEBHOOK_DRIVE_PADRAO).strip().strip('"').strip("'")
if "AKfycbw5jfWjFhxEatj1JhrZlPbs_0H5grj7F7zBZJjdLAZ9K7gyM2R1M_IY1OhkxccuS0FF" in URL_WEBHOOK_DRIVE:
    URL_WEBHOOK_DRIVE = URL_WEBHOOK_DRIVE_PADRAO
URL_SITE_ACAREACAO = (os.getenv("URL_SITE") or "https://imileacarea.streamlit.app").strip().rstrip("/")
WHATSAPP_API_URL = (os.getenv("WHATSAPP_API_URL") or "http://127.0.0.1:3001").strip().rstrip("/")
WHATSAPP_DESTINO_ACAREACAO = (os.getenv("WHATSAPP_DESTINO_ACAREACAO") or "5531971463005@c.us").strip()
PASTA_PROVAS_ACAREACAO = os.path.join(DIRETORIO_BASE_BOT, "acareacao_provas")
MAPA_MOTORISTAS_WPP = os.path.join(PASTA_PROVAS_ACAREACAO, "mapa_motoristas.json")

_wpp_picker_lock = threading.Lock()
_wpp_opcoes_contato = {}   # token curto -> {awb, nome, chatId, telefone, motorista_key}
_wpp_busca_pendente = {}   # chat_id -> {awb, motorista_key}

_validacoes_lock = threading.Lock()
_validacoes_em_andamento = set()


def _extrair_campos_legenda_validacao(caption):
    campos = {}
    for linha in str(caption or "").splitlines():
        linha_s = linha.strip()
        if linha_s.startswith("👤 Motorista:"):
            campos["motorista"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("📦 AWB:"):
            campos["awb"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("📄 Ref:"):
            campos["ref"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("🧑 Cliente:"):
            campos["cliente"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("📞 Telefone:"):
            campos["telefone"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("🏷️ Produto:"):
            campos["produto"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("⏰ Prazo:"):
            campos["prazo"] = linha_s.split(":", 1)[1].strip()
        elif linha_s.startswith("📁 Arquivo:"):
            campos["arquivo"] = linha_s.split(":", 1)[1].strip()
    return campos


def _base_legenda_sem_status(caption):
    linhas = []
    for linha in str(caption or "").splitlines():
        l_strip = linha.strip()
        if (
            l_strip.startswith("🔎 Confira o print")
            or l_strip.startswith("⏳ ")
            or l_strip.startswith("✅ APROVADO")
            or l_strip.startswith("❌ REPROVADO")
            or l_strip.startswith("⚠️ Falha ao enviar")
        ):
            continue
        linhas.append(linha)
    return "\n".join(linhas).rstrip()


def _primeiro_nome_motorista(mot_completo):
    nome_limpo = re.sub(r'\(.*?\)', '', str(mot_completo or "")).strip()
    nome_limpo = nome_limpo.split('-')[0].strip()
    primeiro = nome_limpo.split(' ')[0].strip() if nome_limpo else ""
    return primeiro.title() if primeiro else "Motorista"


def _upload_bytes_para_drive(img_bytes, nome_arquivo, mimetype="image/jpeg"):
    try:
        payload = {
            "filename": nome_arquivo,
            "mimetype": mimetype,
            "base64": base64.b64encode(img_bytes).decode("utf-8"),
        }
        resp = requests.post(URL_WEBHOOK_DRIVE, json=payload, timeout=45)
        try:
            dados = resp.json()
        except ValueError:
            return False, f"Resposta inválida do Drive (HTTP {resp.status_code})"

        if dados.get("status") == "success":
            return True, dados.get("url") or dados.get("id") or ""
        return False, str(dados.get("message") or "Erro desconhecido no Drive")
    except Exception as e:
        return False, str(e)


def _montar_url_whatsapp_reprovacao(base_sigla, awb, campos):
    primeiro_nome = _primeiro_nome_motorista(campos.get("motorista", ""))
    cliente = campos.get("cliente", "N/A")
    ref_val = campos.get("ref", "")
    prazo = campos.get("prazo", "N/A")
    linha_ref = f"📄 *Nº de Referência:* {ref_val}\n" if ref_val and ref_val.upper() != "N/A" else ""

    texto = (
        f"⚠️ *Comprovante de Acareação Recusado* ⚠️\n\n"
        f"Olá {primeiro_nome}! O comprovante enviado para o pacote abaixo *não foi aprovado* na validação da base e precisa ser reenviado:\n\n"
        f"📦 *Código:* {awb}\n"
        f"{linha_ref}"
        f"🧑 *Cliente:* {cliente}\n"
        f"⏰ *Prazo:* {prazo}\n\n"
        f"Por favor, envie um novo comprovante correto pelo portal:\n"
        f"🌐 {URL_SITE_ACAREACAO}/?base={base_sigla}\n\n"
        f"*Regras obrigatórias:*\n"
        f"1️⃣ *Print do WhatsApp:* conversa confirmando o recebimento (código do pedido, nome e telefone igual ao sistema, contato NÃO salvo na agenda).\n"
        f"2️⃣ *Protocolo Escrito:* preenchido corretamente + foto da folha e foto com a fachada atrás."
    )
    return f"https://wa.me/?text={urllib.parse.quote(texto, safe='*:/(),.-_~')}", primeiro_nome


@bot.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(("acarea_apr|", "acarea_rep|")))
def handle_validacao_comprovante(call):
    partes = call.data.split("|", 2)
    if len(partes) < 3:
        bot.answer_callback_query(call.id, "Dados inválidos no botão.")
        return

    acao, base_sigla, awb = partes[0], partes[1], partes[2]
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    legenda_atual = call.message.caption or ""
    campos = _extrair_campos_legenda_validacao(legenda_atual)
    legenda_base = _base_legenda_sem_status(legenda_atual)

    chave_msg = (chat_id, msg_id)
    with _validacoes_lock:
        if chave_msg in _validacoes_em_andamento:
            bot.answer_callback_query(call.id, "⏳ Já estou processando este comprovante...")
            return
        _validacoes_em_andamento.add(chave_msg)

    try:
        if acao == "acarea_apr":
            bot.answer_callback_query(call.id, "⏳ Enviando comprovante para o Google Drive...")
            try:
                bot.edit_message_caption(
                    caption=f"{legenda_base}\n\n⏳ Enviando foto para o Google Drive..."[:1024],
                    chat_id=chat_id,
                    message_id=msg_id,
                    reply_markup=None,
                )
            except Exception:
                pass

            if not call.message.photo:
                raise RuntimeError("Nenhuma imagem encontrada nesta mensagem.")

            file_id = call.message.photo[-1].file_id
            file_info = bot.get_file(file_id)
            img_bytes = bot.download_file(file_info.file_path)

            nome_arquivo = campos.get("arquivo") or f"{base_sigla}_{awb}_{campos.get('cliente', 'Cliente')}.jpeg".replace(" ", "_")
            nome_arquivo = re.sub(r'[\\/:*?"<>|\r\n]+', '_', nome_arquivo)

            ok, retorno = _upload_bytes_para_drive(img_bytes, nome_arquivo, mimetype="image/jpeg")
            if ok:
                markup_ok = None
                if isinstance(retorno, str) and retorno.startswith("http"):
                    markup_ok = InlineKeyboardMarkup(row_width=1)
                    markup_ok.add(InlineKeyboardButton(text="📂 Ver foto no Google Drive", url=retorno))

                nova_legenda = f"{legenda_base}\n\n✅ APROVADO E SALVO NO GOOGLE DRIVE!"[:1024]
                bot.edit_message_caption(
                    caption=nova_legenda,
                    chat_id=chat_id,
                    message_id=msg_id,
                    reply_markup=markup_ok,
                )
            else:
                markup_retry = InlineKeyboardMarkup(row_width=1)
                markup_retry.add(InlineKeyboardButton(text="✅ Aprovar e Enviar p/ Drive", callback_data=f"acarea_apr|{base_sigla}|{awb}"))
                markup_retry.add(InlineKeyboardButton(text="❌ Reprovar", callback_data=f"acarea_rep|{base_sigla}|{awb}"))
                nova_legenda = f"{legenda_base}\n\n⚠️ Falha ao enviar ao Drive: {retorno}"[:1024]
                bot.edit_message_caption(
                    caption=nova_legenda,
                    chat_id=chat_id,
                    message_id=msg_id,
                    reply_markup=markup_retry,
                )

        elif acao == "acarea_rep":
            bot.answer_callback_query(call.id, "❌ Comprovante reprovado.")
            url_wpp, primeiro_nome = _montar_url_whatsapp_reprovacao(base_sigla, awb, campos)

            markup_rep = InlineKeyboardMarkup(row_width=1)
            markup_rep.add(InlineKeyboardButton(text=f"📲 Cobrar novo print ({primeiro_nome})", url=url_wpp))
            markup_rep.add(InlineKeyboardButton(text="↩️ Desfazer e Aprovar p/ Drive", callback_data=f"acarea_apr|{base_sigla}|{awb}"))

            nova_legenda = f"{legenda_base}\n\n❌ REPROVADO — Não enviado ao Drive."[:1024]
            bot.edit_message_caption(
                caption=nova_legenda,
                chat_id=chat_id,
                message_id=msg_id,
                reply_markup=markup_rep,
            )
    except Exception as e:
        print(f"[Validação] Erro ao processar callback {call.data}: {e}")
        try:
            markup_err = InlineKeyboardMarkup(row_width=1)
            markup_err.add(InlineKeyboardButton(text="✅ Aprovar e Enviar p/ Drive", callback_data=f"acarea_apr|{base_sigla}|{awb}"))
            markup_err.add(InlineKeyboardButton(text="❌ Reprovar", callback_data=f"acarea_rep|{base_sigla}|{awb}"))
            bot.edit_message_caption(
                caption=f"{legenda_base}\n\n⚠️ Falha ao enviar ao Drive: {e}"[:1024],
                chat_id=chat_id,
                message_id=msg_id,
                reply_markup=markup_err,
            )
        except Exception:
            pass
    finally:
        with _validacoes_lock:
            _validacoes_em_andamento.discard(chave_msg)


def _carregar_mapa_motoristas_wpp():
    try:
        if os.path.isfile(MAPA_MOTORISTAS_WPP):
            with open(MAPA_MOTORISTAS_WPP, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _salvar_mapa_motorista_wpp(motorista_key, nome, chat_id_wpp, telefone=""):
    chave = str(motorista_key or "").strip().upper()
    if not chave or chave == "MOTORISTA" or not chat_id_wpp:
        return
    try:
        os.makedirs(PASTA_PROVAS_ACAREACAO, exist_ok=True)
        mapa = _carregar_mapa_motoristas_wpp()
        mapa[chave] = {
            "nome": str(nome or "").strip(),
            "chatId": str(chat_id_wpp).strip(),
            "telefone": str(telefone or "").strip(),
        }
        with open(MAPA_MOTORISTAS_WPP, "w", encoding="utf-8") as f:
            json.dump(mapa, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[WPP Mapa] Aviso ao salvar contato de {chave}: {e}")


def _carregar_dados_acareacao(awb):
    awb_seguro = re.sub(r'[^A-Za-z0-9_-]', '', str(awb or '').strip())
    caminho_json = os.path.join(PASTA_PROVAS_ACAREACAO, f"{awb_seguro}.json")
    if not os.path.isfile(caminho_json):
        return None, awb_seguro
    with open(caminho_json, "r", encoding="utf-8") as f:
        return json.load(f), awb_seguro


def _formatar_tel_curto(tel):
    d = re.sub(r'\D', '', str(tel or ''))
    if d.startswith("55") and len(d) >= 12:
        d = d[2:]
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    return d


def _buscar_contatos_whatsapp_api(termo, limite=6):
    try:
        resp = requests.get(
            f"{WHATSAPP_API_URL}/buscar_contato",
            params={"q": str(termo or "").strip(), "limit": limite},
            timeout=20,
        )
        if resp.status_code == 200:
            data = resp.json()
            return True, data.get("contatos") or []
        return False, f"HTTP {resp.status_code}"
    except requests.exceptions.ConnectionError:
        return False, "WhatsApp Bot offline na porta 3001. Inicie com 'node index.js' em c:\\bots\\whatsapp_bot."
    except Exception as e:
        return False, str(e)


def _registrar_opcao_contato(awb, motorista_key, nome, chat_id_wpp, telefone=""):
    token = uuid.uuid4().hex[:10]
    with _wpp_picker_lock:
        if len(_wpp_opcoes_contato) > 500:
            # Limpa entradas mais antigas para não crescer indefinidamente
            for k in list(_wpp_opcoes_contato.keys())[:250]:
                _wpp_opcoes_contato.pop(k, None)
        _wpp_opcoes_contato[token] = {
            "awb": awb,
            "motorista_key": motorista_key,
            "nome": nome,
            "chatId": chat_id_wpp,
            "telefone": telefone,
        }
    return token


def _enviar_acareacao_whatsapp_api(awb, destino_chat_id=None):
    dados, awb_seguro = _carregar_dados_acareacao(awb)
    if not dados:
        return False, f"Dados da acareação {awb_seguro} não encontrados (talvez seja antiga). Rode a extração novamente."

    payload = {
        "chatId": destino_chat_id or WHATSAPP_DESTINO_ACAREACAO,
        "message": dados.get("texto_whatsapp", ""),
        "images": [
            {"path": ft.get("path", ""), "caption": ft.get("caption", "")}
            for ft in (dados.get("fotos") or [])
            if ft.get("path") and os.path.isfile(ft.get("path"))
        ],
    }

    try:
        resp = requests.post(f"{WHATSAPP_API_URL}/send_acareacao", json=payload, timeout=45)
        try:
            res_json = resp.json()
        except ValueError:
            res_json = {}
        if resp.status_code == 200 and res_json.get("success"):
            qtd_fotos = res_json.get("fotos_enviadas", 0)
            mot = dados.get("motorista", "MOTORISTA")
            return True, f"{mot} ({awb_seguro}): {qtd_fotos} foto(s) + mensagem padrão"
        return False, str(res_json.get("error") or f"HTTP {resp.status_code}")
    except requests.exceptions.ConnectionError:
        return False, "WhatsApp Bot offline na porta 3001. Inicie com 'node index.js' em c:\\bots\\whatsapp_bot."
    except Exception as e:
        return False, str(e)


def _montar_teclado_contatos_whatsapp(awb, motorista_key, contatos, contato_salvo=None, numero_digitado=None):
    markup = InlineKeyboardMarkup(row_width=1)
    adicionados = set()

    if contato_salvo and contato_salvo.get("chatId"):
        tel_fmt = _formatar_tel_curto(contato_salvo.get("telefone", ""))
        rotulo = f"⭐ {contato_salvo.get('nome', 'Contato salvo')}" + (f" ({tel_fmt})" if tel_fmt else "")
        tok = _registrar_opcao_contato(
            awb,
            motorista_key,
            contato_salvo.get("nome", "Contato salvo"),
            contato_salvo["chatId"],
            contato_salvo.get("telefone", ""),
        )
        markup.add(InlineKeyboardButton(text=rotulo[:60], callback_data=f"wpp_go|{tok}"))
        adicionados.add(contato_salvo["chatId"])

    if numero_digitado:
        dig = re.sub(r'\D', '', str(numero_digitado))
        if len(dig) in (10, 11):
            dig = "55" + dig
        if len(dig) >= 12:
            cid_num = f"{dig}@c.us"
            if cid_num not in adicionados:
                tel_fmt = _formatar_tel_curto(dig)
                tok = _registrar_opcao_contato(awb, motorista_key, tel_fmt or dig, cid_num, dig)
                markup.add(InlineKeyboardButton(text=f"📲 Enviar direto p/ {tel_fmt or dig}", callback_data=f"wpp_go|{tok}"))
                adicionados.add(cid_num)

    for c in (contatos or [])[:6]:
        cid = c.get("chatId")
        if not cid or cid in adicionados:
            continue
        nome_c = str(c.get("nome") or c.get("telefone") or cid).strip()
        tel_fmt = _formatar_tel_curto(c.get("telefone", ""))
        rotulo = f"👤 {nome_c}" + (f" ({tel_fmt})" if tel_fmt and tel_fmt not in nome_c else "")
        tok = _registrar_opcao_contato(awb, motorista_key, nome_c, cid, c.get("telefone", ""))
        markup.add(InlineKeyboardButton(text=rotulo[:60], callback_data=f"wpp_go|{tok}"))
        adicionados.add(cid)

    markup.add(InlineKeyboardButton(text="🔎 Buscar outro nome / digitar nº", callback_data=f"wpp_search|{awb}"))
    markup.add(InlineKeyboardButton(text="📥 Mandar p/ meu PVD (eu encaminho)", callback_data=f"wpp_acarea|{awb}"))
    markup.add(InlineKeyboardButton(text="❌ Cancelar", callback_data=f"wpp_cancel|{awb}"))
    return markup


def _abrir_seletor_contato_whatsapp(chat_id, awb, termo_busca=None, numero_digitado=None):
    dados, awb_seguro = _carregar_dados_acareacao(awb)
    if not dados:
        bot.send_message(chat_id, f"❌ Dados da acareação {awb_seguro} não encontrados. Rode a extração novamente.")
        return

    mot_completo = (dados.get("motorista_completo") or dados.get("motorista") or "MOTORISTA").strip().upper()
    mot_primeiro = (dados.get("motorista") or mot_completo.split(" ")[0]).strip().upper()
    mapa = _carregar_mapa_motoristas_wpp()
    contato_salvo = mapa.get(mot_completo) or mapa.get(mot_primeiro)

    termo_inicial = termo_busca or mot_completo
    ok, res = _buscar_contatos_whatsapp_api(termo_inicial, limite=6)
    if not ok:
        bot.send_message(chat_id, f"❌ Não consegui consultar seus contatos do WhatsApp:\n{res}")
        return

    contatos = res
    if not contatos and not termo_busca and mot_primeiro and mot_primeiro != mot_completo:
        ok2, res2 = _buscar_contatos_whatsapp_api(mot_primeiro, limite=6)
        if ok2:
            contatos = res2

    markup = _montar_teclado_contatos_whatsapp(
        awb_seguro,
        mot_completo,
        contatos,
        contato_salvo=contato_salvo,
        numero_digitado=numero_digitado,
    )

    if contatos or contato_salvo or numero_digitado:
        titulo = (
            f"🎯 <b>Escolha o contato do WhatsApp</b> para enviar <b>{html.escape(mot_completo)}</b> "
            f"(<code>{html.escape(awb_seguro)}</code>):"
        )
    else:
        titulo = (
            f"🤷 Não encontrei nenhum contato salvo com <b>{html.escape(termo_inicial)}</b> para "
            f"<code>{html.escape(awb_seguro)}</code>.\nClique em <b>🔎 Buscar outro nome / digitar nº</b> abaixo:"
        )
    bot.send_message(chat_id, titulo, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(
    func=lambda call: bool(call.data) and call.data.startswith(("wpp_acarea|", "wpp_lote|", "wpp_pick|", "wpp_go|", "wpp_search|", "wpp_cancel|"))
)
def handle_enviar_acareacao_whatsapp(call):
    partes = call.data.split("|", 1)
    if len(partes) < 2:
        bot.answer_callback_query(call.id, "Botão inválido.")
        return

    acao, alvo = partes[0], partes[1].strip()
    chat_id = call.message.chat.id
    msg_id = call.message.message_id

    if acao == "wpp_pick":
        bot.answer_callback_query(call.id, "🔎 Buscando contato nos seus contatos do WhatsApp...")
        threading.Thread(
            target=_abrir_seletor_contato_whatsapp,
            args=(chat_id, alvo),
            daemon=True,
        ).start()
        return

    if acao == "wpp_search":
        dados, awb_seguro = _carregar_dados_acareacao(alvo)
        mot_key = ((dados or {}).get("motorista_completo") or (dados or {}).get("motorista") or "MOTORISTA").strip().upper()
        with _wpp_picker_lock:
            _wpp_busca_pendente[chat_id] = {"awb": awb_seguro, "motorista_key": mot_key}
        bot.answer_callback_query(call.id, "🔎 Digite o nome ou número no chat!")
        markup_cancel = InlineKeyboardMarkup(row_width=1)
        markup_cancel.add(InlineKeyboardButton(text="❌ Cancelar busca", callback_data=f"wpp_cancel|{awb_seguro}"))
        bot.send_message(
            chat_id,
            f"🔎 Digite o <b>nome do contato</b> (como está salvo no seu WhatsApp) ou o <b>número com DDD</b> (ex: <code>31999998888</code>) para o pacote <code>{html.escape(awb_seguro)}</code>:",
            parse_mode="HTML",
            reply_markup=markup_cancel,
        )
        return

    if acao == "wpp_cancel":
        with _wpp_picker_lock:
            _wpp_busca_pendente.pop(chat_id, None)
        bot.answer_callback_query(call.id, "Cancelado.")
        try:
            bot.edit_message_text("❌ Envio cancelado.", chat_id=chat_id, message_id=msg_id, reply_markup=None)
        except Exception:
            pass
        return

    if acao == "wpp_go":
        with _wpp_picker_lock:
            opcao = _wpp_opcoes_contato.get(alvo)
        if not opcao:
            bot.answer_callback_query(call.id, "⚠️ Opção expirada. Clique em 'Enviar p/ Motorista' novamente.")
            return

        nome_dest = opcao["nome"]
        awb_dest = opcao["awb"]
        bot.answer_callback_query(call.id, f"📤 Enviando para {nome_dest}...")
        try:
            bot.edit_message_text(
                f"⏳ Enviando fotos + mensagem padrão de <code>{html.escape(awb_dest)}</code> para <b>{html.escape(nome_dest)}</b>...",
                chat_id=chat_id,
                message_id=msg_id,
                parse_mode="HTML",
                reply_markup=None,
            )
        except Exception:
            pass

        def _worker_destino():
            ok, info = _enviar_acareacao_whatsapp_api(awb_dest, destino_chat_id=opcao["chatId"])
            if ok:
                _salvar_mapa_motorista_wpp(
                    opcao.get("motorista_key"),
                    nome_dest,
                    opcao["chatId"],
                    opcao.get("telefone", ""),
                )
                txt_ok = (
                    f"✅ <b>Enviado no WhatsApp para {html.escape(nome_dest)}!</b>\n"
                    f"({html.escape(info)})"
                )
                try:
                    bot.edit_message_text(txt_ok, chat_id=chat_id, message_id=msg_id, parse_mode="HTML")
                except Exception:
                    bot.send_message(chat_id, txt_ok, parse_mode="HTML")
            else:
                txt_err = f"❌ Falha ao enviar para <b>{html.escape(nome_dest)}</b>:\n{html.escape(str(info))}"
                markup_retry = InlineKeyboardMarkup(row_width=1)
                markup_retry.add(InlineKeyboardButton(text="🔎 Escolher outro contato", callback_data=f"wpp_pick|{awb_dest}"))
                markup_retry.add(InlineKeyboardButton(text="📥 Mandar p/ meu PVD", callback_data=f"wpp_acarea|{awb_dest}"))
                try:
                    bot.edit_message_text(txt_err, chat_id=chat_id, message_id=msg_id, parse_mode="HTML", reply_markup=markup_retry)
                except Exception:
                    bot.send_message(chat_id, txt_err, parse_mode="HTML", reply_markup=markup_retry)

        threading.Thread(target=_worker_destino, daemon=True).start()
        return

    if acao == "wpp_acarea":
        bot.answer_callback_query(call.id, "📤 Enviando fotos + mensagem pro seu WhatsApp...")

        def _worker_unico():
            ok, info = _enviar_acareacao_whatsapp_api(alvo)
            if ok:
                bot.send_message(chat_id, f"✅ Enviado pro seu WhatsApp! ({info})\nAgora é só selecionar e encaminhar pro motorista.")
            else:
                bot.send_message(chat_id, f"❌ Não foi possível enviar {alvo} pro WhatsApp:\n{info}")

        threading.Thread(target=_worker_unico, daemon=True).start()
        return

    if acao == "wpp_lote":
        lote_seguro = re.sub(r'[^A-Za-z0-9_-]', '', alvo)
        caminho_lote = os.path.join(PASTA_PROVAS_ACAREACAO, f"lote_{lote_seguro}.json")
        if not os.path.isfile(caminho_lote):
            bot.answer_callback_query(call.id, "⚠️ Lote não encontrado. Use os botões individuais.")
            return

        bot.answer_callback_query(call.id, "📤 Enviando todas as acareações pro seu WhatsApp...")

        def _worker_lote():
            try:
                with open(caminho_lote, "r", encoding="utf-8") as f:
                    lote = json.load(f)
                awbs = lote.get("awbs") or []
                if not awbs:
                    bot.send_message(chat_id, "⚠️ Nenhuma acareação encontrada neste lote.")
                    return

                enviados = 0
                erros = []
                for idx_a, awb_item in enumerate(awbs):
                    ok, info = _enviar_acareacao_whatsapp_api(awb_item)
                    if ok:
                        enviados += 1
                    else:
                        erros.append(f"{awb_item}: {info}")
                        if "offline na porta 3001" in info:
                            break
                    if idx_a < len(awbs) - 1:
                        time.sleep(1.2)

                msg_res = f"✅ Enviadas {enviados}/{len(awbs)} acareação(ões) (fotos + mensagem padrão) pro seu WhatsApp!"
                if erros:
                    msg_res += "\n\n⚠️ Falhas:\n" + "\n".join(erros[:5])
                bot.send_message(chat_id, msg_res)
            except Exception as e:
                bot.send_message(chat_id, f"❌ Erro ao enviar lote pro WhatsApp: {e}")

        threading.Thread(target=_worker_lote, daemon=True).start()


@bot.message_handler(func=lambda msg: bool(msg.text) and not msg.text.startswith('/') and msg.chat.id in _wpp_busca_pendente)
def handle_busca_manual_contato_whatsapp(msg):
    chat_id = msg.chat.id
    with _wpp_picker_lock:
        pendencia = _wpp_busca_pendente.pop(chat_id, None)
    if not pendencia:
        return

    termo = (msg.text or "").strip()
    digitos = re.sub(r'\D', '', termo)
    eh_numero = len(digitos) >= 10 and len(digitos) <= 13 and len(re.sub(r'[\d\s()+-]', '', termo)) == 0
    threading.Thread(
        target=_abrir_seletor_contato_whatsapp,
        args=(chat_id, pendencia["awb"]),
        kwargs={"termo_busca": termo, "numero_digitado": digitos if eh_numero else None},
        daemon=True,
    ).start()

#sla e lat
def executar_fluxo_sla(sigla, usuario, senha, chat_id):
    bot.send_message(chat_id, f"⏳ Iniciando extração e comparação de SLA da base {sigla} com o BD de hoje...")
    
    cidades_loc = JML_LOC_CITIES if sigla == "JML" else ITR_LOC_CITIES
    cidades_int = JML_INT_CITIES if sigla == "JML" else ITR_INT_CITIES
    
    img_path, msg = extrair_e_comparar_sla(usuario, senha, sigla, cidades_loc, cidades_int)
    
    if img_path and msg and "❌ Erro" not in msg:
        try:
            with open(img_path, 'rb') as foto:
                bot.send_photo(chat_id, foto, caption=msg, parse_mode="Markdown")
            bot.send_message(chat_id, f"✅ Processo SLA {sigla} finalizado com sucesso!")
        except Exception as e:
            bot.send_message(chat_id, f"❌ Erro ao enviar imagem SLA {sigla}: {e}")
    else:
        bot.send_message(chat_id, msg if msg else f"🚨 Erro crítico na base {sigla}.")

#arrival e oc
def executar_fluxo_arrival(sigla, usuario, senha, chat_id):
    bot.send_message(chat_id, f"⏳ Iniciando extração de SLA Arrival da base {sigla}...")
    try:
        img_path, msg = executar_rotina_sla_arrival(sigla, usuario, senha)
        if img_path:
            with open(img_path, 'rb') as foto:
                bot.send_photo(chat_id, foto, caption=msg, parse_mode="Markdown")
            bot.send_message(chat_id, f"✅ Processo Arrival {sigla} finalizado com sucesso!")
        else:
            bot.send_message(chat_id, msg)
    except Exception as e:
        bot.send_message(chat_id, f"❌ Erro fatal ao executar Arrival de {sigla}: {e}")

#acareações e resumo
def executar_fluxo_acareacao(sigla, usuario, senha, chat_id):
    import importlib, acareacoes
    importlib.reload(acareacoes)
    arquivo_gerado = acareacoes.rodar_automacao_acareacao(sigla, usuario, senha, bot, chat_id)
    
    if arquivo_gerado and os.path.exists(arquivo_gerado):
        try:
            with open(arquivo_gerado, 'rb') as doc:
                bot.send_document(chat_id, doc, caption=f"📦 Planilha de Acareações {sigla} extraída e enviada ao Drive com sucesso!")
        except Exception as e:
            bot.send_message(chat_id, f"⚠️ A automação rodou, mas falhou ao enviar o Excel aqui no Telegram: {e}")
    else:
        bot.send_message(chat_id, f"✅ Processo de acareação da {sigla} finalizado, mas nenhum dado novo precisou ser salvo.")

def executar_fluxo_acareacao_incremental(sigla, usuario, senha, chat_id):
    import importlib, acareacoes
    importlib.reload(acareacoes)
    arquivo_gerado = acareacoes.rodar_automacao_acareacao_incremental(sigla, usuario, senha, bot, chat_id)
    
    if arquivo_gerado and os.path.exists(arquivo_gerado):
        try:
            with open(arquivo_gerado, 'rb') as doc:
                bot.send_document(chat_id, doc, caption=f"📦 Planilha de Acareações {sigla} extraída e enviada ao Drive com sucesso!")
        except Exception as e:
            bot.send_message(chat_id, f"⚠️ A automação rodou, mas falhou ao enviar o Excel aqui no Telegram: {e}")
    else:
        bot.send_message(chat_id, f"✅ Processo de acareação da {sigla} finalizado, mas nenhum dado novo precisou ser salvo.")

def calcular_resumo_base(caminho_excel):
    from datetime import datetime, timedelta
    import pandas as pd
    if not caminho_excel or not os.path.exists(caminho_excel):
        return 0, 0
    try:
        df = pd.read_excel(caminho_excel)
        total = len(df)
        urgentes = 0
        agora = datetime.now()
        limite_5h = agora + timedelta(hours=5)
        
        if 'Prazo do Processo' in df.columns:
            for prazo_texto in df['Prazo do Processo'].dropna().astype(str):
                try:
                    try:
                        prazo_dt = datetime.strptime(prazo_texto.strip(), "%Y-%m-%d %H:%M:%S")
                    except:
                        prazo_dt = datetime.strptime(prazo_texto.strip()[:16], "%Y-%m-%d %H:%M")
                    
                    if prazo_dt <= limite_5h:
                        urgentes += 1
                except: pass
        return total, urgentes
    except:
        return 0, 0

# ==============================================================
# COMANDOS PRINCIPAIS DO BOT
# ==============================================================
@bot.message_handler(commands=['ajuda', 'start'])
def send_welcome(message):
    texto = (
        "Olá! Escolha um comando abaixo:\n\n"
        "🚚 *SHOPEE:*\n"
        "/shopee - Gerar Tabela Dinâmica de Vencimentos\n\n"
        "📊 *Relatórios:*\n"
        "/kpi - Atualiza o Dashboard Mensal\n"
        "/perdas - Relatório diário de inventários\n\n"
        "📈 *SLA e Latência (Automático 12, 15, 18 e 21h):*\n"
        "/bd_manha - Baixar o Inventário BD Matinal (iMile)\n"
        "/vencimento - Tabela dinâmica de aging (Latência Consolidada)\n"
        "/bd_manha_shopee - 🆕 Cache Matinal do Piso (Shopee)\n"
        "/consulta_shopee - 🆕 Pesquisa em Lote de Entregues (Shopee)\n"
        "/recebimento_shopee - 🆕 Volumetria de Recebimento do dia (Shopee)\n"
        "/jml - Checar SLA Atual JML\n"
        "/itr - Checar SLA Atual ITR\n"
        "/ctg - Checar SLA Atual CTG\n\n"
        "📦 *Automação de Acareações:*\n"
        "/acarea - Rodar todas as bases no Modo Turbo\n"
        "/acareajml - Buscar e subir acareações JML\n"
        "/acareaitr - Buscar e subir acareações ITR\n"
        "/acareactg - Buscar e subir acareações CTG\n"
        "/acareaatualjml - Atualizar apenas novas acareações JML\n"
        "/acareaatualitr - Atualizar apenas novas acareações ITR\n"
    )
    bot.reply_to(message, texto, parse_mode="Markdown")

@bot.message_handler(commands=['shopee'])
def command_shopee(message):
    bot.send_message(message.chat.id, "🔍 Iniciando a extração do Export Forward no portal da Shopee. Aguarde...")
    caminho_forward = baixar_planilha_shopee()
    if not caminho_forward or not os.path.exists(caminho_forward):
        bot.send_message(message.chat.id, "❌ Erro ao baixar o arquivo da Shopee. Verifique o portal ou o login.")
        return

    caminho_ceps = "base_ceps.xlsx"
    mapa_ceps = carregar_dicionario_ceps(caminho_ceps)
    if not mapa_ceps:
        bot.send_message(message.chat.id, "⚠️ Aviso: Base de CEPs vazia. Alguns pacotes ficarão sem cidade.")

    bot.send_message(message.chat.id, "📊 Planilha baixada! Gerando as imagens por rota...")
    mensagens, imagens = gerar_relatorio_shopee(caminho_forward, mapa_ceps)
    
    if not imagens: 
        for msg in mensagens:
            bot.send_message(message.chat.id, msg)
    else:
        for i, img in enumerate(imagens):
            if os.path.exists(img):
                with open(img, 'rb') as foto:
                    bot.send_photo(message.chat.id, foto, caption=mensagens[i], parse_mode="Markdown")
        if len(mensagens) > len(imagens):
            for aviso_extra in mensagens[len(imagens):]:
                bot.send_message(message.chat.id, aviso_extra)

@bot.message_handler(commands=['bd_manha_shopee'])
def command_bd_manha_shopee(message):
    bot.send_message(message.chat.id, "🌅 Iniciando Cache Matinal da Shopee (Piso)... Isso pode levar alguns minutos.")
    resultado = executar_rotina_shopee_do_bot("matinal")
    if resultado and resultado.get('mensagens'):
        mensagens = resultado['mensagens']
        imagens = resultado['imagens']
        for i, img in enumerate(imagens):
            if os.path.exists(img):
                with open(img, 'rb') as foto:
                    bot.send_photo(message.chat.id, foto, caption=mensagens[i] if i < len(mensagens) else "", parse_mode="Markdown")
        if len(mensagens) > len(imagens):
            for aviso in mensagens[len(imagens):]:
                bot.send_message(message.chat.id, aviso)
    else:
         bot.send_message(message.chat.id, "❌ Falha ao executar rotina matinal da Shopee.")

@bot.message_handler(commands=['consulta_shopee'])
def command_consulta_shopee(message):
    bot.send_message(message.chat.id, "🔍 Iniciando Pesquisa em Lote da Shopee para atualizar status...")
    resultado = executar_rotina_shopee_do_bot("consulta")
    if resultado and 'mensagem' in resultado:
        bot.send_message(message.chat.id, resultado['mensagem'], parse_mode="Markdown")
    else:
        bot.send_message(message.chat.id, "❌ Falha ao realizar a consulta em lote da Shopee.")

@bot.message_handler(commands=['recebimento_shopee'])
def command_recebimento_shopee(message):
    bot.send_message(message.chat.id, "📦 Iniciando extração da volumetria de recebimento de hoje da Shopee. Isso pode levar 1 minuto...")
    resultado = executar_recebimento_volumetria()
    if resultado:
        bot.send_message(message.chat.id, resultado, parse_mode="HTML")
    else:
        bot.send_message(message.chat.id, "❌ Falha ao extrair a volumetria de recebimento.")

@bot.message_handler(commands=['meuid'])
def descobrir_id(message):
    bot.reply_to(message, f"O ID deste chat é: `{message.chat.id}`", parse_mode="Markdown")

@bot.message_handler(commands=['kpi'])
def extrair_kpi_comando(message):
    chat_id = message.chat.id
    bot.send_message(chat_id, "📊 *Iniciando Extração de KPI!*\nO robô está varrendo a iMile para calcular as métricas. Isso leva alguns minutos...", parse_mode="Markdown")
    try:
        caminho_python = sys.executable
        caminho_script = "c:/bots/kpi_mensal.py"
        subprocess.run([caminho_python, caminho_script], check=True)
        bot.send_message(chat_id, "✅ *KPI Atualizado com Sucesso!*\nOs dados já estão disponíveis no seu Dashboard no site.", parse_mode="Markdown")
    except Exception as e:
        bot.send_message(chat_id, f"❌ Ocorreu um erro ao extrair o KPI: {e}")

@bot.message_handler(commands=['perdas'])
def command_perdas(message):
    bot.send_message(message.chat.id, "🔍 A iniciar a extração diária. A descarregar novos inventários e gerar tabelas...")
    try:
        user_jml = os.getenv("IMILE_JML_USER")
        user_itr = os.getenv("IMILE_ITR_USER")
        pass_geral = os.getenv("IMILE_PASS")
        
        if not user_jml or not user_itr or not pass_geral:
            bot.send_message(message.chat.id, "⚠️ Credenciais de JML ou ITR ausentes no .env.")
            return

        msg_perdas, img_itr, img_jml = extrair_relatorio_diario_completo(user_jml, pass_geral, user_itr, pass_geral)
        
        if img_itr and os.path.exists(img_itr):
            with open(img_itr, 'rb') as f_itr:
                bot.send_photo(message.chat.id, f_itr)
        if img_jml and os.path.exists(img_jml):
            with open(img_jml, 'rb') as f_jml:
                bot.send_photo(message.chat.id, f_jml)
                
        bot.send_message(message.chat.id, msg_perdas)
    except Exception as e:
        bot.send_message(message.chat.id, f"❌ Ocorreu um erro na extração completa: {e}")

@bot.message_handler(commands=['vencimento'])
def command_vencimento(message):
    bot.send_message(message.chat.id, "📊 Gerando as tabelas de latência consolidadas. Isso pode levar alguns instantes...")
    try:
        from gerar_vencimentos import gerar_imagens_vencimentos
        imagens, msg = gerar_imagens_vencimentos()
        if imagens:
            for img in imagens:
                if os.path.exists(img):
                    with open(img, 'rb') as foto:
                        bot.send_photo(message.chat.id, foto)
            bot.send_message(message.chat.id, "✅ Tabelas geradas com sucesso!")
        else:
            bot.send_message(message.chat.id, f"❌ Não foi possível gerar as tabelas: {msg}")
    except Exception as e:
        bot.send_message(message.chat.id, f"❌ Ocorreu um erro ao gerar as tabelas: {e}")

@bot.message_handler(commands=['vencimentos_whatsapp', 'teste_wpp'])
def command_vencimentos_whatsapp(message):
    bot.reply_to(message, "🚀 Iniciando disparo de Vencimentos Shopee e Aging iMile para o WhatsApp...")
    threading.Thread(target=rotina_automatica_vencimentos_shopee, daemon=True).start()

    #sla 
@bot.message_handler(commands=['bd_manha'])
def command_bd_manha(message):
    bot.send_message(message.chat.id, "🌅 Iniciando a atualização do BD Matinal para ITR e JML. Isso levará alguns minutos...")
    user_jml = os.getenv("IMILE_JML_USER")
    user_itr = os.getenv("IMILE_ITR_USER")
    pw = os.getenv("IMILE_PASS")

    if atualizar_bd_manha(user_itr, pw, "ITR"):
        bot.send_message(message.chat.id, "✅ BD de ITR atualizado com sucesso!")
    else:
        bot.send_message(message.chat.id, "❌ Falha ao atualizar BD de ITR.")

    if atualizar_bd_manha(user_jml, pw, "JML"):
        bot.send_message(message.chat.id, "✅ BD de JML atualizado com sucesso!")
    else:
        bot.send_message(message.chat.id, "❌ Falha ao atualizar BD de JML.")
    bot.send_message(message.chat.id, "🎉 Processo de BD Matinal finalizado!")

@bot.message_handler(commands=['ctg'])
def command_sla_ctg(message):
    user = os.getenv("IMILE_CTG_USER")
    pw = os.getenv("IMILE_PASS")
    bot.send_message(message.chat.id, "⚠️ O fluxo do SLA CTG precisa de lista de cidades (LOC/INT) configuradas no bot.")

@bot.message_handler(commands=['jml'])
def command_sla_jml(message):
    user = os.getenv("IMILE_JML_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_sla("JML", user, pw, message.chat.id)

@bot.message_handler(commands=['itr'])
def command_sla_itr(message):
    user = os.getenv("IMILE_ITR_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_sla("ITR", user, pw, message.chat.id)

@bot.message_handler(commands=['arrival_jml'])
def command_arrival_jml(message):
    user = os.getenv("IMILE_JML_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_arrival("JML", user, pw, message.chat.id)

@bot.message_handler(commands=['arrival_itr'])
def command_arrival_itr(message):
    user = os.getenv("IMILE_ITR_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_arrival("ITR", user, pw, message.chat.id)

@bot.message_handler(commands=['arrival_snb'])
def command_arrival_snb(message):
    user = os.getenv("IMILE_SNB_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_arrival("SNB", user, pw, message.chat.id)

# ----------------- COMANDOS DE ACAREAÇÕES MANUAIS -----------------
@bot.message_handler(commands=['acareactg'])
def command_acarea_ctg(message):
    user = os.getenv("IMILE_CTG_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("CTG", user, pw, message.chat.id)

@bot.message_handler(commands=['acareajml'])
def command_acarea_jml(message):
    user = os.getenv("IMILE_JML_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("JML", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaitr'])
def command_acarea_itr(message):
    user = os.getenv("IMILE_ITR_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("ITR", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaatualjml'])
def command_acarea_atual_jml(message):
    user = os.getenv("IMILE_JML_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao_incremental("JML", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaatualbim'])
def command_acarea_atual_bim(message):
    user = os.getenv("IMILE_BIM_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao_incremental("BIM", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaatualitr'])
def command_acarea_atual_itr(message):
    user = os.getenv("IMILE_ITR_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao_incremental("ITR", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaatualsnb'])
def command_acarea_atual_snb(message):
    user = os.getenv("IMILE_SNB_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao_incremental("SNB", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaatualctp'])
def command_acarea_atual_ctp(message):
    user = os.getenv("IMILE_CTP_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao_incremental("CTP", user, pw, message.chat.id)

@bot.message_handler(commands=['acareactp'])
def command_acarea_ctp(message):
    user = os.getenv("IMILE_CTP_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("CTP", user, pw, message.chat.id)

@bot.message_handler(commands=['acareagvr'])
def command_acarea_gvr(message):
    user = os.getenv("IMILE_GVR_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("GVR", user, pw, message.chat.id)

@bot.message_handler(commands=['acareagnh'])
def command_acarea_gnh(message):
    user = os.getenv("IMILE_GNH_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("GNH", user, pw, message.chat.id)

@bot.message_handler(commands=['acareamnt'])
def command_acarea_mnt(message):
    user = os.getenv("IMILE_MNT_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("MNT", user, pw, message.chat.id)

@bot.message_handler(commands=['acareactp'])
def command_acarea_ctp(message):
    user = os.getenv("IMILE_CTP_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("CTP", user, pw, message.chat.id)

@bot.message_handler(commands=['acareaqhg'])
def command_acarea_qhg(message):
    user = os.getenv("IMILE_QHG_USER")
    pw = os.getenv("IMILE_PASS")
    executar_fluxo_acareacao("QHG", user, pw, message.chat.id)

@bot.message_handler(commands=['acarea'])
def acarea_todas(message):
    chat_id = message.chat.id
    bot.send_message(chat_id, "🚀 *A iniciar varredura geral (MODO TURBO)!*\nO robô vai extrair as acareações de *TODAS* as bases a rodar de 2 em 2...", parse_mode="Markdown")

    bases_para_rodar = BASES_ACAREACOES

    resumos = {}

    def processar_base_manual(sigla, usuario, senha):
        if not usuario or not senha:
            bot.send_message(chat_id, f"⚠️ Credenciais da base {sigla} ausentes no .env. A saltar...")
            return sigla, None
        bot.send_message(chat_id, f"⏳ *A iniciar base: {sigla} (Login: {usuario})*...", parse_mode="Markdown")
        try:
            import importlib, acareacoes
            importlib.reload(acareacoes)
            caminho_file = acareacoes.rodar_automacao_acareacao(sigla, usuario, senha, bot, chat_id)
            return sigla, caminho_file
        except Exception as e:
            bot.send_message(chat_id, f"❌ Erro ao processar a base {sigla}: {e}")
            return sigla, None

    with ThreadPoolExecutor(max_workers=2) as executor:
        futuros = [executor.submit(processar_base_manual, b[0], b[1], b[2]) for b in bases_para_rodar]
        for futuro in as_completed(futuros):
            sigla, caminho_file = futuro.result()
            if caminho_file:
                total, urgentes = calcular_resumo_base(caminho_file)
                resumos[sigla] = {"total": total, "urgentes": urgentes}
            else:
                resumos[sigla] = {"total": 0, "urgentes": 0}

    msg_analistas = "📊 *CONSOLIDADO DE ACAREAÇÕES POR BASE* 📊\n━━━━━━━━━━━━━━━━━━━━━━\nOlá equipa, segue o balanço pendente:\n\n"
    total_rede = 0
    for sigla in [b[0] for b in bases_para_rodar]:
        if sigla in resumos:
            tot = resumos[sigla]["total"]
            urg = resumos[sigla]["urgentes"]
            total_rede += tot
            txt_urg = f"_(🚨 {urg} CRÍTICOS < 5H)_" if urg > 0 else "_(✅ Sem urgências)_"
            msg_analistas += f"🏢 *{sigla}:* {tot} pacote(s) {txt_urg}\n"
    msg_analistas += f"━━━━━━━━━━━━━━━━━━━━━━\n📦 *TOTAL DA REDE:* {total_rede} acareações pendentes."
    bot.send_message(chat_id, msg_analistas, parse_mode="Markdown")

#AT SHOPEE
last_photo_by_chat = {}

@bot.message_handler(content_types=['photo'])
def handle_photo_shopee(message):
    chat_id = message.chat.id
    caption = message.caption or ""
    
    last_photo_by_chat[chat_id] = {
        'message': message,
        'time': time.time()
    }
    
    if re.search(r'\bat\b', caption, re.IGNORECASE):
        processar_foto_at(message)
        last_photo_by_chat.pop(chat_id, None)

@bot.message_handler(func=lambda msg: msg.text and re.search(r'\bat\b', msg.text, re.IGNORECASE))
def handle_text_reply_at(message):
    chat_id = message.chat.id
    
    if message.reply_to_message and message.reply_to_message.content_type == 'photo':
        processar_foto_at(message.reply_to_message, message)
        return
        
    last_photo_info = last_photo_by_chat.get(chat_id)
    if last_photo_info and (time.time() - last_photo_info['time']) < 120:
        processar_foto_at(last_photo_info['message'], message)
        last_photo_by_chat.pop(chat_id, None)

def processar_foto_at(foto_msg, chat_msg=None):
    target_msg = chat_msg if chat_msg else foto_msg
    bot.reply_to(target_msg, "🔍 Processando foto para gerar AT Shopee...")
    try:
        file_info = bot.get_file(foto_msg.photo[-1].file_id)
        downloaded_file = bot.download_file(file_info.file_path)
        
        file_path = f"temp_{foto_msg.photo[-1].file_id}.jpg"
        with open(file_path, 'wb') as new_file:
            new_file.write(downloaded_file)
            
        codigo = extrair_codigo_barras(file_path)
        if os.path.exists(file_path):
            os.remove(file_path)
        
        if not codigo:
            bot.reply_to(target_msg, "⚠️ Não foi possível ler o código de barras (BR...S). Mande uma msg para mim no telegram e eu mesmo faço o tratamento manual!")
            return
            
        bot.reply_to(target_msg, f"📦 Código lido: `{codigo}`. Acessando SPX...")
        sucesso, msg_retorno = gerar_at_shopee(codigo)
        
        bot.reply_to(target_msg, msg_retorno, parse_mode="Markdown")
        
    except Exception as e:
        bot.reply_to(target_msg, f"❌ Erro ao processar a imagem: {e}")

#despertadores

def rotina_automatica_acareacoes():
    bot.send_message(CHAT_ID_ALVO, "⏰ *HORÁRIO ATINGIDO! Iniciando varredura automática (Modo Turbo)*", parse_mode="Markdown")
    
    bases_para_rodar = BASES_ACAREACOES

    resumos = {}
    def processar_base_auto(sigla, usuario, senha):
        if not usuario or not senha: return sigla, None
        bot.send_message(CHAT_ID_ALVO, f"⏳ *Iniciando base: {sigla} (Login: {usuario})*...", parse_mode="Markdown")
        try:
            caminho_file = rodar_automacao_acareacao(sigla, usuario, senha, bot, CHAT_ID_ALVO)
            return sigla, caminho_file
        except:
            return sigla, None

    with ThreadPoolExecutor(max_workers=2) as executor:
        futuros = [executor.submit(processar_base_auto, b[0], b[1], b[2]) for b in bases_para_rodar]
        for futuro in as_completed(futuros):
            sigla, caminho_file = futuro.result()
            if caminho_file:
                total, urgentes = calcular_resumo_base(caminho_file)
                resumos[sigla] = {"total": total, "urgentes": urgentes}
            else:
                resumos[sigla] = {"total": 0, "urgentes": 0}

    msg_analistas = "📊 *CONSOLIDADO (AUTOMÁTICO)* 📊\n━━━━━━━━━━━━━━━━━━━━━━\nBalanço pendente:\n\n"
    total_rede = 0
    for sigla in [b[0] for b in bases_para_rodar]:
        if sigla in resumos:
            tot = resumos[sigla]["total"]
            urg = resumos[sigla]["urgentes"]
            total_rede += tot
            txt_urg = f"_(🚨 {urg} CRÍTICOS < 5H)_" if urg > 0 else "_(✅ Sem urgências)_"
            msg_analistas += f"🏢 *{sigla}:* {tot} pacote(s) {txt_urg}\n"
    msg_analistas += f"━━━━━━━━━━━━━━━━━━━━━━\n📦 *TOTAL DA REDE:* {total_rede} acareações."
    bot.send_message(CHAT_ID_ALVO, msg_analistas, parse_mode="Markdown")

def rotina_automatica_sla():
    bot.send_message(CHAT_ID_ALVO, "⏰ *HORÁRIO ATINGIDO! Extração de SLA (Latência)...*", parse_mode="Markdown")
    
    bases_sla = BASES_SLA

    def processar_sla_auto(sigla, usuario, senha):
        if not usuario or not senha: return
        try: executar_fluxo_sla(sigla, usuario, senha, CHAT_ID_ALVO)
        except Exception as e: bot.send_message(CHAT_ID_ALVO, f"❌ Erro SLA {sigla}: {e}")
            
    def processar_arrival_auto(sigla, usuario, senha):
        if not usuario or not senha: return
        try: executar_fluxo_arrival(sigla, usuario, senha, CHAT_ID_ALVO)
        except Exception as e: bot.send_message(CHAT_ID_ALVO, f"❌ Erro Arrival {sigla}: {e}")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futuros = [executor.submit(processar_sla_auto, b[0], b[1], b[2]) for b in bases_sla]
        futuros_arrival = [executor.submit(processar_arrival_auto, b[0], b[1], b[2]) for b in bases_sla]
        for futuro in as_completed(futuros + futuros_arrival): pass
        
    try:
        resultado_shopee = executar_rotina_shopee_do_bot("consulta")
        if resultado_shopee and 'mensagem' in resultado_shopee:
            bot.send_message(CHAT_ID_ALVO, resultado_shopee['mensagem'], parse_mode="Markdown")
    except Exception as e:
        bot.send_message(CHAT_ID_ALVO, f"❌ Erro na consulta automática da Shopee: {e}")

_latencia_lock = threading.Lock()

def rotina_automatica_atualizar_latencia_20m():
    if not _latencia_lock.acquire(blocking=False):
        print("⏳ Atualização de latência anterior ainda em andamento; pulando ciclo de 15m.")
        return

    def _run():
        try:
            import importlib
            import imile_utils
            import atualizar_latencia_imile
            importlib.reload(imile_utils)
            importlib.reload(atualizar_latencia_imile)
            atualizar_latencia_imile.main()
        except Exception as e:
            bot.send_message(CHAT_ID_ALVO, f"❌ Erro na atualização de latência (15m): {e}")
        finally:
            _latencia_lock.release()

    threading.Thread(target=_run, daemon=True).start()

def rotina_automatica_vencimentos_shopee():
    import requests
    bot.send_message(CHAT_ID_ALVO, "⏰ *HORÁRIO ATINGIDO! Iniciando Vencimentos Shopee e Aging iMile (Enviando para WhatsApp)...*", parse_mode="Markdown")
    
    from config import CHAT_ID_GP_JML, CHAT_ID_GP_SNB
    
    def send_to_whatsapp(chat_id, img_path, caption=""):
        try:
            abs_path = os.path.abspath(img_path)
            requests.post('http://localhost:3001/send_image', json={
                "chatId": chat_id,
                "imagePath": abs_path,
                "caption": caption
            })
        except Exception as e:
            bot.send_message(CHAT_ID_ALVO, f"❌ Erro na API do WhatsApp: {e}")

    def send_text_to_whatsapp(chat_id, text):
        try:
            requests.post('http://localhost:3001/send_message', json={
                "chatId": chat_id,
                "message": text
            })
        except Exception as e:
            bot.send_message(CHAT_ID_ALVO, f"❌ Erro na API do WhatsApp: {e}")

    # 1. Aging iMile
    try:
        from gerar_vencimentos import gerar_imagens_vencimentos
        imagens_aging, msg_aging = gerar_imagens_vencimentos()
        if imagens_aging:
            for img in imagens_aging:
                if not os.path.exists(img): continue
                
                chat_destino = CHAT_ID_GP_JML
                if "ITR" in img or "Santa_Barbara" in img:
                    chat_destino = CHAT_ID_GP_SNB
                
                send_to_whatsapp(chat_destino, img)
    except Exception as e:
        bot.send_message(CHAT_ID_ALVO, f"❌ Erro na rotina automática de aging (WhatsApp): {e}")

    # 2. Shopee
    try:
        caminho_forward = baixar_planilha_shopee()
        if caminho_forward and os.path.exists(caminho_forward):
            mapa_ceps = carregar_dicionario_ceps("base_ceps.xlsx")
            mensagens_shopee, imagens_shopee = gerar_relatorio_shopee(caminho_forward, mapa_ceps)
            
            for i, img in enumerate(imagens_shopee):
                if not os.path.exists(img): continue
                
                chat_destino = CHAT_ID_GP_JML
                if "Barao_SB_Catas" in img:
                    chat_destino = CHAT_ID_GP_SNB
                
                caption = mensagens_shopee[i] if i < len(mensagens_shopee) else ""
                send_to_whatsapp(chat_destino, img, caption)
            
            if len(mensagens_shopee) > len(imagens_shopee):
                for aviso in mensagens_shopee[len(imagens_shopee):]:
                    send_text_to_whatsapp(CHAT_ID_GP_JML, aviso)
    except Exception as e:
        bot.send_message(CHAT_ID_ALVO, f"❌ Erro na rotina automática da shopee (WhatsApp): {e}")

_suporte_horario_lock = threading.Lock()


def rotina_automatica_suporte_horario(chat_aviso=None, usar_local=False, canal="whatsapp"):
    if not _suporte_horario_lock.acquire(blocking=False):
        if chat_aviso:
            bot.send_message(chat_aviso, "⏳ Já existe uma rodada de suporte (Aging/Em Rota + Termômetro) em andamento.")
        return

    def _run():
        try:
            import importlib
            import config as cfg_mod
            import gerar_vencimentos
            import termometro_operacao
            import shopee_expedicao
            import rotina_horaria_suporte
            importlib.reload(cfg_mod)
            importlib.reload(gerar_vencimentos)
            importlib.reload(termometro_operacao)
            importlib.reload(shopee_expedicao)
            importlib.reload(rotina_horaria_suporte)
            ok, resumo = rotina_horaria_suporte.executar_envio_horario_suporte(
                usar_shopee_local=usar_local,
                canal=canal,
                chat_id_telegram=chat_aviso or CHAT_ID_ALVO,
            )
            if chat_aviso or not ok:
                bot.send_message(chat_aviso or CHAT_ID_ALVO, resumo)
        except Exception as e:
            bot.send_message(chat_aviso or CHAT_ID_ALVO, f"❌ Erro na rotina horária de suporte: {e}")
        finally:
            _suporte_horario_lock.release()

    threading.Thread(target=_run, daemon=True).start()


@bot.message_handler(commands=['suporte_agora'])
def command_suporte_agora(message):
    bot.reply_to(message, "🚀 Gerando e enviando Aging iMile + Shopee + Termômetro aqui no Telegram...")
    rotina_automatica_suporte_horario(chat_aviso=message.chat.id, usar_local=True, canal="telegram")


@bot.message_handler(commands=['suporte_local'])
def command_suporte_local(message):
    bot.reply_to(message, "⚡ Gerando e enviando Aging iMile + Shopee + Termômetro (planilhas locais) aqui no Telegram...")
    rotina_automatica_suporte_horario(chat_aviso=message.chat.id, usar_local=True, canal="telegram")


@bot.message_handler(commands=['suporte_wpp'])
def command_suporte_wpp(message):
    bot.reply_to(message, "📲 Disparando Aging iMile + Shopee + Termômetro no WhatsApp...")
    rotina_automatica_suporte_horario(chat_aviso=message.chat.id, usar_local=True, canal="whatsapp")


def relogio_do_bot():
    while True:
        schedule.run_pending()
        time.sleep(10)

# Configurando os horários fixos (DESATIVADOS para manter o bot focado em Acareações e Aprovação de Fotos)
#schedule.every().day.at("08:00").do(rotina_automatica_acareacoes)
#schedule.every().day.at("10:00").do(rotina_automatica_acareacoes)
#schedule.every().day.at("12:00").do(rotina_automatica_acareacoes)
#schedule.every().day.at("14:00").do(rotina_automatica_acareacoes)
#schedule.every().day.at("16:00").do(rotina_automatica_acareacoes)
#schedule.every().day.at("18:00").do(rotina_automatica_acareacoes)
#schedule.every().day.at("20:00").do(rotina_automatica_acareacoes)

#schedule.every().day.at("12:00").do(rotina_automatica_sla)
#schedule.every().day.at("15:00").do(rotina_automatica_sla)
#schedule.every().day.at("18:00").do(rotina_automatica_sla)
#schedule.every().day.at("21:00").do(rotina_automatica_sla)

#horarios_vencimentos = ["12:00", "13:30", "15:00", "16:30", "18:00", "19:30", "21:00"]
#for hr in horarios_vencimentos:
#    schedule.every().day.at(hr).do(rotina_automatica_vencimentos_shopee)

schedule.every(15).minutes.do(rotina_automatica_atualizar_latencia_20m)

from config import HORARIOS_SUPORTE_WHATSAPP
for _hr_sup in HORARIOS_SUPORTE_WHATSAPP:
    schedule.every().day.at(_hr_sup).do(rotina_automatica_suporte_horario)


# ==============================================================
# INICIALIZAÇÃO (SEMPRE AQUI NO FINAL)
# ==============================================================
threading.Thread(target=relogio_do_bot, daemon=True).start()
print(f"⏰ Atualizador de latência (15m) + Envio horário de suporte WhatsApp ({HORARIOS_SUPORTE_WHATSAPP[0]} às {HORARIOS_SUPORTE_WHATSAPP[-1]}) ativados.")
print("🤖 Bot iniciado e aguardando comandos manuais e validações...")

try:
    bot.remove_webhook()
    print("✅ Webhook removido com sucesso (se existia).")
except Exception as e:
    print(f"⚠️ Erro ao remover webhook: {e}")

bot.infinity_polling(allowed_updates=telebot.util.update_types)