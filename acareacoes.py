import os
import sys
import io
import json
import html
import hashlib
import time
import urllib.parse
from datetime import datetime, timedelta
import pandas as pd
import re
import requests
from dotenv import load_dotenv

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from imile_utils import login_imile, sessao_imile
from google_utils import get_gspread_client

load_dotenv()

NOME_PLANILHA = os.getenv("NOME_PLANILHA", "acareaBase")
PASTA_PROVAS_ACAREACAO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "acareacao_provas")

SUBTIPOS_IGNORADOS = {
    "tt bra prioridades",
    "tt bra inquiry - prioritys",
    "tt bra inquiry - priorities",
}


def eh_subtipo_ignorado(valor) -> bool:
    texto = re.sub(r"\s+", " ", str(valor or "").strip().lower())
    if not texto:
        return False
    if texto in SUBTIPOS_IGNORADOS:
        return True
    return bool(re.search(r"tt\s*bra\s*(prioridades|inquiry\s*[-–—]?\s*priorit)", texto, re.IGNORECASE))


VALORES_RESPOSTA_VAZIA = {"", "-", "--", "—", "–", "n/a", "none", "null", "nan"}


def eh_ticket_ja_respondido(conteudo_resposta) -> bool:
    """
    Retorna True quando a coluna 'Latest Reply Content' / 'Conteúdo da Resposta Última'
    já tem conteúdo (resposta enviada ou 'TikTok proactively closed the ticket').
    Retorna False quando está vazia, apenas com '-' ou contém apenas atualização
    do ticket ('TikTok Update content'), indicando que ainda precisa responder.
    """
    texto = re.sub(r"\s+", " ", str(conteudo_resposta or "").strip())
    texto_lower = texto.lower()
    if texto_lower in VALORES_RESPOSTA_VAZIA:
        return False
    if "tiktok update content" in texto_lower:
        return False
    return True


def normalizar_codigo(codigo):
    return str(codigo or "").strip().replace(" ", "")


def calcular_prazo_48h_uteis(data_criacao_texto, prazo_fallback="N/A"):
    """
    Calcula o prazo de fechamento como +48h em dias úteis (segunda a sexta)
    a partir da Data de Criação ('Create Time' / 'Criar Tempo').
    Exemplos:
      - Segunda 10:30  -> Quarta 10:30
      - Quinta 14:00   -> Segunda 14:00 (pula sábado e domingo)
      - Sexta 09:15    -> Terça 09:15 (pula sábado e domingo)
      - Sábado/Domingo -> conta 48h úteis a partir de segunda 00:00 (Terça 23:59:59)
    Retorna string no formato 'YYYY-MM-DD HH:MM:SS' (compatível com o Portal e WhatsApp).
    """
    texto = str(data_criacao_texto or "").strip()
    if not texto or texto.lower() in {"nan", "none", "n/a", "-"}:
        return str(prazo_fallback or "N/A").strip() or "N/A"

    dt = None
    formatos = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
    )
    for fmt in formatos:
        try:
            dt = datetime.strptime(texto[:19] if len(fmt) > 16 else texto[:16], fmt)
            break
        except Exception:
            continue

    if dt is None:
        return str(prazo_fallback or "N/A").strip() or "N/A"

    # Se criado no fim de semana (5=sábado, 6=domingo), começa a contar na segunda 00:00 -> 48h úteis = terça 23:59:59
    if dt.weekday() >= 5:
        dias_ate_segunda = 7 - dt.weekday()
        segunda_inicio = (dt + timedelta(days=dias_ate_segunda)).replace(hour=0, minute=0, second=0, microsecond=0)
        prazo_dt = segunda_inicio + timedelta(days=2) - timedelta(seconds=1)
        return prazo_dt.strftime("%Y-%m-%d %H:%M:%S")

    # Criado de segunda a sexta: avança 2 dias úteis (48h úteis) preservando o horário
    dias_uteis_restantes = 2
    prazo_dt = dt
    while dias_uteis_restantes > 0:
        prazo_dt += timedelta(days=1)
        if prazo_dt.weekday() < 5:
            dias_uteis_restantes -= 1

    return prazo_dt.strftime("%Y-%m-%d %H:%M:%S")


def formatar_prazo_acareacao(prazo_planilha):
    prazo_texto = str(prazo_planilha or "").strip()
    if not prazo_texto or prazo_texto.lower() in ['nan', 'none', 'n/a']:
        amanha = datetime.now() + timedelta(days=1)
        return amanha.strftime("%d/%m/%Y") + " 14:00"

    try:
        try:
            prazo_dt = datetime.strptime(prazo_texto, "%Y-%m-%d %H:%M:%S")
        except Exception:
            prazo_dt = datetime.strptime(prazo_texto[:16], "%Y-%m-%d %H:%M")

        prazo_ajustado = prazo_dt - timedelta(hours=2)
        hora = prazo_ajustado.hour

        if hora >= 16 or hora < 6:
            return prazo_ajustado.strftime("%d/%m/%Y") + " 14:00"
        return prazo_ajustado.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return datetime.now().strftime("%d/%m/%Y") + " 14:00"


def gerar_texto_whatsapp_acareacao(row, sigla_base, lim_prod=None, lim_end=None):
    awb = str(row.get('AWB', '')).strip()
    num_ref = str(row.get('Número de Referência', '')).strip()
    ref_texto = num_ref if (num_ref and num_ref.lower() not in ['nan', 'none', 'n/a', '-']) else "N/A"
    prazo_texto = formatar_prazo_acareacao(row.get('Prazo do Processo', ''))
    produto_bruto = str(row.get('Produto', 'N/A')).strip()
    telefone = str(row.get('Telefone', 'N/A')).strip()
    valor = str(row.get('Valor', '0.00')).strip()
    endereco_bruto = str(row.get('Endereco', 'N/A')).strip()
    url_site = os.getenv("URL_SITE", "https://imileacarea.streamlit.app")

    prod = (produto_bruto[:lim_prod] + "...") if (lim_prod and len(produto_bruto) > lim_prod) else produto_bruto
    end = (endereco_bruto[:lim_end] + "...") if (lim_end and len(endereco_bruto) > lim_end) else endereco_bruto
    return f"""🚨 *Acareação iMile Pendente* 🚨

📦 *Código:* {awb}
📄 *Nº de Referência:* {ref_texto}
🏷️ *Produto:* {prod}
💰 *Valor:* R$ {valor}
📞 *Telefone:* {telefone}
📍 *Endereço:* {end}

⏰ *FINALIZAR ATÉ:* {prazo_texto}

*Como responder esta acareação:*
Acesse o portal do motorista pelo link abaixo e envie o seu comprovante (print ou foto do protocolo):
🌐 *Link do Portal:* {url_site}/?base={sigla_base}

*Regras para o Comprovante:*
1️⃣ *Print do WhatsApp:* A conversa com o cliente deve confirmar o recebimento (com código do pedido, nome e telefone). O contato NÃO pode estar salvo na sua agenda e o número deve ser o mesmo do sistema (No formato +55 xx xxxx-xxxx).
2️⃣ *Protocolo Escrito:* Preencha todos os dados corretamente (pegue impresso na base). O cabeçalho NÃO pode ser preenchido pelo cliente. É obrigatória uma foto da folha do protocolo e outra da folha com a fachada atrás.

⚠️ *ATENÇÃO:* Caso não seja respondido no prazo e da forma correta, o pacote será dado como extraviado em seu nome + MULTA de R$100,00 por baixa indevida. O valor será descontado!"""


def gerar_url_whatsapp_acareacao(row, sigla_base):
    def _montar_url(lim_prod, lim_end):
        texto_gerado = gerar_texto_whatsapp_acareacao(row, sigla_base, lim_prod=lim_prod, lim_end=lim_end)
        return f"https://wa.me/?text={urllib.parse.quote(texto_gerado, safe='*:/(),.-_~')}"

    lim_prod, lim_end = 100, 140
    url = _montar_url(lim_prod, lim_end)
    while len(url) > 2000 and (lim_prod > 20 or lim_end > 30):
        lim_prod = max(20, lim_prod - 15)
        lim_end = max(30, lim_end - 20)
        url = _montar_url(lim_prod, lim_end)
    return url


def _limpar_provas_antigas(dias=14):
    try:
        if not os.path.isdir(PASTA_PROVAS_ACAREACAO):
            return
        limite = time.time() - (dias * 86400)
        for nome in os.listdir(PASTA_PROVAS_ACAREACAO):
            caminho = os.path.join(PASTA_PROVAS_ACAREACAO, nome)
            try:
                if os.path.isfile(caminho) and os.path.getmtime(caminho) < limite:
                    os.remove(caminho)
            except Exception:
                pass
    except Exception:
        pass


def salvar_pacote_whatsapp_acareacao(row, sigla_base, fotos=None):
    """Salva em disco as fotos da baixa + texto padrão para o botão do Telegram disparar no WhatsApp."""
    awb = normalizar_codigo(row.get('AWB', ''))
    if not awb:
        return None
    os.makedirs(PASTA_PROVAS_ACAREACAO, exist_ok=True)
    _limpar_provas_antigas()

    mot_completo = str(row.get('Motorista', 'MOTORISTA')).strip()
    nome_limpo = re.sub(r'\(.*?\)', '', mot_completo).split('-')[0].strip()
    primeiro_nome = (nome_limpo.split(' ')[0].strip().upper() if nome_limpo else "") or "MOTORISTA"
    if primeiro_nome == "-":
        primeiro_nome = "MOTORISTA"

    fotos_salvas = []
    for idx, foto in enumerate(fotos or [], start=1):
        img_bytes = foto.get("bytes")
        if not img_bytes:
            continue
        tipo = foto.get("tipo", "Comprovante")
        filename = os.path.basename(foto.get("filename") or f"{awb}_prova_{idx}.png")
        filename_seguro = re.sub(r'[^A-Za-z0-9._-]', '_', filename)
        caminho_img = os.path.join(PASTA_PROVAS_ACAREACAO, filename_seguro)
        with open(caminho_img, "wb") as f_img:
            f_img.write(img_bytes)
        emoji = "✍️" if tipo == "Assinatura" else "📸"
        fotos_salvas.append({
            "tipo": tipo,
            "path": caminho_img,
            "caption": f"{emoji} {tipo} — {awb}",
        })

    payload = {
        "awb": awb,
        "base": sigla_base,
        "motorista": primeiro_nome,
        "motorista_completo": (nome_limpo or primeiro_nome).upper(),
        "texto_whatsapp": gerar_texto_whatsapp_acareacao(row, sigla_base),
        "fotos": fotos_salvas,
    }
    caminho_json = os.path.join(PASTA_PROVAS_ACAREACAO, f"{awb}.json")
    with open(caminho_json, "w", encoding="utf-8") as f_json:
        json.dump(payload, f_json, ensure_ascii=False, indent=2)
    return caminho_json


def salvar_lote_whatsapp_acareacao(sigla_base, awbs):
    awbs_limpos = [normalizar_codigo(a) for a in (awbs or []) if normalizar_codigo(a)]
    if not awbs_limpos:
        return None
    os.makedirs(PASTA_PROVAS_ACAREACAO, exist_ok=True)
    lote_id = f"{sigla_base}_{int(time.time())}"
    caminho_lote = os.path.join(PASTA_PROVAS_ACAREACAO, f"lote_{lote_id}.json")
    with open(caminho_lote, "w", encoding="utf-8") as f_lote:
        json.dump({"base": sigla_base, "awbs": awbs_limpos}, f_lote, ensure_ascii=False, indent=2)
    return lote_id


def extrair_caminhos_data_pic(data_pic):
    if not data_pic:
        return []
    return [p.strip() for p in str(data_pic).split(",") if p.strip()]


def classificar_foto_prova(url_ou_caminho):
    texto = str(url_ou_caminho or "").lower()
    if "/sign/" in texto or "sign_" in texto:
        return "Assinatura"
    if "/delivery/" in texto or "delivery_" in texto or "/pod/" in texto:
        return "Foto da Baixa"
    return "Comprovante"


def montar_legenda_acareacao_html(row, fotos=None):
    awb = str(row.get('AWB', '')).strip()
    num_ref = str(row.get('Número de Referência', '')).strip()
    ref_texto = num_ref if (num_ref and num_ref.lower() not in ['nan', 'none', 'n/a', '-']) else "N/A"
    mot_completo = str(row.get('Motorista', 'N/A')).strip()
    nome_limpo = re.sub(r'\(.*?\)', '', mot_completo).split('-')[0].strip() or mot_completo
    cliente = str(row.get('Nome', 'N/A')).strip()
    produto = str(row.get('Produto', 'N/A')).strip()
    if len(produto) > 120:
        produto = produto[:117] + "..."
    valor = str(row.get('Valor', '0.00')).strip()
    prazo = formatar_prazo_acareacao(row.get('Prazo do Processo', ''))

    linhas = [
        f"📦 <b>AWB:</b> <code>{html.escape(awb)}</code>",
        f"📄 <b>Ref:</b> <code>{html.escape(ref_texto)}</code>",
        f"👤 <b>Motorista:</b> {html.escape(nome_limpo)}",
        f"🙋 <b>Cliente:</b> {html.escape(cliente)}",
        f"🏷️ <b>Produto:</b> {html.escape(produto)}",
        f"💰 <b>Valor:</b> R$ {html.escape(valor)}",
        f"⏰ <b>Prazo:</b> {html.escape(prazo)}",
    ]

    if fotos:
        tipos_unicos = []
        for f in fotos:
            t = f.get("tipo", "Comprovante")
            if t not in tipos_unicos:
                tipos_unicos.append(t)
        linhas.append(f"📸 <b>Comprovantes:</b> {html.escape(' + '.join(tipos_unicos))}")

    legenda = "\n".join(linhas)
    if len(legenda) > 1000:
        legenda = legenda[:997] + "..."
    return legenda


def _extrair_chave_url_imagem(url):
    return str(url or "").split("?", 1)[0].strip()


def _baixar_bytes_imagem(url, page=None):
    if not url or not str(url).startswith("http"):
        return None
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200 and resp.content and len(resp.content) > 500:
            inicio = resp.content[:64].lstrip().lower()
            if not inicio.startswith(b"<html") and not inicio.startswith(b"<!doctype") and not inicio.startswith(b"<?xml"):
                return resp.content
    except Exception:
        pass
    if page is not None:
        try:
            resp = page.request.get(url, timeout=15000)
            if resp.ok:
                data = resp.body()
                if data and len(data) > 500:
                    inicio = data[:64].lstrip().lower()
                    if not inicio.startswith(b"<html") and not inicio.startswith(b"<!doctype") and not inicio.startswith(b"<?xml"):
                        return data
        except Exception:
            pass
    return None


def capturar_fotos_baixa(page, target_f, codigo):
    """
    Clica em '【View Proof】' (.viewPic) na tela de rastreamento da iMile,
    captura a assinatura e clica na seta direita (ImileIcon) para capturar a foto da baixa.
    Retorna lista de dicts: [{'tipo': ..., 'bytes': ..., 'filename': ...}]
    """
    fotos_baixadas = []
    if not page:
        return fotos_baixadas

    def _contextos():
        ctxs = []
        if target_f is not None:
            ctxs.append(target_f)
        ctxs.append(page)
        for fr in page.frames:
            if fr not in ctxs:
                ctxs.append(fr)
        return ctxs

    def _localizar_view_pic():
        melhor = None
        melhor_score = -1
        for ctx in _contextos():
            try:
                loc = ctx.locator(".viewPic")
                qtd = loc.count()
                for idx in range(qtd):
                    el = loc.nth(idx)
                    try:
                        if not el.is_visible(timeout=400):
                            continue
                    except Exception:
                        continue
                    data_pic = (el.get_attribute("data-pic") or "").strip()
                    dp_low = data_pic.lower()
                    score = 1
                    if "/delivery/" in dp_low:
                        score += 4
                    if "/sign/" in dp_low:
                        score += 3
                    if score > melhor_score:
                        melhor_score = score
                        melhor = (ctx, el, data_pic)
            except Exception:
                continue
        if melhor is not None:
            return melhor

        # Fallback por texto visível caso a classe mude
        for ctx in _contextos():
            try:
                el = ctx.locator(':text-matches("View Proof|Ver Comprovante", "i")').first
                if el.is_visible(timeout=500):
                    data_pic = (el.get_attribute("data-pic") or "").strip()
                    return (ctx, el, data_pic)
            except Exception:
                continue
        return None

    def _coletar_urls_modal(caminhos_esperados):
        nomes_esperados = [os.path.basename(c).lower() for c in caminhos_esperados if c]
        urls = []
        for ctx in _contextos():
            try:
                encontradas = ctx.evaluate(
                    """(nomesEsperados) => {
                        const out = [];
                        const imgs = Array.from(document.querySelectorAll('img[src]'));
                        for (const img of imgs) {
                            const src = (img.getAttribute('src') || img.src || '').trim();
                            if (!src || !src.startsWith('http')) continue;
                            const low = src.toLowerCase();
                            const matchNome = nomesEsperados.some(n => n && low.includes(n));
                            const matchStorage = low.includes('imile-storage') || low.includes('/re_driver/img/');
                            if (matchNome || matchStorage) {
                                const rect = img.getBoundingClientRect();
                                const visivel = rect.width > 20 && rect.height > 20;
                                out.push({ src, visivel });
                            }
                        }
                        return out;
                    }""",
                    nomes_esperados,
                )
                for item in (encontradas or []):
                    src = item.get("src", "")
                    if src:
                        urls.append((src, bool(item.get("visivel"))))
            except Exception:
                continue
        # Prioriza imagens visíveis primeiro, preservando ordem
        urls.sort(key=lambda x: (0 if x[1] else 1))
        return [u[0] for u in urls]

    def _clicar_seta_direita():
        for ctx in _contextos():
            try:
                # Seletor exato da seta direita do visualizador iMile (ImileIcon)
                setas = ctx.locator('svg:has(path[d^="M407.33"])')
                qtd = setas.count()
                for idx in range(qtd - 1, -1, -1):
                    seta = setas.nth(idx)
                    try:
                        if not seta.is_visible(timeout=300):
                            continue
                    except Exception:
                        continue
                    try:
                        seta.click(force=True, timeout=2000)
                        return True
                    except Exception:
                        try:
                            seta.locator("..").click(force=True, timeout=2000)
                            return True
                        except Exception:
                            pass
            except Exception:
                continue

        for ctx in _contextos():
            for sel in [
                '.ant-image-preview-switch-right',
                '[class*="preview-switch-right"]',
                '[class*="switch-right"]',
                '[class*="next-btn"]',
                '[aria-label*="next" i]',
                '[aria-label*="right" i]',
            ]:
                try:
                    btn = ctx.locator(sel).last
                    if btn.is_visible(timeout=400):
                        btn.click(force=True, timeout=2000)
                        return True
                except Exception:
                    continue

        try:
            page.keyboard.press("ArrowRight")
            return True
        except Exception:
            return False

    def _fechar_modal():
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(350)
        except Exception:
            pass

        # Se ainda houver imagem de comprovante visível no modal, tenta botão de fechar
        for ctx in _contextos():
            for sel in [
                '.ant-image-preview-close',
                '[class*="preview-close"]',
                '[class*="Modal-close"]',
                '[class*="modal-close"]',
                'button[aria-label*="close" i]',
                '[aria-label*="close" i]',
            ]:
                try:
                    btn = ctx.locator(sel).last
                    if btn.is_visible(timeout=300):
                        btn.click(force=True, timeout=1500)
                        page.wait_for_timeout(300)
                        return
                except Exception:
                    continue

        # Último recurso: clique fora (canto superior esquerdo) se o modal ainda estiver aberto
        try:
            ainda_aberto = _coletar_urls_modal([])
            if ainda_aberto:
                page.mouse.click(15, 15)
                page.wait_for_timeout(300)
        except Exception:
            pass

    try:
        encontrado = _localizar_view_pic()
        if not encontrado and target_f is not None:
            # Tenta clicar na aba de rastreamento caso .viewPic só renderize nela
            try:
                aba_track = target_f.get_by_role(
                    "tab",
                    name=re.compile(r"TRACK|TRAJECTORY|RASTRE|LOGIST", re.IGNORECASE),
                ).first
                if aba_track.is_visible(timeout=600):
                    aba_track.click(force=True)
                    page.wait_for_timeout(1000)
                    encontrado = _localizar_view_pic()
            except Exception:
                pass

        if not encontrado:
            return fotos_baixadas

        _, el_view_pic, data_pic = encontrado
        caminhos_esperados = extrair_caminhos_data_pic(data_pic)
        qtd_alvo = min(5, max(2, len(caminhos_esperados))) if caminhos_esperados else 2
        if len(caminhos_esperados) == 1:
            qtd_alvo = 1

        try:
            el_view_pic.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        el_view_pic.click(force=True, timeout=3000)

        urls_por_chave = {}
        # Aguarda primeira foto carregar no visualizador (até 4.5s)
        for _ in range(9):
            page.wait_for_timeout(500)
            for u in _coletar_urls_modal(caminhos_esperados):
                chave = _extrair_chave_url_imagem(u)
                if chave and chave not in urls_por_chave:
                    urls_por_chave[chave] = u
            if urls_por_chave:
                break

        # Avança na seta direita para pegar as demais fotos (ex: foto da baixa)
        tentativas_seta = 0
        while len(urls_por_chave) < qtd_alvo and tentativas_seta < qtd_alvo:
            tentativas_seta += 1
            antes = len(urls_por_chave)
            clicou = _clicar_seta_direita()
            if not clicou:
                break
            for _ in range(6):
                page.wait_for_timeout(450)
                for u in _coletar_urls_modal(caminhos_esperados):
                    chave = _extrair_chave_url_imagem(u)
                    if chave and chave not in urls_por_chave:
                        urls_por_chave[chave] = u
                if len(urls_por_chave) > antes:
                    break
            if len(urls_por_chave) == antes:
                break

        _fechar_modal()

        # Ordena: Assinatura primeiro, Foto da Baixa depois, demais em seguida
        ordem_tipo = {"Assinatura": 0, "Foto da Baixa": 1, "Comprovante": 2}
        lista_urls = list(urls_por_chave.values())
        lista_urls.sort(key=lambda u: ordem_tipo.get(classificar_foto_prova(u), 2))

        hashes_vistos = set()
        contagem_slug = {}
        for idx, url in enumerate(lista_urls, start=1):
            conteudo = _baixar_bytes_imagem(url, page=page)
            if conteudo:
                h_img = hashlib.md5(conteudo).hexdigest()
                if h_img in hashes_vistos:
                    continue
                hashes_vistos.add(h_img)
                tipo = classificar_foto_prova(url)
                ext = "jpg" if ".jpg" in url.lower() or ".jpeg" in url.lower() else "png"
                slug_base = "assinatura" if tipo == "Assinatura" else ("baixa" if tipo == "Foto da Baixa" else f"prova_{idx}")
                contagem_slug[slug_base] = contagem_slug.get(slug_base, 0) + 1
                sufixo = "" if contagem_slug[slug_base] == 1 else f"_{contagem_slug[slug_base]}"
                fotos_baixadas.append({
                    "tipo": tipo,
                    "bytes": conteudo,
                    "filename": f"{codigo}_{slug_base}{sufixo}.{ext}",
                })

        if fotos_baixadas:
            print(f"[Proof] {codigo}: {len(fotos_baixadas)} foto(s) capturada(s) ({', '.join(f['tipo'] for f in fotos_baixadas)})")
    except Exception as e:
        print(f"[Proof] Aviso ao capturar fotos de baixa para {codigo}: {e}")
        try:
            _fechar_modal()
        except Exception:
            pass

    return fotos_baixadas


def enviar_resumo_acareacoes_telegram(bot, chat_id, df_final, sigla, fotos_por_awb=None):
    if not bot or not chat_id or df_final is None or df_final.empty:
        return

    contagem_motoristas = df_final['Motorista'].value_counts()
    msg_resumo = f"🚚 *MOTORISTAS COM ACAREAÇÕES - {sigla}*\n\n"

    try:
        from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaPhoto
    except Exception:
        InlineKeyboardMarkup = None
        InlineKeyboardButton = None
        InputMediaPhoto = None

    for mot_completo, qtd in contagem_motoristas.items():
        nome_limpo = re.sub(r'\(.*?\)', '', str(mot_completo)).strip()
        nome_limpo = nome_limpo.split('-')[0].strip()
        primeiro_nome = nome_limpo.split(' ')[0].strip().upper() or "MOTORISTA"
        if primeiro_nome == "-":
            primeiro_nome = "MOTORISTA"

        msg_resumo += f"👤 {primeiro_nome}: {qtd} pacote(s)\n"

    fotos_mapa = fotos_por_awb or {}
    awbs_salvos = []
    for _, r_pac in df_final.iterrows():
        awb_norm = normalizar_codigo(r_pac.get('AWB', ''))
        if awb_norm:
            try:
                salvar_pacote_whatsapp_acareacao(r_pac, sigla, fotos=fotos_mapa.get(awb_norm) or [])
                awbs_salvos.append(awb_norm)
            except Exception as e_save:
                print(f"[{sigla}] Aviso ao salvar pacote WhatsApp de {awb_norm}: {e_save}")

    markup_resumo = None
    if len(awbs_salvos) >= 2 and InlineKeyboardMarkup is not None and InlineKeyboardButton is not None:
        try:
            lote_id = salvar_lote_whatsapp_acareacao(sigla, awbs_salvos)
            if lote_id:
                markup_resumo = InlineKeyboardMarkup(row_width=1)
                markup_resumo.add(
                    InlineKeyboardButton(
                        text=f"📤 Enviar TODAS ({len(awbs_salvos)}) p/ meu Whats (Fotos + Msg)",
                        callback_data=f"wpp_lote|{lote_id}"
                    )
                )
        except Exception as e_lote:
            print(f"[{sigla}] Aviso ao salvar lote WhatsApp: {e_lote}")

    msg_resumo += f"\n📦 *Total: {len(df_final)} acareação(ões)*"
    bot.send_message(chat_id, msg_resumo, parse_mode="Markdown", reply_markup=markup_resumo)

    for _, r_pac in df_final.iterrows():
        awb_pac = str(r_pac.get('AWB', '')).strip()
        awb_norm = normalizar_codigo(awb_pac)
        mot_completo = str(r_pac.get('Motorista', 'MOTORISTA'))
        nome_limpo = re.sub(r'\(.*?\)', '', mot_completo).strip().split('-')[0].strip()
        primeiro_nome = nome_limpo.split(' ')[0].strip().upper() or "MOTORISTA"
        if primeiro_nome == "-":
            primeiro_nome = "MOTORISTA"

        markup_unico = None
        if InlineKeyboardMarkup is not None and InlineKeyboardButton is not None:
            url_wpp = gerar_url_whatsapp_acareacao(r_pac, sigla)
            markup_unico = InlineKeyboardMarkup(row_width=1)
            markup_unico.add(
                InlineKeyboardButton(
                    text=f"📤 Enviar p/ Motorista (Fotos + Msg) — {primeiro_nome}",
                    callback_data=f"wpp_pick|{awb_norm}"
                )
            )
            markup_unico.add(
                InlineKeyboardButton(
                    text=f"📥 Mandar p/ meu PVD (Fotos + Msg)",
                    callback_data=f"wpp_acarea|{awb_norm}"
                )
            )
            markup_unico.add(
                InlineKeyboardButton(
                    text=f"📲 Abrir Whats (só texto) — {awb_pac}",
                    url=url_wpp
                )
            )

        fotos = fotos_mapa.get(awb_norm) or []
        legenda_html = montar_legenda_acareacao_html(r_pac, fotos=fotos)

        try:
            if len(fotos) >= 2 and InputMediaPhoto is not None:
                media = []
                for idx_f, foto in enumerate(fotos[:10]):
                    bio = io.BytesIO(foto["bytes"])
                    bio.name = foto.get("filename", f"{awb_pac}_{idx_f + 1}.png")
                    if idx_f == 0:
                        media.append(InputMediaPhoto(bio, caption=legenda_html, parse_mode="HTML"))
                    else:
                        media.append(InputMediaPhoto(bio))
                msgs_album = bot.send_media_group(chat_id, media)
                reply_id = msgs_album[0].message_id if msgs_album else None
                if markup_unico is not None:
                    bot.send_message(
                        chat_id,
                        f"👇 Cobrar <b>{html.escape(primeiro_nome)}</b> (<code>{html.escape(awb_pac)}</code>):",
                        parse_mode="HTML",
                        reply_markup=markup_unico,
                        reply_to_message_id=reply_id,
                    )
            elif len(fotos) == 1:
                bio = io.BytesIO(fotos[0]["bytes"])
                bio.name = fotos[0].get("filename", f"{awb_pac}.png")
                bot.send_photo(
                    chat_id,
                    bio,
                    caption=legenda_html,
                    parse_mode="HTML",
                    reply_markup=markup_unico,
                )
            else:
                bot.send_message(
                    chat_id,
                    legenda_html + "\n⚠️ <i>Foto da baixa/assinatura não disponível na iMile</i>",
                    parse_mode="HTML",
                    reply_markup=markup_unico,
                )
        except Exception as e:
            print(f"[{sigla}] Erro ao enviar mídia da acareação {awb_pac} no Telegram: {e}")
            try:
                bot.send_message(
                    chat_id,
                    legenda_html,
                    parse_mode="HTML",
                    reply_markup=markup_unico,
                )
            except Exception as e2:
                print(f"[{sigla}] Erro no fallback de mensagem da acareação {awb_pac}: {e2}")


def extrair_awbs_da_planilha(valores):
    awbs = set()
    if not valores:
        return awbs

    for row in valores:
        if not row:
            continue

        primeira_celula = str(row[0]).strip()
        if not primeira_celula:
            continue

        valor_normalizado = primeira_celula.lower()
        if valor_normalizado in {"awb", "waybill", "codigo", "código", "tracking", "tracking number", "motorista", "nome", "telefone", "endereço", "produto", "valor", "prazo do processo", "subtipo", "número de referência", "numero de referencia", "nº de referência", "n° de referência", "referência", "referencia"}:
            continue

        awbs.add(normalizar_codigo(primeira_celula))

    return awbs


def filtrar_itens_novos(itens, awbs_existentes):
    awbs_existentes_norm = {normalizar_codigo(awb) for awb in awbs_existentes}
    itens_novos = []
    vistos = set()

    for item in itens:
        codigo = normalizar_codigo(item.get("codigo", ""))
        if not codigo or codigo in awbs_existentes_norm or codigo in vistos:
            continue

        vistos.add(codigo)
        itens_novos.append(item)

    return itens_novos


def remover_awbs_ausentes_da_planilha(valores, awbs_ativos):
    if not valores or len(valores) <= 1:
        return valores

    header = [str(c).strip().lower() for c in valores[0]]
    idx_awb = next((i for i, h in enumerate(header) if "awb" in h), 0)
    idx_subtipo = next((i for i, h in enumerate(header) if "subtipo" in h or "sub_tipo" in h or "motivo" in h or "tipo" in h), -1)

    awbs_ativos_norm = {normalizar_codigo(awb) for awb in awbs_ativos}
    linhas_filtradas = [valores[0]]

    for row in valores[1:]:
        if not row:
            continue

        if idx_subtipo >= 0 and len(row) > idx_subtipo and eh_subtipo_ignorado(row[idx_subtipo]):
            continue

        celula_awb = str(row[idx_awb]).strip() if len(row) > idx_awb else ""
        if not celula_awb:
            linhas_filtradas.append(row)
            continue

        if normalizar_codigo(celula_awb) in awbs_ativos_norm:
            linhas_filtradas.append(row)

    return linhas_filtradas


def sincronizar_linhas_da_planilha(linhas_existentes, dados_para_nuvem, awbs_ativos, prazos_por_awb=None):
    if not dados_para_nuvem:
        return linhas_existentes or []

    header_nuvem = [str(c).strip() for c in dados_para_nuvem[0]]

    if not linhas_existentes:
        return dados_para_nuvem

    linhas_existentes = [list(r) for r in linhas_existentes]
    header_existente = [str(c).strip() for c in linhas_existentes[0]]

    # Validação de segurança: o cabeçalho existente DEVE conter 'AWB' e ter pelo menos 5 colunas.
    # Caso contrário, a planilha está corrompida, vazia ou foi limpa incorretamente.
    # Nesse caso, usamos a estrutura e dados completos de 'dados_para_nuvem' (somente se houver dados novos).
    has_awb = any("awb" in h.lower() for h in header_existente)
    if (not has_awb or len(header_existente) < 5) and len(dados_para_nuvem) > 1:
        return dados_para_nuvem

    # 1. Se existir uma coluna vazia (ex: adicionada recentemente entre AWB e Motorista), nomeia como 'Número de Referência'
    if len(header_existente) > 1 and header_existente[1] == "":
        header_existente[1] = "Número de Referência"

    # 2. Se 'Número de Referência' não estiver presente no cabeçalho existente, insere logo após AWB
    has_ref = any(
        "referencia" in h.lower() or "referência" in h.lower() or "ref" in h.lower()
        for h in header_existente
    )
    if not has_ref:
        idx_awb = next((i for i, h in enumerate(header_existente) if "awb" in h.lower()), 0)
        insert_idx = idx_awb + 1
        header_existente.insert(insert_idx, "Número de Referência")
        for r in linhas_existentes[1:]:
            if len(r) > insert_idx:
                r.insert(insert_idx, "")
            else:
                r.append("")

    linhas_ativas = remover_awbs_ausentes_da_planilha(linhas_existentes, awbs_ativos)
    linhas_finais = []

    if linhas_ativas:
        linhas_finais.append(header_existente)
        linhas_finais.extend(linhas_ativas[1:])
    else:
        linhas_finais.append(header_existente)

    def criar_dict_linha(linha_valores):
        d = {}
        for idx, val in enumerate(linha_valores):
            if idx < len(header_nuvem):
                d[header_nuvem[idx]] = val
        return d

    def formatar_para_header_existente(d_valores):
        nova_linha = []
        for col_nome in header_existente:
            col_norm = col_nome.lower()
            val = ""
            if "awb" in col_norm:
                val = d_valores.get("AWB", "")
            elif "referencia" in col_norm or "referência" in col_norm or "ref" in col_norm:
                val = d_valores.get("Número de Referência", "")
            elif "motorista" in col_norm:
                val = d_valores.get("Motorista", "")
            elif "subtipo" in col_norm or "sub_tipo" in col_norm:
                val = d_valores.get("Subtipo", "")
            elif "nome" in col_norm or "cliente" in col_norm:
                val = d_valores.get("Nome", "")
            elif "telefone" in col_norm or "tel" in col_norm:
                val = d_valores.get("Telefone", "")
            elif "endereco" in col_norm or "endereço" in col_norm:
                val = d_valores.get("Endereco", "")
            elif "produto" in col_norm:
                val = d_valores.get("Produto", "")
            elif "valor" in col_norm:
                val = d_valores.get("Valor", "")
            elif "prazo" in col_norm:
                val = d_valores.get("Prazo do Processo", "")
            else:
                val = d_valores.get(col_nome, "")
            nova_linha.append(val)
        return nova_linha

    idx_awb_existente = next((i for i, h in enumerate(header_existente) if "awb" in h.lower()), 0)
    awbs_ja_na_lista = {normalizar_codigo(item[idx_awb_existente]) for item in linhas_finais[1:] if len(item) > idx_awb_existente}

    # Mapa de dados novos para atualizar referências de linhas ativas que estavam vazias
    novos_por_awb = {}
    if dados_para_nuvem[1:]:
        for linha in dados_para_nuvem[1:]:
            if not linha:
                continue
            d_linha = criar_dict_linha(linha)
            codigo = normalizar_codigo(d_linha.get("AWB", ""))
            if codigo:
                novos_por_awb[codigo] = d_linha
                if codigo not in awbs_ja_na_lista:
                    linha_formatada = formatar_para_header_existente(d_linha)
                    linhas_finais.append(linha_formatada)
                    awbs_ja_na_lista.add(codigo)

    # Preenche 'Número de Referência' nas linhas existentes caso estivesse vazio e agora tenha sido capturado
    idx_ref = next((i for i, h in enumerate(header_existente) if "referencia" in h.lower() or "referência" in h.lower() or "ref" in h.lower()), -1)
    if idx_ref >= 0:
        for r in linhas_finais[1:]:
            if len(r) > idx_awb_existente:
                awb = normalizar_codigo(r[idx_awb_existente])
                if awb in novos_por_awb:
                    val_novo = novos_por_awb[awb].get("Número de Referência", "")
                    if val_novo and val_novo != "N/A" and (idx_ref >= len(r) or not str(r[idx_ref]).strip() or str(r[idx_ref]).strip().upper() == "N/A"):
                        if idx_ref < len(r):
                            r[idx_ref] = val_novo
                        else:
                            r.extend([""] * (idx_ref - len(r)))
                            r.append(val_novo)

    # Atualiza 'Prazo do Processo' nas linhas existentes quando tiver sido recalculado (ex: corrigindo prazos errados de 2027)
    prazos_lookup = {}
    if prazos_por_awb:
        for k, v in prazos_por_awb.items():
            k_norm = normalizar_codigo(k)
            v_txt = str(v or "").strip()
            if k_norm and v_txt and v_txt.upper() != "N/A":
                prazos_lookup[k_norm] = v_txt
    for awb_novo, d_novo in novos_por_awb.items():
        v_txt = str(d_novo.get("Prazo do Processo", "")).strip()
        if v_txt and v_txt.upper() != "N/A":
            prazos_lookup[awb_novo] = v_txt

    idx_prazo = next((i for i, h in enumerate(header_existente) if "prazo" in h.lower()), -1)
    if idx_prazo >= 0 and prazos_lookup:
        for r in linhas_finais[1:]:
            if len(r) > idx_awb_existente:
                awb = normalizar_codigo(r[idx_awb_existente])
                if awb in prazos_lookup:
                    prazo_novo = prazos_lookup[awb]
                    if idx_prazo < len(r):
                        r[idx_prazo] = prazo_novo
                    else:
                        r.extend([""] * (idx_prazo - len(r)))
                        r.append(prazo_novo)

    # Garantir tamanho homogêneo das linhas
    max_len = len(header_existente)
    for r in linhas_finais:
        if len(r) < max_len:
            r.extend([""] * (max_len - len(r)))

    return linhas_finais


def enviar_para_google_sheets(df_final, sigla, bot=None, chat_id=None, awbs_ativos=None, prazos_por_awb=None):
    msg = f"☁️ Enviando dados para a aba {sigla} no Google Sheets..."
    print(msg)
    if bot and chat_id: bot.send_message(chat_id, msg)
    
    MAX_TENTATIVAS = 3
    for tentativa in range(MAX_TENTATIVAS):
        try:
            cliente = get_gspread_client()
            planilha_mestre = cliente.open(NOME_PLANILHA)
            
            # Cria a aba automaticamente se não existir
            try:
                planilha = planilha_mestre.worksheet(sigla)
            except gspread.exceptions.WorksheetNotFound:
                msg_nova_aba = f"✨ Aba '{sigla}' não encontrada. Criando nova aba automaticamente..."
                print(msg_nova_aba)
                if bot and chat_id: bot.send_message(chat_id, msg_nova_aba)
                planilha = planilha_mestre.add_worksheet(title=sigla, rows="1000", cols="20")
            
            dados_para_nuvem = [df_final.columns.values.tolist()] + [
                [str(c) if c is not None else "" for c in row]
                for row in df_final.fillna("").values.tolist()
            ]
            linhas_existentes = planilha.get_all_values()
            awbs_ativos_norm = {normalizar_codigo(awb) for awb in (awbs_ativos or set())}

            if not linhas_existentes:
                planilha.update('A1', dados_para_nuvem)
            else:
                linhas_finais = sincronizar_linhas_da_planilha(
                    linhas_existentes,
                    dados_para_nuvem,
                    awbs_ativos_norm,
                    prazos_por_awb=prazos_por_awb,
                )
                planilha.clear()
                if linhas_finais:
                    planilha.update('A1', linhas_finais)
            
            msg_sucesso = f"✅ SUCESSO! Dados da base {sigla} sincronizados na nuvem."
            print(msg_sucesso)
            if bot and chat_id: bot.send_message(chat_id, msg_sucesso)
            return  # Se deu certo, sai da função
            
        except Exception as e:
            msg_erro = f"⚠️ Falha na tentativa {tentativa + 1} de enviar {sigla} para a nuvem. Tentando novamente..."
            print(msg_erro)
            time.sleep(5) # Espera 5 segundos antes de tentar de novo
            
    # Se tentou 3 vezes e falhou em todas
    msg_falha = f"❌ Erro crítico: Não foi possível enviar a base {sigla} após {MAX_TENTATIVAS} tentativas."
    print(msg_falha)
    if bot and chat_id: bot.send_message(chat_id, msg_falha)


def rodar_automacao_acareacao_incremental(sigla, usuario, senha, bot=None, chat_id=None):
    return rodar_automacao_acareacao(sigla, usuario, senha, bot, chat_id, modo_incremental=True)


def rodar_automacao_acareacao(sigla, usuario, senha, bot=None, chat_id=None, modo_incremental=False):
    
    def log(msg):
        texto = f"[{sigla} - Acareação] {msg}"
        print(texto)
        if bot and chat_id:
            bot.send_message(chat_id, texto)

    log("Iniciando automação...")

    with sync_playwright() as p:
        sessao = sessao_imile(p, sigla, usuario, senha, headless_fallback=False, viewport_1920=True)
        sessao_ativa = False
        try:
            log("Acessando o portal...")
            page = sessao.__enter__()
            sessao_ativa = True
            # 3. NAVEGAÇÃO BLINDADA
            log("Navegando nos menus: Ticket de reclamação...")
            page.get_by_text(re.compile(r"Service|Atendimento|Serviço", re.IGNORECASE)).first.click(force=True)
            page.wait_for_timeout(1000)
            page.get_by_text(re.compile(r"Ticket management|Gestão de tickets", re.IGNORECASE)).first.click(force=True)
            page.wait_for_timeout(1000)
            page.get_by_text(re.compile(r"Complaint ticket|Ticket de reclamação|Reclamaç", re.IGNORECASE)).first.click(force=True)
            
            # 🔥 AUMENTADO PARA 25 SEGUNDOS (O site da iMile às vezes engasga para carregar a tabela)
            page.wait_for_timeout(25000) 

            # MUDAR PAGINAÇÃO PARA 100
            log("Ajustando paginação para 100...")
            frame_tabela = None
            for frame in page.frames:
                try:
                    caixa_paginacao = frame.locator('.imile-pagination-options .imile-select-selector').first
                    if caixa_paginacao.is_visible(timeout=3000):
                        frame_tabela = frame
                        texto_atual = frame.locator('.imile-pagination-options .imile-select-selection-item').first.inner_text()
                        if "100" not in texto_atual:
                            caixa_paginacao.click(force=True)
                            page.wait_for_timeout(2000)
                            opcao_100 = frame.locator('div[title="100 / página"], div[title="100 / page"]').first
                            if opcao_100.is_visible(timeout=4000):
                                opcao_100.click(force=True)
                                log("Paginação alterada! Aguardando site carregar as 100 linhas...")
                                # 🔥 AUMENTADO PARA 30 SEGUNDOS
                                page.wait_for_timeout(30000) 
                        break 
                except: continue
            
            # Mais uma folguinha extra antes de ler
            page.wait_for_timeout(8000)

            # BUSCA DE CÓDIGOS EM PROCESSING (PERCORRENDO TODAS AS PÁGINAS DA PAGINAÇÃO)
            log("Buscando códigos em Processing em todas as páginas (ignorando já respondidos/fechados pelo TikTok)...")
            JS_EXTRAIR_TABELA = r'''() => {
                try {
                    const itens = [];
                    const rows = document.querySelectorAll("tbody tr");
                    const extrairTextoCompleto = (el) => {
                        if (!el) return "";
                        const txt = (el.textContent || "").trim();
                        const directTitle = (el.getAttribute("title") || "").trim();
                        const childWithTitle = el.querySelector("[title]");
                        const childTitle = childWithTitle ? (childWithTitle.getAttribute("title") || "").trim() : "";
                        const melhorTitle = directTitle.length >= childTitle.length ? directTitle : childTitle;
                        if (melhorTitle && (txt.endsWith("...") || melhorTitle.length > txt.length)) {
                            return melhorTitle;
                        }
                        return txt;
                    };
                    const headers = Array.from(document.querySelectorAll("thead th")).map(h => extrairTextoCompleto(h));

                    const awbIndex = headers.findIndex(h => h.includes("Related AWB") || h.includes("Waybill") || h.includes("AWB"));
                    const createIndex = headers.findIndex(h => {
                        const hl = h.toLowerCase();
                        return (
                            hl.includes("create time") ||
                            hl.includes("creation time") ||
                            hl.includes("created time") ||
                            hl.includes("criar tempo") ||
                            hl.includes("criar te") ||
                            hl.includes("hora de cria") ||
                            hl.includes("data de cria")
                        );
                    });
                    const prazoIndex = headers.findIndex(h => h.includes("Deadline Process Time") || h.includes("Prazo"));
                    const statusIndex = headers.findIndex(h => h.includes("Handling Status") || h.includes("Status") || h.includes("Estado"));
                    const subTypeIndex = headers.findIndex(h => h.includes("Ticket Sub Type") || h.includes("Sub Type") || h.includes("Subtipo"));
                    const replyIndex = headers.findIndex(h => {
                        const hl = h.toLowerCase();
                        return (
                            hl.includes("latest reply content") ||
                            hl.includes("last reply content") ||
                            hl.includes("reply content") ||
                            hl.includes("conteúdo da resposta") ||
                            hl.includes("conteudo da resposta") ||
                            hl.includes("conteúdo da última resposta") ||
                            hl.includes("conteudo da ultima resposta") ||
                            hl.includes("última resposta") ||
                            hl.includes("ultima resposta")
                        );
                    });

                    let totalLinhas = 0;
                    let primeiraLinha = "";
                    const ehProcessing = (s) => /processing|em processamento/i.test(String(s || ""));
                    rows.forEach(row => {
                        if (row.classList.contains("imile-table-measure-row") || row.classList.contains("ant-table-measure-row") || row.getAttribute("aria-hidden") === "true") {
                            return;
                        }
                        const cells = Array.from(row.querySelectorAll("td"));
                        if (!cells || cells.length === 0) return;
                        const textoLinha = cells.map(c => (c.textContent || "").trim()).filter(Boolean).join("|");
                        if (!textoLinha) return;
                        totalLinhas++;
                        if (!primeiraLinha) {
                            primeiraLinha = textoLinha.slice(0, 140);
                        }

                        let status = "";
                        if (statusIndex >= 0 && cells[statusIndex]) {
                            status = cells[statusIndex].textContent.trim();
                        }
                        if (!ehProcessing(status)) {
                            status = cells.some(c => ehProcessing(c.textContent)) ? "Processing" : status;
                        }

                        if (ehProcessing(status)) {
                            let codigo = "";
                            let data_criacao = "";
                            let prazo = "N/A";
                            let sub_tipo = "N/A";
                            let ultima_resposta = "";

                            if (awbIndex >= 0 && cells[awbIndex]) {
                                codigo = cells[awbIndex].textContent.trim();
                            } 
                            
                            // Fallback robusto se codigo estiver vazio ou apenas espacos
                            if (!codigo || codigo.length < 5) {
                                const match = cells.map(c => c.textContent.trim()).join(' ').match(/\b\d{13,15}\b/);
                                if (match) codigo = match[0];
                            }

                            if (createIndex >= 0 && cells[createIndex]) {
                                data_criacao = extrairTextoCompleto(cells[createIndex]);
                            }

                            if (prazoIndex >= 0 && cells[prazoIndex]) {
                                prazo = extrairTextoCompleto(cells[prazoIndex]);
                            }
                            
                            if (subTypeIndex >= 0 && cells[subTypeIndex]) {
                                sub_tipo = cells[subTypeIndex].textContent.trim();
                            }

                            if (replyIndex >= 0 && cells[replyIndex]) {
                                ultima_resposta = (cells[replyIndex].textContent || "").trim();
                            }

                            if (codigo) itens.push({ codigo, data_criacao, prazo, sub_tipo, ultima_resposta });
                        }
                    });
                    const activeEl = document.querySelector(".imile-pagination-item-active");
                    const paginaAtiva = activeEl ? (activeEl.textContent || "").trim() : "";
                    return {
                        sucesso: true,
                        itens: itens,
                        total_linhas: totalLinhas,
                        primeira_linha: primeiraLinha,
                        pagina_ativa: paginaAtiva,
                        create_header: createIndex >= 0 ? headers[createIndex] : null,
                        reply_header: replyIndex >= 0 ? headers[replyIndex] : null
                    };
                } catch(e) {
                    return { sucesso: false, error: e.message };
                }
            }'''

            def _avancar_proxima_pagina(fr, pagina_anterior, primeira_linha_anterior):
                """Clica no botão '>' (imile-pagination-item-link) se habilitado e aguarda as LINHAS REAIS da tabela mudarem."""
                try:
                    btn_next = fr.locator(
                        'li.imile-pagination-next:not(.imile-pagination-disabled) button.imile-pagination-item-link, '
                        'button.imile-pagination-item-link:has(span[aria-label="right"])'
                    ).first
                    if btn_next.count() == 0 or not btn_next.is_visible(timeout=2000):
                        return False

                    desabilitado = btn_next.evaluate("""(btn) => {
                        if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return true;
                        const li = btn.closest('li');
                        if (li && (li.classList.contains('imile-pagination-disabled') || li.getAttribute('aria-disabled') === 'true')) return true;
                        return false;
                    }""")
                    if desabilitado:
                        return False

                    btn_next.scroll_into_view_if_needed(timeout=2000)
                    btn_next.click(force=True)

                    # Aguarda até 35s o spinner sumir E a 1ª linha real de dados da tabela mudar
                    # (NÃO basta o número da página ativa mudar, pois o Ant Design troca o número antes da API retornar as linhas!)
                    for _ in range(70):
                        page.wait_for_timeout(500)
                        try:
                            mudou = fr.evaluate(
                                """({ linhaAnt }) => {
                                    const spinning = Boolean(document.querySelector('.imile-spin-spinning, .ant-spin-spinning'));
                                    if (spinning) return false;
                                    const rows = Array.from(document.querySelectorAll('tbody tr'));
                                    let linhaNow = '';
                                    for (const row of rows) {
                                        if (row.classList.contains('imile-table-measure-row') || row.classList.contains('ant-table-measure-row') || row.getAttribute('aria-hidden') === 'true') continue;
                                        const cells = Array.from(row.querySelectorAll('td'));
                                        const txt = cells.map(c => (c.textContent || '').trim()).filter(Boolean).join('|');
                                        if (txt) {
                                            linhaNow = txt.slice(0, 140);
                                            break;
                                        }
                                    }
                                    if (!linhaNow) return false;
                                    return Boolean(linhaAnt && linhaNow !== linhaAnt);
                                }""",
                                {"linhaAnt": primeira_linha_anterior},
                            )
                            if mudou:
                                page.wait_for_timeout(2000)
                                return True
                        except Exception:
                            pass
                    return False
                except Exception as e_pag:
                    print(f"[{sigla}] Aviso ao avançar paginação: {e_pag}")
                    return False

            codigos_prazos = []
            total_linhas_lidas_tabela = 0
            coluna_resposta_encontrada = None
            MAX_PAGINAS = 10

            # Se ainda não achou o frame da tabela pela caixa de paginação, descobre pelo conteúdo
            frames_alvo = [frame_tabela] if frame_tabela is not None else list(page.frames)
            for frame in frames_alvo:
                try:
                    if frame_tabela is None:
                        conteudo_f = frame.content()
                        if not any(tok in conteudo_f for tok in ("Ticket", "ticket", "Reclama", "AWB")):
                            continue

                    paginas_sem_processing = 0
                    primeiras_linhas_vistas = set()

                    for num_pag in range(1, MAX_PAGINAS + 1):
                        res = frame.evaluate(JS_EXTRAIR_TABELA)
                        if not res or not res.get('sucesso'):
                            if res and res.get('error'):
                                log(f"⚠️ Erro ao extrair dados no JS (pág {num_pag}): {res.get('error')}")
                            break

                        itens_pag = res.get('itens', [])
                        linhas_pag = int(res.get('total_linhas', 0) or 0)
                        pag_ativa = res.get('pagina_ativa') or str(num_pag)
                        prim_linha = res.get('primeira_linha') or ""

                        if prim_linha and prim_linha in primeiras_linhas_vistas:
                            print(f"[{sigla}] Página {pag_ativa} repetida, encerrando paginação.")
                            break
                        if prim_linha:
                            primeiras_linhas_vistas.add(prim_linha)

                        codigos_prazos.extend(itens_pag)
                        total_linhas_lidas_tabela += linhas_pag
                        if num_pag == 1 and res.get('create_header'):
                            print(f"[{sigla}] Coluna de criação detectada: '{res.get('create_header')}'")
                        if res.get('reply_header'):
                            coluna_resposta_encontrada = res.get('reply_header')

                        print(f"[{sigla}] Página {pag_ativa} lida: {linhas_pag} linha(s), {len(itens_pag)} Processing.")

                        if len(itens_pag) == 0:
                            paginas_sem_processing += 1
                            if paginas_sem_processing >= 3:
                                print(f"[{sigla}] 3 páginas seguidas sem Processing — encerrando paginação.")
                                break
                        else:
                            paginas_sem_processing = 0

                        if num_pag < MAX_PAGINAS:
                            avancou = _avancar_proxima_pagina(frame, pag_ativa, prim_linha)
                            if not avancou:
                                break
                            log(f"Avançou para a página {num_pag + 1}...")

                    if total_linhas_lidas_tabela > 0:
                        break
                except Exception:
                    continue

            if coluna_resposta_encontrada:
                print(f"[{sigla}] Coluna de última resposta detectada: '{coluna_resposta_encontrada}'")

            codigos_map = {}
            ignorados_respondidos = 0
            for item in codigos_prazos:
                if eh_subtipo_ignorado(item.get('sub_tipo', '')):
                    continue
                if eh_ticket_ja_respondido(item.get('ultima_resposta', '')):
                    ignorados_respondidos += 1
                    continue
                codigo = str(item.get('codigo', '')).strip()
                if codigo:
                    item['prazo'] = calcular_prazo_48h_uteis(item.get('data_criacao', ''), item.get('prazo', 'N/A'))
                    codigos_map[codigo] = item

            codigos_finais = list(codigos_map.values())
            prazos_por_awb = {
                normalizar_codigo(c): item.get('prazo', '')
                for c, item in codigos_map.items()
                if item.get('prazo') and str(item.get('prazo')).upper() != 'N/A'
            }
            log(f"Total de códigos Processing sem resposta: {len(codigos_finais)} (ignorados já respondidos/fechados: {ignorados_respondidos})")

            if modo_incremental:
                planilha = None
                linhas_existentes = []
                try:
                    cliente = get_gspread_client()
                    planilha_mestre = cliente.open(NOME_PLANILHA)
                    try:
                        planilha = planilha_mestre.worksheet(sigla)
                    except gspread.exceptions.WorksheetNotFound:
                        planilha = planilha_mestre.add_worksheet(title=sigla, rows="1000", cols="20")

                    linhas_existentes = planilha.get_all_values()
                    awbs_existentes = extrair_awbs_da_planilha(linhas_existentes)
                except Exception as e:
                    log(f"Não foi possível consultar a planilha para filtrar itens já existentes: {e}")
                    awbs_existentes = set()

                awbs_ativos = {normalizar_codigo(item.get("codigo", "")) for item in codigos_finais}
                codigos_finais = filtrar_itens_novos(codigos_finais, awbs_existentes)
                log(f"Códigos novos para detalhar após checagem na planilha: {len(codigos_finais)}")

                if not codigos_finais:
                    awbs_resolvidos = awbs_existentes - awbs_ativos
                    if planilha is not None and linhas_existentes and total_linhas_lidas_tabela > 0:
                        linhas_atualizadas = sincronizar_linhas_da_planilha(
                            linhas_existentes,
                            [linhas_existentes[0]],
                            awbs_ativos,
                            prazos_por_awb=prazos_por_awb,
                        )
                        if linhas_atualizadas != linhas_existentes:
                            try:
                                planilha.clear()
                                planilha.update('A1', linhas_atualizadas)
                                if awbs_resolvidos:
                                    log(f"🧹 {len(awbs_resolvidos)} acareação(ões) já respondida(s)/fechada(s) removida(s) e prazos atualizados na planilha {sigla}.")
                                else:
                                    log(f"🕒 Prazos (48h úteis) atualizados na planilha {sigla}.")
                            except Exception as e_limpa:
                                log(f"⚠️ Não foi possível atualizar a planilha: {e_limpa}")
                    log("Nenhum código novo para detalhar. Finalizando sem gastar descriptografia adicional...")
                    return None
            else:
                awbs_ativos = {normalizar_codigo(item.get("codigo", "")) for item in codigos_finais}

            log("Iniciando consultas detalhadas (isso pode demorar um pouco)...")
            page.goto("https://ds.imile.com/#/DSOperation/WaybillManagement/dsTrackQuery", wait_until="domcontentloaded")
            
            dados_finais_excel = []
            fotos_por_awb = {}

            for item in codigos_finais:
                codigo = item['codigo']
                prazo_da_linha = item['prazo']
                sub_tipo_da_linha = item.get('sub_tipo', 'N/A') # 👇 NOVO: Puxando o subtipo
                target_f = None
                
                for _ in range(10):
                    for f in page.frames:
                        try:
                            el = f.locator('.search-input input, input[placeholder*="insira"], input[placeholder*="Please"], input[placeholder*="please"], textarea').first
                            if el.is_visible(timeout=500):
                                el.fill(str(codigo))
                                f.locator('.search-btn, button:has-text("Pesquisar"), button:has-text("Search"), button:has-text("Query")').first.click(force=True)
                                target_f = f
                                break
                        except: continue
                    if target_f: break
                    page.wait_for_timeout(1000)

                if target_f:
                    page.wait_for_timeout(3000)
                    
                    # 1. ABA INFORMAÇÃO BÁSICA / BASIC INFO -> Extrair Número de Referência
                    num_referencia = "N/A"
                    try:
                        try: target_f.get_by_role("tab", name=re.compile(r"BASIC INFO|INFORMAÇÃO BÁSICA|INFORMAÇÕES BÁSICAS|INFORMAÇÃO BASICA", re.IGNORECASE)).first.click(force=True)
                        except: target_f.get_by_text(re.compile(r"BASIC INFO|INFORMAÇÃO BÁSICA|INFORMAÇÕES BÁSICAS|INFORMAÇÃO BASICA", re.IGNORECASE)).first.click(force=True)
                        page.wait_for_timeout(1000)
                    except: pass

                    try:
                        olho_ref = target_f.locator('.detail-item', has_text=re.compile(r"referência|referencia|reference", re.IGNORECASE)).locator('svg, [role="button"]').first
                        if olho_ref.is_visible(timeout=800):
                            olho_ref.click(force=True)
                            page.wait_for_timeout(1000)
                    except: pass

                    try:
                        num_referencia = target_f.evaluate('''() => {
                            const termos = ["nº de referência", "n° de referência", "no de referencia", "número de referência", "numero de referencia", "reference no", "reference number", "ref no", "referência", "referencia", "reference"];
                            
                            // 1. Tentar por .detail-item
                            const items = Array.from(document.querySelectorAll('.detail-item'));
                            for (const item of items) {
                                const text = (item.innerText || "").toLowerCase();
                                if (termos.some(t => text.includes(t))) {
                                    const valEl = item.querySelector('.value');
                                    if (valEl && valEl.innerText.trim()) {
                                        const v = valEl.innerText.replace(/\\*\\*\\*\\*/g, "").trim();
                                        if (v && v !== "-") return v;
                                    }
                                    const lines = item.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
                                    if (lines.length > 1) {
                                        const v = lines[lines.length - 1].replace(/\\*\\*\\*\\*/g, "").trim();
                                        if (v && v !== "-" && !termos.some(t => v.toLowerCase().includes(t))) return v;
                                    }
                                }
                            }
                            
                            // 2. Tentar por elementos genéricos
                            const allNodes = Array.from(document.querySelectorAll('.ant-descriptions-item, .ant-form-item, div, tr, li'));
                            for (const node of allNodes) {
                                if (node.innerText && node.innerText.length < 150) {
                                    const text = node.innerText.toLowerCase();
                                    if (termos.some(t => text.includes(t))) {
                                        const valEl = node.querySelector('.ant-descriptions-item-content, .value, dd, span:last-child');
                                        if (valEl && valEl.innerText.trim()) {
                                            const v = valEl.innerText.replace(/\\*\\*\\*\\*/g, "").trim();
                                            if (v && v !== "-" && !termos.some(t => v.toLowerCase().includes(t))) return v;
                                        }
                                        const lines = node.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
                                        if (lines.length > 1) {
                                            const v = lines[lines.length - 1].replace(/\\*\\*\\*\\*/g, "").trim();
                                            if (v && v !== "-" && !termos.some(t => v.toLowerCase().includes(t))) return v;
                                        }
                                    }
                                }
                            }
                            return "N/A";
                        }''')
                    except Exception as e:
                        num_referencia = "N/A"

                    # 2. ABA INFORMAÇÕES DO CLIENTE
                    try: 
                        try: target_f.get_by_role("tab", name=re.compile(r"CUSTOMER INFO|INFORMAÇÃO DO CLIENTE|INFORMAÇÕES DO CLIENTE", re.IGNORECASE)).first.click(force=True)
                        except: target_f.get_by_text(re.compile(r"CUSTOMER INFO|INFORMAÇÃO DO CLIENTE|INFORMAÇÕES DO CLIENTE", re.IGNORECASE)).first.click(force=True)
                        page.wait_for_timeout(1000)
                    except: pass
                    
                    try: 
                        olho = target_f.locator('.detail-item', has_text=re.compile(r"Customer Name|Nome do Cliente", re.IGNORECASE)).locator('svg, [role="button"]').first
                        if olho.is_visible(timeout=1000):
                            olho.click(force=True)
                            page.wait_for_timeout(1500)
                    except: pass

                    try: 
                        olho_tel = target_f.locator('.detail-item', has_text=re.compile(r"Customer phone|Telefone do Cliente|Telefone", re.IGNORECASE)).locator('svg, [role="button"]').first
                        if olho_tel.is_visible(timeout=1000):
                            olho_tel.click(force=True)
                            page.wait_for_timeout(1500)
                    except: pass
                    
                    dados_cli = target_f.evaluate('''() => {
                        const buscar = (t) => {
                            const termos = t.split("|").map(s => s.trim().toLowerCase());
                            const items = Array.from(document.querySelectorAll('.detail-item'));
                            const found = items.find(i => {
                                const text = i.innerText.toLowerCase();
                                return termos.some(termo => text.includes(termo));
                            });
                            return found ? found.querySelector('.value').innerText.replace("****", "").trim() : "N/A";
                        };
                        return {
                            nome: buscar("Customer Name|Nome do Cliente"),
                            tel: buscar("Customer phone|Telefone do Cliente"),
                            end: buscar("Address|Endereço"),
                            bairro: buscar("Customer District|Bairro"),
                            cidade: buscar("Recipient City|Cidade do Destinatário")
                        };
                    }''')

                    # 3. ABA INFORMAÇÕES DO PRODUTO
                    try:
                        try: target_f.get_by_role("tab", name=re.compile(r"PRODUCT INFO|INFORMAÇÃO DO PRODUTO|INFORMAÇÕES DO PRODUTO|PRODUTO", re.IGNORECASE)).first.click(force=True)
                        except: target_f.get_by_text(re.compile(r"PRODUCT INFO|INFORMAÇÃO DO PRODUTO|INFORMAÇÕES DO PRODUTO|PRODUTO", re.IGNORECASE)).first.click(force=True)
                        page.wait_for_timeout(1000) 
                        
                        try:
                            olho_prod = target_f.locator('.detail-item', has_text=re.compile(r"Goods name|mercadoria|produto", re.IGNORECASE)).locator('svg, [role="button"]').first
                            if olho_prod.is_visible(timeout=1000):
                                olho_prod.click(force=True)
                                page.wait_for_timeout(1500)
                        except: pass

                        try:
                            olho_val = target_f.locator('.detail-item', has_text=re.compile(r"Declared Value|valor", re.IGNORECASE)).locator('svg, [role="button"]').first
                            if olho_val.is_visible(timeout=1000):
                                olho_val.click(force=True)
                                page.wait_for_timeout(1500)
                        except: pass
                        
                        dados_prod = target_f.evaluate('''() => {
                            const buscar = (t) => {
                                const termos = t.split("|").map(s => s.trim().toLowerCase());
                                const items = Array.from(document.querySelectorAll('.detail-item'));
                                const found = items.find(i => {
                                    const text = i.innerText.toLowerCase();
                                    return termos.some(termo => text.includes(termo));
                                });
                                return found ? found.querySelector('.value').innerText.replace("****", "").trim() : "N/A";
                            };
                            return { produto: buscar("Goods name|mercadoria|produto"), valor: buscar("Declared Value|valor declarado|valor") };
                        }''')
                        produto = dados_prod['produto']
                        valor = dados_prod['valor']
                    except: 
                        produto = "N/A"
                        valor = "0.00"

                    # 4. ABA OPERAÇÃO (MOTORISTA)
                    prazo = prazo_da_linha if prazo_da_linha else "N/A"
                    try:
                        try: target_f.get_by_role("tab", name=re.compile(r"OPS INFO|OPERAÇÃO|OPERACOES|INFORMAÇÃO DE OPERAÇÃO", re.IGNORECASE)).first.click(force=True)
                        except: target_f.get_by_text(re.compile(r"OPS INFO|OPERAÇÃO|OPERACOES|INFORMAÇÃO DE OPERAÇÃO", re.IGNORECASE)).first.click(force=True)
                        page.wait_for_timeout(1000)
                        
                        motorista = target_f.evaluate('''() => {
                            const items = Array.from(document.querySelectorAll('.detail-item'));
                            const found = items.find(i => i.innerText.includes("DA"));
                            return found ? found.querySelector('.value').innerText.replace("****", "").trim() : "N/A";
                        }''')
                    except: motorista = "N/A"

                    # 5. CAPTURAR FOTOS DE COMPROVANTE (ASSINATURA + FOTO DA BAIXA VIA VIEW PROOF)
                    fotos_baixa = capturar_fotos_baixa(page, target_f, codigo)
                    if fotos_baixa:
                        fotos_por_awb[normalizar_codigo(codigo)] = fotos_baixa

                    endereco_completo = f"{dados_cli['end']}, {dados_cli['bairro']}, {dados_cli['cidade']}".replace(", N/A", "").replace("N/A, ", "")

                    dados_finais_excel.append({
                        "AWB": codigo,
                        "Número de Referência": num_referencia,
                        "Motorista": motorista,
                        "Subtipo": sub_tipo_da_linha, 
                        "Nome": dados_cli['nome'],
                        "Telefone": dados_cli['tel'],
                        "Endereco": endereco_completo,
                        "Produto": produto,
                        "Valor": valor,
                        "Prazo do Processo": prazo
                    })

            if dados_finais_excel:
                # ==========================================
                # NOVO: SEPARA OS ARQUIVOS POR PASTA (DRIVES)
                # ==========================================
                pasta_base = f"Arquivos_{sigla}"
                os.makedirs(pasta_base, exist_ok=True) # Cria a pasta da base se não existir
                
                df_final = pd.DataFrame(dados_finais_excel)
                # Salva o arquivo dentro da pasta correspondente
                nome_arquivo = os.path.join(pasta_base, f"dados_acareacoes_{sigla}.xlsx")
                df_final.to_excel(nome_arquivo, index=False)
                
                log(f"Planilha local gerada na pasta '{pasta_base}', subindo para a nuvem...")
                enviar_para_google_sheets(
                    df_final,
                    sigla,
                    bot,
                    chat_id,
                    awbs_ativos=awbs_ativos,
                    prazos_por_awb=prazos_por_awb,
                )
                
                # ==========================================
                # MENSAGEM COM O RESUMO DOS MOTORISTAS (LIMPO) + BOTÕES WHATSAPP
                # ==========================================
                if bot and chat_id:
                    enviar_resumo_acareacoes_telegram(bot, chat_id, df_final, sigla, fotos_por_awb=fotos_por_awb)
                
                return nome_arquivo
            else:
                if total_linhas_lidas_tabela > 0 and not awbs_ativos:
                    try:
                        cliente = get_gspread_client()
                        planilha = cliente.open(NOME_PLANILHA).worksheet(sigla)
                        linhas_existentes = planilha.get_all_values()
                        if len(linhas_existentes) > 1:
                            planilha.clear()
                            planilha.update('A1', [linhas_existentes[0]])
                            log(f"🧹 Todas as acareações da base {sigla} já foram respondidas/fechadas. Planilha limpa!")
                    except Exception as e_limpa:
                        log(f"⚠️ Não foi possível limpar planilha {sigla}: {e_limpa}")
                return None

        except Exception as e:
            log(f"❌ Erro crítico: {e}")
            return None
        finally:
            if sessao_ativa:
                sessao.__exit__(None, None, None)