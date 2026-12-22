import json
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Força o print a usar UTF-8 no Windows para suportar emojis
if sys.stdout and getattr(sys.stdout, "encoding", "").lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

import cv2
import zxingcpp
from playwright.sync_api import sync_playwright
from imile_utils import sessao_shopee
from operacao_db import registrar_evento_at_bot

USER_DATA_DIR = r"C:\PerfilBotShopee"
# False = janela visível para acompanhar o robô | True = invisível (headless)
MODO_HEADLESS_SHOPEE = False

# Cache em memória da URL ativa de Recebimento do dia (ex: .../singleReceiveNew/RT202612196L4E2)
_CACHE_URL_RECEBIMENTO = {"data": "", "url": ""}

# Cache de ATs criadas recentemente (evita duplicar recebimento/AT se o mesmo BR for reenviado em até 5 min)
_CACHE_ATS_RECENTES = {}  # codigo_br -> {"at": "AT...", "ts": float}
JANELA_DEDUP_AT_SEGUNDOS = 300

# ==============================================================
# EXCEÇÕES DE STATUS (adicione aqui os status que NÃO devem ser
# recebidos automaticamente na base nem gerar AT)
# ==============================================================
STATUS_EXCECOES = [
    # Exemplos (descomente/adicione conforme forem aparecendo):
    # "lost",
    # "extraviado",
    # "damaged",
    # "avariado",
]


def _normalizar_codigo_br(texto):
    if not texto:
        return None
    t = str(texto).strip().upper()
    m = re.search(r"BR\d{10,16}[A-Z0-9]{0,4}", t)
    if m:
        return m.group(0)
    m2 = re.search(r"\bBR[A-Z0-9]{10,20}\b", t)
    return m2.group(0) if m2 else None


def extrair_codigo_barras(caminho_imagem):
    """
    Lê o código de barras BR... de uma foto da etiqueta.
    Tenta múltiplas transformações e rotações (0°, 90°, 180°, 270°) para lidar
    com fotos enviadas de lado ou comprimidas pelo WhatsApp.
    """
    try:
        imagem = cv2.imread(caminho_imagem)
        if imagem is None:
            print(f"[BARCODE] Não foi possível abrir imagem: {caminho_imagem}", file=sys.stderr)
            return None

        h0, w0 = imagem.shape[:2]
        print(f"[BARCODE] Lendo {os.path.basename(caminho_imagem)} ({w0}x{h0}px)...", file=sys.stderr)
        encontrados_debug = set()

        def tentar_zxing(img_var):
            for binarizer in (zxingcpp.Binarizer.LocalAverage, zxingcpp.Binarizer.GlobalHistogram):
                try:
                    for res in zxingcpp.read_barcodes(img_var, try_rotate=True, try_downscale=True, try_invert=True, binarizer=binarizer):
                        if res.text:
                            encontrados_debug.add(res.text)
                        cod = _normalizar_codigo_br(res.text)
                        if cod:
                            return cod
                except Exception:
                    pass
            return None

        def tentar_variantes(img_base):
            # 1. Original
            cod = tentar_zxing(img_base)
            if cod:
                return cod

            # 2. Escala de cinza
            gray = cv2.cvtColor(img_base, cv2.COLOR_BGR2GRAY) if len(img_base.shape) == 3 else img_base
            cod = tentar_zxing(gray)
            if cod:
                return cod

            # 3. Contraste adaptativo (CLAHE) + nitidez (unsharp mask)
            try:
                clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
                enhanced = clahe.apply(gray)
                cod = tentar_zxing(enhanced)
                if cod:
                    return cod
                blur = cv2.GaussianBlur(enhanced, (0, 0), 2.0)
                sharp = cv2.addWeighted(enhanced, 1.6, blur, -0.6, 0)
                cod = tentar_zxing(sharp)
                if cod:
                    return cod
            except Exception:
                pass

            # 4. Limiarização Otsu + Adaptativa
            try:
                _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
                cod = tentar_zxing(thresh)
                if cod:
                    return cod
                adap = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10)
                cod = tentar_zxing(adap)
                if cod:
                    return cod
            except Exception:
                pass

            # 5. Redimensionar (50%, 150%, 200%)
            for scale in (0.5, 1.5, 2.0):
                try:
                    w = max(1, int(gray.shape[1] * scale))
                    h = max(1, int(gray.shape[0] * scale))
                    resized = cv2.resize(gray, (w, h), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
                    cod = tentar_zxing(resized)
                    if cod:
                        return cod
                except Exception:
                    pass

            # 6. OpenCV Barcode Detector nativo
            try:
                bd = cv2.barcode.BarcodeDetector()
                for cand_img in (img_base, gray):
                    retval, decoded_info, _, _ = bd.detectAndDecode(cand_img)
                    if retval and decoded_info:
                        for info in decoded_info:
                            if info:
                                encontrados_debug.add(info)
                            cod = _normalizar_codigo_br(info)
                            if cod:
                                return cod
            except Exception:
                pass

            return None

        # Tenta na orientação original e rotacionada
        rotacoes = [
            imagem,
            cv2.rotate(imagem, cv2.ROTATE_90_CLOCKWISE),
            cv2.rotate(imagem, cv2.ROTATE_90_COUNTERCLOCKWISE),
            cv2.rotate(imagem, cv2.ROTATE_180),
        ]
        for img_rot in rotacoes:
            cod = tentar_variantes(img_rot)
            if cod:
                print(f"[BARCODE] Código lido: {cod}", file=sys.stderr)
                return cod

        print(f"[BARCODE] Falhou ({w0}x{h0}px). Textos encontrados sem BR: {list(encontrados_debug)[:5]}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"Erro ao extrair código de barras: {e}", file=sys.stderr)
        return None


def _classificar_texto_status(texto_status):
    """
    Classifica o status mais recente do pedido SPX segundo as regras operacionais:
      - 'delivered'        -> informar quem baixou
      - 'delivering'       -> informar em qual app/entregador está
      - 'intercept_return' -> informar para devolver na base
      - 'hub_received'     -> criar AT diretamente
      - 'excecao'          -> status na lista STATUS_EXCECOES
      - 'outro'            -> receber na base e criar AT
    """
    t = re.sub(r"\s+", " ", str(texto_status or "").strip())
    tl = t.lower()
    if not tl:
        return None

    # 1. Exceções personalizadas
    for exc in STATUS_EXCECOES:
        if exc and exc.strip().lower() in tl:
            return "excecao"

    # 2. Intercept / Return (antes de outros para não cair em "outro")
    if any(k in tl for k in [
        "intercept", "interceptad", "interceptaç", "interceptac",
        "return", "returned", "retorno", "devoluç", "devoluc", "devolvid",
        "back_to_sender", "back to sender", "rts",
    ]):
        return "intercept_return"

    # 3. Delivered (Entregue) — verificar ANTES de delivering porque "delivered" contém "deliver"
    # (usa \bsigned\b para não casar com "Hub_Assigned"!)
    if (
        any(k in tl for k in [
            "delivered", "entregue", "entrega concluída", "entrega concluida",
            "delivery_done", "pod_uploaded",
        ])
        or bool(re.search(r"\bsigned\b", tl))
    ) and "undelivered" not in tl and "não entregue" not in tl and "nao entregue" not in tl:
        return "delivered"

    # 4. Delivering (Em rota / Em entrega)
    if any(k in tl for k in [
        "delivering", "em entrega", "em rota", "saiu para entrega",
        "out for delivery", "delivery_ongoing", "hub_delivering",
    ]):
        return "delivering"

    # 5. Hub_Received (Recebido no Hub)
    if any(k in tl for k in [
        "hub_received", "hub received", "recebido no hub", "recebido na base",
    ]):
        return "hub_received"

    return None


def _limpar_operador_spx(texto_operador):
    """
    Limpa strings do SPX preservando o ID do motorista quando presente e removendo textos extras/contato:
      'operador: [543651]AFONSO SOARES DE CARVALHO' -> '[543651] AFONSO SOARES DE CARVALHO'
      'mensagem: Pedido em precesso de entrega. Motorista:[96032] RANDLER JUNIOR PINHEIRO ARAUJO; Contato: 31993053829'
          -> '[96032] RANDLER JUNIOR PINHEIRO ARAUJO'
      'operador: system' -> ''
    """
    if not texto_operador:
        return ""
    t = re.sub(r"\s+", " ", str(texto_operador)).strip()

    # Se vier uma mensagem inteira contendo "Motorista:[ID] NOME; Contato: ...", extrai direto o "[ID] NOME"
    m_id = re.search(r"(\[\s*\d{3,10}\s*\])\s*([^;,\n|]+)", t)
    if m_id:
        id_fmt = re.sub(r"\s+", "", m_id.group(1))
        nome_bruto = m_id.group(2)
        nome_bruto = re.split(r"(?:[;,]\s*)?(?:contato|telefone|phone|tel)\s*[:\-]?", nome_bruto, maxsplit=1, flags=re.IGNORECASE)[0]
        nome_bruto = re.sub(r"\b\d{8,14}\b", "", nome_bruto).strip(" -|:,;.")
        if nome_bruto:
            return f"{id_fmt} {nome_bruto}".strip()

    # Caso não tenha [ID], limpa rótulos comuns e remove contato/telefone
    t = re.sub(r"^.*?(?:operador|operator|motorista|driver|entregador)\s*[:\-]\s*", "", t, flags=re.IGNORECASE).strip()
    t = re.split(r"(?:[;,]\s*)?(?:contato|telefone|phone|tel)\s*[:\-]?", t, maxsplit=1, flags=re.IGNORECASE)[0]
    t = re.sub(r"\b\d{8,14}\b", "", t).strip(" -|:,;.")
    if not t or re.match(r"^(system|sistema|spx|hub|soc|xpt|none|null|n/a|-|--|0)$", t, re.IGNORECASE):
        return ""
    return t


def _extrair_responsavel_do_bloco(texto_bloco):
    """Extrai nome (com [ID] quando disponível) do motorista/operador de um texto de evento do SPX."""
    if not texto_bloco:
        return ""

    # 1. Formato direto com ID entre colchetes do SPX: "[96032] RANDLER JUNIOR PINHEIRO ARAUJO"
    m_id = re.search(r"(\[\s*\d{3,10}\s*\])\s*([A-ZÀ-ÿ][^;,\n|]{2,70})", texto_bloco)
    if m_id:
        limpo = _limpar_operador_spx(m_id.group(0))
        if limpo:
            return limpo

    # 2. Formato padrão do SPX sem ID: "operador: nome"
    m_op = re.search(r"(?:operador|operator)\s*[:\-]\s*([^;,\n|]{3,80})", texto_bloco, re.IGNORECASE)
    if m_op:
        limpo = _limpar_operador_spx(m_op.group(1))
        if limpo:
            return limpo

    # 3. Outros rótulos comuns (Motorista / Driver / Entregue por / Baixado por)
    padroes = [
        r"(?:motorista|entregador|driver(?:\s*name)?|respons[áa]vel|entregue\s+(?:por|pelo(?:\s+motorista|\s+entregador)?)|delivered\s*by|baixado\s*por|signed\s*by)\s*[:\-]?\s*([^;,\n|]{3,70})",
    ]
    for padrao in padroes:
        m = re.search(padrao, texto_bloco, re.IGNORECASE)
        if m:
            limpo = _limpar_operador_spx(m.group(1))
            if limpo and not re.match(r"^(br\d+|at\d+|sim|não|nao|normal|cliente|destinat[áa]rio|recebedor)$", limpo, re.IGNORECASE):
                return limpo
    return ""


BADGES_NAO_STATUS = {
    "-", "--", "—", "n/a", "none", "null", "nan", "desconhecido", "unknown",
    "live", "uat", "test", "staging", "beta", "dev",
    "entrega", "delivery", "coleta", "pickup", "normal", "express", "spx",
    "português", "portugues", "english",
}


def _eh_status_valido(texto):
    """Retorna False para valores vazios, mascarados (**** / ******) ou badges de interface (ex: LIVE, Entrega)."""
    t = re.sub(r"\s+", " ", str(texto or "").strip())
    if not t:
        return False
    if "*" in t:
        return False
    if t.lower() in BADGES_NAO_STATUS:
        return False
    if not re.search(r"[A-Za-zÀ-ÿ]", t):
        return False
    return True


def _sessao_spx_deslogada(page):
    """Detecta se o SPX redirecionou para tela de login / sessão expirada."""
    url_atual = (page.url or "").lower()
    if any(tok in url_atual for tok in ("login", "signin", "sign-in", "sso.", "accounts.", "/auth")):
        return True
    try:
        tem_form_login = page.evaluate('''() => {
            const pwd = document.querySelector('input[type="password"]');
            if (pwd) {
                const r = pwd.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return true;
            }
            const txt = (document.body && document.body.innerText || '').toLowerCase();
            if ((txt.includes('fazer login') || txt.includes('log in') || txt.includes('sign in')) &&
                (txt.includes('senha') || txt.includes('password') || txt.includes('google'))) {
                return true;
            }
            return false;
        }''')
        return bool(tem_form_login)
    except Exception:
        return False


def _extrair_info_pedido_spx(page, codigo_rastreio):
    """
    Abre os detalhes do pedido no SPX e retorna:
    {
        "logado": bool,
        "categoria": "delivering" | "delivered" | "intercept_return" | "hub_received" | "excecao" | "outro" | "status_desconhecido" | "nao_encontrado",
        "status_bruto": str,
        "responsavel": str,
        "at_atual": str,
        "detalhe_evento": str,
    }
    """
    url = (
        f"https://spx.shopee.com.br/#/orderDetail/{codigo_rastreio}/sender_info"
        f"?originUrl=%2ForderTracking&module=am_hubDeliveryManagement&stationType=AM_HUB"
    )
    try:
        page.set_default_navigation_timeout(60000)
    except Exception:
        pass

    spx_ja_aquecido = "spx.shopee.com.br" in (page.url or "").lower()

    # Se a aba já está aberta em outro orderDetail, passa rapidinho por orderTracking para limpar o DOM anterior do Vue
    if spx_ja_aquecido and "orderdetail" in (page.url or "").lower() and codigo_rastreio.lower() not in (page.url or "").lower():
        try:
            page.goto("https://spx.shopee.com.br/#/orderTracking", wait_until="domcontentloaded")
            page.wait_for_timeout(300)
        except Exception:
            pass

    timeline_carregou = False
    for tentativa in range(1, 3):
        try:
            if tentativa == 1:
                page.goto(url, wait_until="domcontentloaded")
            else:
                if codigo_rastreio.lower() in (page.url or "").lower():
                    page.reload(wait_until="domcontentloaded")
                else:
                    page.goto(url, wait_until="domcontentloaded")
        except Exception as e_nav:
            print(f"[SPX] {codigo_rastreio}: aviso na navegação (tentativa {tentativa}): {e_nav}", file=sys.stderr)

        page.wait_for_timeout(500 if (spx_ja_aquecido and tentativa == 1) else 1500)

        # Checa se a sessão SPX expirou
        if _sessao_spx_deslogada(page):
            print(f"[SPX] {codigo_rastreio}: sessão deslogada detectada (url={page.url})", file=sys.stderr)
            return {"logado": False, "categoria": "nao_logado", "status_bruto": "", "responsavel": "", "at_atual": "", "detalhe_evento": ""}

        # Aguarda a página exibir o código do pedido atual + itens reais da timeline (.timeline-item)
        # (Retorna instantaneamente assim que carregar; timeout alto só evita erro quando o SPX estiver lento)
        try:
            page.wait_for_function(
                "(cod) => (document.body && (document.body.innerText || '').includes(cod)) && document.querySelectorAll('.timeline-item').length > 0",
                arg=codigo_rastreio,
                timeout=35000 if tentativa == 1 else 45000,
            )
            timeline_carregou = True
            break
        except Exception:
            if _sessao_spx_deslogada(page):
                print(f"[SPX] {codigo_rastreio}: redirecionado para login (url={page.url})", file=sys.stderr)
                return {"logado": False, "categoria": "nao_logado", "status_bruto": "", "responsavel": "", "at_atual": "", "detalhe_evento": ""}
            try:
                snip = re.sub(r"\s+", " ", (page.locator("body").inner_text(timeout=2000) or "")).strip()[:180]
            except Exception:
                snip = ""
            print(
                f"[SPX] {codigo_rastreio}: tentativa {tentativa}/2 sem .timeline-item (url={page.url} | body='{snip}')",
                file=sys.stderr,
            )

    page.wait_for_timeout(700 if timeline_carregou else 1000)

    # Re-checa após carregamento (alguns redirecionamentos de SSO acontecem via JS após 2-3s)
    if _sessao_spx_deslogada(page):
        print(f"[SPX] {codigo_rastreio}: redirecionado para login após carregamento (url={page.url})", file=sys.stderr)
        return {"logado": False, "categoria": "nao_logado", "status_bruto": "", "responsavel": "", "at_atual": "", "detalhe_evento": ""}

    dados_dom = page.evaluate(r'''() => {
        const clean = s => (s || '').replace(/\s+/g, ' ').trim();

        // 1. Status oficial no topo (ao lado de "Número de Rastreamento: BR...")
        const headerStatusSelectors = [
            '.order-status', '.status-tag', '.status-tag-icon',
            '[class*="order-status"]', '[class*="orderStatus"]', '[class*="status-text"]'
        ];
        const headerStatuses = [];
        for (const sel of headerStatusSelectors) {
            for (const el of document.querySelectorAll(sel)) {
                // Ignora tags de dentro da timeline para focar no cabeçalho superior
                if (el.closest('.timeline-wrapper, .order-tracking-box')) continue;
                const t = clean(el.innerText);
                if (t && t.length <= 80) headerStatuses.push(t);
            }
        }
        // Fallback: pega ssc-tag no topo da área de conteúdo (ignora sidebar/logo como o badge "LIVE" em x < 220)
        for (const el of document.querySelectorAll('.ssc-tag')) {
            if (el.closest('.timeline-wrapper, .order-tracking-box, aside, nav, [class*="sidebar"], [class*="sider"], [class*="logo"]')) continue;
            const r = el.getBoundingClientRect();
            const t = clean(el.innerText);
            if (r.top > 0 && r.top < 260 && r.left >= 220 && t && t.length <= 50 && !headerStatuses.includes(t)) {
                headerStatuses.push(t);
            }
        }

        // 2. Timeline do Histórico do rastreamento (no SPX: MAIS ANTIGO no topo -> MAIS RECENTE embaixo!)
        const timelineItems = Array.from(document.querySelectorAll('.timeline-wrapper .timeline-item, .order-tracking-box .timeline-item, .timeline-item'));
        const eventosTimeline = timelineItems.map(item => {
            const tagEl = item.querySelector('.status-tag-icon, .ssc-tag');
            const infoSpans = Array.from(item.querySelectorAll('span.info, .info')).map(s => clean(s.innerText)).filter(Boolean);
            const operadorSpan = infoSpans.find(t => /^(operador|operator)\s*:/i.test(t))
                || infoSpans.find(t => /^(motorista|entregador|driver)\s*:/i.test(t))
                || '';
            const mensagemSpan = infoSpans.find(t => /^(mensagem|message)\s*:/i.test(t)) || '';
            const dataEl = item.querySelector('.history-date');
            return {
                statusTag: tagEl ? clean(tagEl.innerText) : '',
                operador: operadorSpan,
                mensagem: mensagemSpan,
                data: dataEl ? clean(dataEl.innerText) : '',
                textoCompleto: clean(item.innerText)
            };
        }).filter(ev => ev.textoCompleto);

        // O evento MAIS RECENTE no SPX é o ÚLTIMO .timeline-item!
        const ultimoEvento = eventosTimeline.length ? eventosTimeline[eventosTimeline.length - 1] : null;

        // 3. Lê pares label -> valor nos formulários da página
        const campos = {};
        const formItems = document.querySelectorAll('.ssc-form-item, .el-form-item, [class*="info-item"], [class*="detail-item"], tr');
        for (const item of formItems) {
            const labelEl = item.querySelector('label, .label, [class*="label"], th');
            const valEl = item.querySelector('.ssc-form-item-content, .value, [class*="content"], [class*="value"], td:last-child');
            if (labelEl && valEl) {
                const k = clean(labelEl.innerText).replace(/:$/, '');
                const v = clean(valEl.innerText);
                if (k && v && k.length < 60 && v.length < 150) {
                    campos[k] = v;
                }
            }
        }

        // 4. Procura código AT atual na página (ex: AT20261216XXXXX ou AT2026121600123)
        const bodyText = document.body ? (document.body.innerText || '') : '';
        const atMatches = bodyText.match(/\bAT20\d{6}[A-Z0-9]{2,16}\b/g) || [];

        return {
            headerStatuses,
            ultimoEvento,
            eventosRecentes: eventosTimeline.slice(-10).reverse(),
            campos,
            atAtual: atMatches.length ? atMatches[0] : '',
            hasTimeline: eventosTimeline.length > 0,
        };
    }''')

    campos = dados_dom.get("campos") or {}
    header_statuses = dados_dom.get("headerStatuses") or []
    ultimo_evento = dados_dom.get("ultimoEvento") or {}
    eventos_recentes = dados_dom.get("eventosRecentes") or []
    at_atual = dados_dom.get("atAtual") or ""

    if not dados_dom.get("hasTimeline") and not campos and not header_statuses:
        return {
            "logado": True,
            "categoria": "nao_encontrado",
            "status_bruto": "Pedido não encontrado no SPX",
            "responsavel": "",
            "at_atual": "",
            "detalhe_evento": "",
        }

    # Extrai status mais recente:
    # 1º: Tag de status do ÚLTIMO item da timeline (ex: "Em entrega", "Entregue", "Hub_Received")
    # 2º: Tag de status no cabeçalho ao lado do código BR
    # 3º: Texto completo do último evento da timeline
    status_bruto = ""
    categoria = None

    for candidato in [
        ultimo_evento.get("statusTag", ""),
        *header_statuses,
        ultimo_evento.get("textoCompleto", ""),
    ]:
        if not candidato or not _eh_status_valido(candidato):
            continue
        cat = _classificar_texto_status(candidato)
        if cat:
            categoria = cat
            status_bruto = candidato[:120]
            break

    if not categoria:
        # Só aceita campos de STATUS do pedido (NUNCA "Estado", que no SPX em PT-BR é o estado/UF mascarado com ****!)
        for k, v in campos.items():
            kl = k.lower().strip()
            if "status" in kl and "estado" not in kl and _eh_status_valido(v):
                cat = _classificar_texto_status(v)
                if cat:
                    categoria = cat
                    status_bruto = v
                    break
                if not status_bruto:
                    status_bruto = v

    if not status_bruto:
        for cand_bruto in [ultimo_evento.get("statusTag", ""), *(header_statuses or [])]:
            if _eh_status_valido(cand_bruto):
                status_bruto = cand_bruto[:120]
                break

    if not categoria:
        # TRAVA DE SEGURANÇA: nunca classifica como "outro" (que recebe na base!) se não conseguiu ler um status real + timeline
        if dados_dom.get("hasTimeline") and _eh_status_valido(status_bruto):
            categoria = "outro"
        else:
            categoria = "status_desconhecido"
            if not status_bruto:
                status_bruto = "Não identificado"

    print(
        f"[SPX] {codigo_rastreio} | hasTimeline={dados_dom.get('hasTimeline')} | header={header_statuses[:3]} | "
        f"ultimoTag='{ultimo_evento.get('statusTag', '')}' | status='{status_bruto}' | cat='{categoria}'",
        file=sys.stderr,
    )

    # Extrai quem está com o pedido (Delivering) ou quem baixou (Delivered)
    responsavel = ""
    if categoria in ("delivering", "delivered"):
        # 1. Prioridade máxima: <span class="info">operador: [543651]AFONSO SOARES DE CARVALHO</span> do evento mais recente!
        for ev in eventos_recentes:
            op = _limpar_operador_spx(ev.get("operador", ""))
            if op:
                responsavel = op
                break
            op_msg = _extrair_responsavel_do_bloco(ev.get("mensagem", "") + "\n" + ev.get("textoCompleto", ""))
            if op_msg:
                responsavel = op_msg
                break

        # 2. Fallback nos campos estruturados da página
        if not responsavel:
            chaves_prioritarias = ["motorista", "driver name", "driver", "entregador", "operador", "operator", "responsável", "responsavel", "baixado por"]
            for chave_alvo in chaves_prioritarias:
                for k, v in campos.items():
                    if chave_alvo in k.lower():
                        limpo = _limpar_operador_spx(v)
                        if limpo:
                            responsavel = limpo
                            break
                if responsavel:
                    break

        print(f"[SPX] {codigo_rastreio} | responsavel='{responsavel}'", file=sys.stderr)

    return {
        "logado": True,
        "categoria": categoria,
        "status_bruto": status_bruto or "Desconhecido",
        "responsavel": responsavel,
        "at_atual": at_atual,
        "detalhe_evento": (ultimo_evento.get("textoCompleto") or "")[:160],
    }


def _abrir_tela_recebimento(page):
    """
    Abre a tela de Tarefa de Recebimento (Entrada -> Recebimento -> singleReceiveNew/RT...).
    Reutiliza a tarefa RT do dia atual quando ainda estiver aberta e ativa o modo 'Receber por pedido'.
    """
    hoje_ymd = datetime.now().strftime("%Y%m%d")

    def _tela_recebimento_pronta():
        try:
            url_now = page.url or ""
            if "singlereceivenew/rt" in url_now.lower():
                if page.get_by_text(re.compile(r"Receber por pedido|Receive by Order|SPX TN", re.IGNORECASE)).first.is_visible(timeout=800):
                    return True
        except Exception:
            pass
        return False

    def _registrar_cache_rt():
        url_now = page.url or ""
        m_rt = re.search(r"singleReceiveNew/(RT\d{8}[A-Z0-9]+)", url_now, re.IGNORECASE)
        if m_rt:
            _CACHE_URL_RECEBIMENTO["data"] = hoje_ymd
            _CACHE_URL_RECEBIMENTO["url"] = url_now

    # 1. Se já temos uma tarefa RT aberta hoje em cache, tenta ir direto nela (+ F5 se travar)
    if _CACHE_URL_RECEBIMENTO.get("data") == hoje_ymd and _CACHE_URL_RECEBIMENTO.get("url"):
        try:
            page.goto(_CACHE_URL_RECEBIMENTO["url"], wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            if not _tela_recebimento_pronta():
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
            if _tela_recebimento_pronta():
                return True
        except Exception:
            pass

    # 2. Abre pelo menu lateral oficial do SPX: Entrada -> Recebimento
    try:
        if "spx.shopee.com.br" not in (page.url or "").lower():
            page.goto("https://spx.shopee.com.br/#/orderTracking", wait_until="domcontentloaded")
            page.wait_for_timeout(2000)

        # Garante que o submenu 'Recebimento' está visível; se não, expande 'Entrada'
        item_recebimento = page.locator(
            "aside :text-is('Recebimento'), nav :text-is('Recebimento'), "
            "[class*='sidebar'] :text-is('Recebimento'), [class*='menu'] :text-is('Recebimento'), "
            "a:text-is('Recebimento'), span:text-is('Recebimento')"
        ).first
        if not item_recebimento.is_visible(timeout=1500):
            menu_entrada = page.locator(
                "aside :text-is('Entrada'), nav :text-is('Entrada'), "
                "[class*='sidebar'] :text-is('Entrada'), [class*='menu'] :text-is('Entrada'), "
                "span:text-is('Entrada')"
            ).first
            menu_entrada.wait_for(state="visible", timeout=15000)
            menu_entrada.click(force=True)
            page.wait_for_timeout(800)

        item_recebimento.wait_for(state="visible", timeout=10000)
        item_recebimento.click(force=True)
    except Exception as e_menu:
        print(f"[SPX REC] Aviso ao clicar em Entrada -> Recebimento: {e_menu}", file=sys.stderr, flush=True)

    # Aguarda abrir a tarefa RT (ou clicar em 'Recebimento unitário' assim que aparecer na tela de Recebimento)
    clicou_unitario = False
    deu_f5_rt = False
    for tentativa_tela in range(30):
        page.wait_for_timeout(700)
        if _tela_recebimento_pronta():
            _registrar_cache_rt()
            return True

        url_low = (page.url or "").lower()

        # Se já navegou para singleReceiveNew/RT... mas ainda está branco após alguns segundos, dá F5
        if not deu_f5_rt and tentativa_tela >= 5 and "singlereceivenew/rt" in url_low:
            deu_f5_rt = True
            try:
                print(f"[SPX REC] Dando F5 na tarefa {page.url}...", file=sys.stderr, flush=True)
                page.reload(wait_until="domcontentloaded")
            except Exception:
                pass
            continue

        # Se está na tela de Recebimento aguardando clicar em 'Recebimento unitário'
        if not clicou_unitario and "singlereceivenew/rt" not in url_low:
            for padrao_btn in (
                r"Recebimento\s+unit[áa]rio",
                r"Single\s+Receiv|Recebimento\s+individual|Individual\s+Receiving",
                r"Criar tarefa de recebimento|Create Receive Task|Nova tarefa",
                r"Continuar|Continue|Iniciar|Start",
            ):
                try:
                    btn_ind = page.locator("button, a").filter(has_text=re.compile(padrao_btn, re.IGNORECASE)).first
                    if btn_ind.count() > 0 and btn_ind.is_visible(timeout=400):
                        btn_ind.click(force=True)
                        clicou_unitario = True
                        print(f"[SPX REC] Clicado botão '{btn_ind.inner_text().strip()}'!", file=sys.stderr, flush=True)
                        break
                except Exception:
                    pass

    if _tela_recebimento_pronta():
        _registrar_cache_rt()
        return True

    print(f"[SPX REC] Não abriu tarefa de recebimento (url atual={page.url})", file=sys.stderr, flush=True)
    return False


def _receber_pacote_na_base(page, codigo_rastreio):
    """Realiza o Recebimento na Base (Hub Receive) no SPX para o pacote informado."""
    if not _abrir_tela_recebimento(page):
        return False, "Tela de Recebimento na Base não abriu (Entrada -> Recebimento)."

    # Garante que o modo 'Receber por pedido' está selecionado (e não 'Manifesto / Motorista / Por TO')
    try:
        btn_por_pedido = page.locator("button, label, span, div[role='radio'], .ssc-radio-button-wrapper").filter(
            has_text=re.compile(r"^\s*(Receber por pedido|Receive by Order)\s*$", re.IGNORECASE)
        ).first
        if btn_por_pedido.count() > 0 and btn_por_pedido.is_visible(timeout=5000):
            btn_por_pedido.click(force=True)
            page.wait_for_timeout(600)
            print("[SPX REC] Modo 'Receber por pedido' selecionado.", file=sys.stderr, flush=True)
    except Exception as e_modo:
        print(f"[SPX REC] Aviso ao selecionar 'Receber por pedido': {e_modo}", file=sys.stderr, flush=True)

    # Aguarda o campo de bipagem 'SPX TN (Número de rastreamento)' ficar visível
    try:
        page.wait_for_function(
            """() => {
                const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'));
                return inputs.some(inp => {
                    if (inp.disabled || inp.readOnly) return false;
                    if (inp.closest('aside, nav, [class*="sidebar"], [class*="sider"]')) return false;
                    const r = inp.getBoundingClientRect();
                    return r.width > 80 && r.height > 18 && r.left >= 200;
                });
            }""",
            timeout=20000,
        )
    except Exception:
        pass
    page.wait_for_timeout(600)

    # Inspeciona todos os inputs visíveis na área principal para escolher o campo EXATO de bipagem do pedido (nunca Busca/Peso/Data!)
    info_inputs = page.evaluate(r"""() => {
        const clean = s => (s || '').replace(/\s+/g, ' ').trim();
        const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'));
        const lista = [];
        inputs.forEach((inp, domIdx) => {
            if (inp.disabled || inp.readOnly) return;
            if (inp.closest('aside, nav, [class*="sidebar"], [class*="sider"]')) return;
            const r = inp.getBoundingClientRect();
            if (r.width < 60 || r.height < 16 || r.left < 180) return;
            const ph = clean(inp.getAttribute('placeholder'));
            const nm = clean(inp.getAttribute('name'));
            const tp = clean(inp.getAttribute('type') || 'text').toLowerCase();
            const formItem = inp.closest('.ssc-form-item, .el-form-item, .ant-form-item, [class*="form-item"], [class*="scan"], [class*="input"]');
            const labelEl = formItem ? formItem.querySelector('label, .label, [class*="label"]') : null;
            const lbl = clean(labelEl ? labelEl.innerText : '');
            const ctxTxt = `${lbl} ${ph} ${nm}`.toLowerCase();
            // Ignora campos de peso, dimensão, data, pesquisa global e número de tarefa
            const ehProibido = /(peso|weight|kg|largura|altura|comprimento|length|width|height|busca|search|data|date|hora|time|placa|plate|motorista|driver)/.test(ctxTxt);
            let score = 0;
            if (ehProibido || tp === 'number') {
                score = -100;
            } else {
                if (/(spx\s*tn|tn\/to|tracking|rastre|waybill|pedido|order|pacote|parcel|awb)/.test(ctxTxt)) score += 100;
                if (/(escaneie|scan|bipar|bipe)/.test(ctxTxt)) score += 60;
                if (/(insira|enter|digite)/.test(ctxTxt)) score += 20;
                if (r.width >= 200) score += 10;
            }
            inp.setAttribute('data-bot-rec-idx', String(domIdx));
            lista.push({ domIdx, ph, lbl, nm, tp, x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), score });
        });
        return lista;
    }""")

    print(f"[SPX REC] Inputs visíveis para {codigo_rastreio}: {info_inputs}", file=sys.stderr, flush=True)

    candidatos_validos = [it for it in (info_inputs or []) if it.get("score", -1) >= 0]
    if not candidatos_validos:
        return False, "Tela de Recebimento na Base não abriu (campo de bipagem não encontrado)."

    candidatos_validos.sort(key=lambda it: (-it["score"], it["y"], it["x"]))
    escolhido = candidatos_validos[0]
    print(f"[SPX REC] Campo escolhido: {escolhido}", file=sys.stderr, flush=True)

    input_rec = page.locator(f"input[data-bot-rec-idx='{escolhido['domIdx']}']").first
    input_rec.click(force=True)
    page.wait_for_timeout(200)
    input_rec.fill("")
    page.wait_for_timeout(150)
    input_rec.fill(codigo_rastreio)
    page.wait_for_timeout(250)

    # Confirma se o valor digitado no campo é realmente o código BR... antes de apertar Enter
    try:
        valor_no_campo = (input_rec.input_value() or "").strip()
        if valor_no_campo.upper() != codigo_rastreio.upper():
            print(f"[SPX REC] Valor no campo divergiu ('{valor_no_campo}' != '{codigo_rastreio}'), redigitando...", file=sys.stderr, flush=True)
            input_rec.click(force=True)
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            page.keyboard.type(codigo_rastreio, delay=30)
            page.wait_for_timeout(250)
    except Exception:
        pass

    # Conta quantas vezes o código já aparece na tabela 'Received' antes de bipar (evita falso positivo se já foi bipado hoje)
    qtd_antes = 0
    try:
        qtd_antes = page.locator(f"td:has-text('{codigo_rastreio}'), tr:has-text('{codigo_rastreio}'), div.cell:has-text('{codigo_rastreio}')").count()
    except Exception:
        pass

    input_rec.press("Enter")

    # Aguarda até 10s confirmando se apareceu erro ou se entrou uma NOVA linha do código na tabela 'Received'
    erro_toast = ""
    recebido_confirmado = False
    for iter_rec in range(20):
        page.wait_for_timeout(500)
        try:
            toast = page.locator(".ssc-toast, .el-message, .ssc-message, .ant-message-notice").filter(
                has_text=re.compile(r"erro|fail|já|already|cannot|não pode|nao pode|inválid|invalid|not found|não encontrado", re.IGNORECASE)
            ).first
            if toast.count() > 0 and toast.is_visible(timeout=200):
                erro_toast = toast.inner_text().strip()
                if erro_toast:
                    break
        except Exception:
            pass
        try:
            qtd_agora = page.locator(f"td:has-text('{codigo_rastreio}'), tr:has-text('{codigo_rastreio}'), div.cell:has-text('{codigo_rastreio}')").count()
            if qtd_agora > qtd_antes:
                recebido_confirmado = True
                break
        except Exception:
            pass
        # Se já existia na lista de hoje e após 3s não deu nenhum erro, considera recebido
        if qtd_antes > 0 and iter_rec >= 6:
            recebido_confirmado = True
            break

    if erro_toast:
        print(f"[SPX REC] Erro retornado pelo SPX ao receber {codigo_rastreio}: {erro_toast}", file=sys.stderr, flush=True)
        return False, erro_toast

    if not recebido_confirmado:
        try:
            toast_ok = page.locator(".ssc-toast, .el-message, .ssc-message, .ant-message-notice").filter(
                has_text=re.compile(r"sucesso|success|recebido|received", re.IGNORECASE)
            ).first
            if toast_ok.count() > 0 and toast_ok.is_visible(timeout=500):
                recebido_confirmado = True
        except Exception:
            pass

    if not recebido_confirmado:
        return False, "O pacote não apareceu na lista de recebidos após bipar no SPX."

    return True, "OK"


def _criar_at_para_codigos(page, codigos_elegiveis):
    """
    Cria UMA tarefa de atribuição (AT) contendo todos os códigos elegíveis do lote.
    Retorna: (at_code, set_aceitos, dict_erros_por_codigo)
    """
    aceitos = set()
    erros = {}

    if not codigos_elegiveis:
        return None, aceitos, erros

    page.goto("https://spx.shopee.com.br/#/delivery-assignment/list", wait_until="domcontentloaded")
    page.wait_for_timeout(1200)

    btn_criar_at = page.locator("button", has_text=re.compile(r"Criar tarefa de atribuição|Create Assignment Task", re.IGNORECASE)).first
    btn_criar_at.wait_for(state="visible", timeout=40000)
    btn_criar_at.click()
    page.wait_for_timeout(1500)

    # Prioriza o botão Enviar/Confirmar dentro do modal aberto por "Criar tarefa de atribuição"
    btn_enviar = page.locator(
        ".ssc-dialog button, .ssc-modal button, .el-dialog button, [role='dialog'] button, "
        "button.ssc-react-button-primary, button.ssc-btn-type-primary"
    ).filter(
        has_text=re.compile(r"^\s*(Enviar|Submit|Confirmar|Confirm)\s*$", re.IGNORECASE)
    ).last
    btn_enviar.wait_for(state="visible", timeout=20000)
    btn_enviar.click(force=True)

    input_new_order = page.locator(
        "input[placeholder='Por favor, escaneie ou insira SPX TN/TO'], "
        "input[placeholder*='SPX TN' i], "
        "input[placeholder*='escaneie' i]"
    ).first
    input_new_order.wait_for(state="visible", timeout=35000)

    for codigo in codigos_elegiveis:
        try:
            input_new_order.fill("")
            input_new_order.fill(codigo)
            input_new_order.press("Enter")

            erro_toast = ""
            esta_na_tabela = False
            # Aguarda até 12s o pacote aparecer na tabela ou surgir toast de erro (sai logo que responder)
            for _ in range(24):
                page.wait_for_timeout(500)
                for seletor in ("td", "tr", "div.cell"):
                    try:
                        if page.locator(f"{seletor}:has-text('{codigo}')").count() > 0:
                            esta_na_tabela = True
                            break
                    except Exception:
                        pass
                if esta_na_tabela:
                    break
                try:
                    toast = page.locator(".ssc-toast, .el-message, .ssc-message").filter(
                        has_text=re.compile(r"erro|fail|já|already|cannot|não pode|nao pode|vinculado|invalid", re.IGNORECASE)
                    ).first
                    if toast.count() > 0 and toast.is_visible(timeout=200):
                        erro_toast = toast.inner_text().strip()
                        if erro_toast:
                            break
                except Exception:
                    pass

            if esta_na_tabela:
                aceitos.add(codigo)
            else:
                erros[codigo] = erro_toast or "Shopee não adicionou este pacote na AT."
        except Exception as e_cod:
            erros[codigo] = f"Erro ao bipar na AT: {e_cod}"

    if not aceitos:
        return None, aceitos, erros

    def _capturar_codigo_at():
        padrao_at = r"\bAT20\d{6}[A-Z0-9]{2,16}\b"
        # 1. Tenta na URL atual (ex: .../delivery-assignment/detail/AT20261216...)
        m_url = re.search(padrao_at, page.url or "")
        if m_url:
            return m_url.group(0)
        # 2. Tenta no rótulo "ID de tarefa atribuída:"
        try:
            txt_tarefa = page.locator("span", has_text=re.compile(r"ID de tarefa atribuída|Assignment Task ID", re.IGNORECASE)).locator("..").first.inner_text()
            m_at = re.search(padrao_at, txt_tarefa)
            if m_at:
                return m_at.group(0)
        except Exception:
            pass
        # 3. Tenta no texto visível da página
        try:
            body_txt = page.locator("body").inner_text()
            m_body = re.search(padrao_at, body_txt)
            if m_body:
                return m_body.group(0)
        except Exception:
            pass
        # 4. Fallback no HTML completo
        ats = re.findall(padrao_at, page.content())
        return ats[0] if ats else None

    # Captura ANTES de clicar em Concluído (enquanto ainda está dentro da tela da AT)
    at_code = _capturar_codigo_at()

    btn_concluido = page.locator("button", has_text=re.compile(r"Concluído|Complete|Finish", re.IGNORECASE)).first
    btn_concluido.wait_for(state="visible", timeout=15000)
    btn_concluido.click()
    page.wait_for_timeout(1200)

    # Clica no botão "Confirmar" do modal de confirmação após clicar em Concluído
    confirmou_modal = False
    seletores_confirmar = [
        ".ssc-dialog button, .ssc-modal button, .el-dialog button, .el-message-box button, [role='dialog'] button, .ant-modal button",
        "button.ssc-react-button-primary, button.ssc-btn-type-primary, button.el-button--primary",
        "button",
    ]
    regex_confirmar = re.compile(r"^\s*(Confirmar|Confirm|Sim|Yes|OK)\s*$", re.IGNORECASE)
    for tentativa_conf in range(12):
        for sel_conf in seletores_confirmar:
            try:
                cand_conf = page.locator(sel_conf).filter(has_text=regex_confirmar)
                qtd_c = cand_conf.count()
                for idx_c in range(qtd_c - 1, -1, -1):
                    btn_c = cand_conf.nth(idx_c)
                    if btn_c.is_visible(timeout=200):
                        btn_c.click(force=True)
                        confirmou_modal = True
                        print(f"[SPX AT] Botão 'Confirmar' clicado após Concluído (AT={at_code}).", file=sys.stderr, flush=True)
                        break
            except Exception:
                pass
            if confirmou_modal:
                break
        if confirmou_modal:
            break
        page.wait_for_timeout(500)

    page.wait_for_timeout(2500 if confirmou_modal else 1500)

    # Caso só apareça depois de concluir/confirmar, captura também após o clique
    if not at_code:
        at_code = _capturar_codigo_at()

    return at_code, aceitos, erros


def _preparar_itens_entrada(entradas):
    itens_entrada = []
    codigos_vistos = set()

    for idx, entrada in enumerate(entradas, 1):
        entrada_str = str(entrada or "").strip()
        if not entrada_str:
            continue

        # Aceita tanto código BR... direto quanto caminho de arquivo de imagem
        cod_direto = _normalizar_codigo_br(entrada_str) if not os.path.exists(entrada_str) else None
        if cod_direto:
            if cod_direto in codigos_vistos:
                continue
            codigos_vistos.add(cod_direto)
            itens_entrada.append({"idx": idx, "codigo": cod_direto, "erro_leitura": None})
        else:
            cod_lido = extrair_codigo_barras(entrada_str)
            if not cod_lido:
                itens_entrada.append({
                    "idx": idx,
                    "codigo": None,
                    "erro_leitura": f"❌ *Foto {idx}:* Não consegui ler o código de barras (`BR...`). Tire uma foto mais nítida/reta ou envie o código digitado.",
                })
            elif cod_lido not in codigos_vistos:
                codigos_vistos.add(cod_lido)
                itens_entrada.append({"idx": idx, "codigo": cod_lido, "erro_leitura": None})

    codigos_validos = [it["codigo"] for it in itens_entrada if it["codigo"]]
    return itens_entrada, codigos_validos


def _executar_lote_na_pagina(page, codigos_validos, contexto=None):
    resultados = {}
    elegiveis_at = []
    origem_elegivel = {}
    info_por_codigo = {}
    ctx = contexto or {}
    chat_id_ctx = str(ctx.get("chat_id") or "")
    remetente_ctx = str(ctx.get("remetente") or "")
    agora = time.time()

    # Limpa entradas expiradas do cache de ATs recentes
    for cod_k in list(_CACHE_ATS_RECENTES.keys()):
        if (agora - _CACHE_ATS_RECENTES[cod_k]["ts"]) > JANELA_DEDUP_AT_SEGUNDOS:
            _CACHE_ATS_RECENTES.pop(cod_k, None)

    for codigo in codigos_validos:
        t_item = time.time()
        # Se acabamos de criar uma AT para este mesmo pacote nos últimos 5 minutos (ex: foto reenviada/HD), reutiliza sem duplicar!
        cached_at = _CACHE_ATS_RECENTES.get(codigo)
        if cached_at and cached_at.get("at"):
            print(f"[SPX] {codigo}: AT recente em cache ({cached_at['at']}), evitando duplicação.", file=sys.stderr, flush=True)
            resultados[codigo] = {
                "ok": True,
                "linha": cached_at["at"],
            }
            registrar_evento_at_bot(
                codigo_br=codigo,
                status_spx="Cache_AT",
                categoria="cache_at",
                acao="AT reutilizada (cache 5m)",
                at_gerada=cached_at["at"],
                chat_id=chat_id_ctx,
                remetente=remetente_ctx,
                tempo_s=round(time.time() - t_item, 2),
            )
            continue

        info = _extrair_info_pedido_spx(page, codigo)
        info_por_codigo[codigo] = info

        if not info.get("logado", True):
            registrar_evento_at_bot(
                codigo_br=codigo,
                status_spx="Sessao_Expirada",
                categoria="nao_logado",
                acao="Bloqueado (login expirado)",
                erro="Sessão SPX expirada",
                chat_id=chat_id_ctx,
                remetente=remetente_ctx,
                tempo_s=round(time.time() - t_item, 2),
            )
            return None, None, "🔒 *Sessão da Shopee SPX expirada!* Faça login novamente no perfil do bot (`C:\\PerfilBotShopee`) e tente novamente."

        cat = info["categoria"]
        status_bruto = info["status_bruto"]
        responsavel = info["responsavel"]

        if cat == "nao_encontrado":
            resultados[codigo] = {
                "ok": False,
                "linha": f"⚠️ `{codigo}`\nNão encontrado no SPX. Confira o código.",
            }
            registrar_evento_at_bot(codigo, status_bruto, cat, "Não encontrado", erro="Não encontrado no SPX", chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

        elif cat == "status_desconhecido":
            resultados[codigo] = {
                "ok": False,
                "linha": f"⚠️ `{codigo}`\nNão consegui confirmar o status real no SPX (nenhuma ação executada por segurança). Confira no SPX.",
            }
            registrar_evento_at_bot(codigo, status_bruto, cat, "Ignorado por segurança", erro="Status não confirmado", chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

        elif cat == "delivering":
            quem = f"*{responsavel}*" if responsavel else "*(motorista não identificado no SPX)*"
            resultados[codigo] = {
                "ok": True,
                "linha": f"🚚 `{codigo}`\nNo app de {quem}",
            }
            registrar_evento_at_bot(codigo, status_bruto, cat, "Informado em rota", responsavel=responsavel, chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

        elif cat == "delivered":
            quem = f"*{responsavel}*" if responsavel else "*(responsável não identificado no SPX)*"
            resultados[codigo] = {
                "ok": True,
                "linha": f"✅ `{codigo}`\nBaixado por {quem}",
            }
            registrar_evento_at_bot(codigo, status_bruto, cat, "Informado baixado", responsavel=responsavel, chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

        elif cat == "intercept_return":
            resultados[codigo] = {
                "ok": True,
                "linha": f"↩️ `{codigo}`\n*Intercept / Return ({status_bruto}):* *DEVOLVER NA BASE!* Não entregar.",
            }
            registrar_evento_at_bot(codigo, status_bruto, cat, "Orientado devolver na base", chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

        elif cat == "excecao":
            resultados[codigo] = {
                "ok": False,
                "linha": f"⛔ `{codigo}`\n*Status em exceção ({status_bruto}):* encaminhar para tratamento manual da base.",
            }
            registrar_evento_at_bot(codigo, status_bruto, cat, "Exceção manual", chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

        elif cat == "hub_received":
            elegiveis_at.append(codigo)
            origem_elegivel[codigo] = "Hub_Received"

        else:
            # Qualquer outro status -> Receber na base e depois criar AT
            ok_rec, msg_rec = _receber_pacote_na_base(page, codigo)
            if ok_rec:
                elegiveis_at.append(codigo)
                origem_elegivel[codigo] = f"Recebido na base (era: {status_bruto})"
            else:
                resultados[codigo] = {
                    "ok": False,
                    "linha": f"⚠️ `{codigo}`\nStatus *{status_bruto}* — falha ao receber na base: {msg_rec}",
                }
                registrar_evento_at_bot(codigo, status_bruto, cat, "Falha ao receber na base", erro=msg_rec, chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=round(time.time() - t_item, 2))

    # 2. Cria UMA única AT agrupando todos os pacotes elegíveis deste envio
    at_criada = None
    if elegiveis_at:
        t_at = time.time()
        at_code, aceitos, erros_at = _criar_at_para_codigos(page, elegiveis_at)
        dur_at = round(time.time() - t_at, 2)
        if at_code and aceitos:
            at_criada = at_code
        for codigo in elegiveis_at:
            info_c = info_por_codigo.get(codigo) or {}
            st_c = info_c.get("status_bruto", "")
            cat_c = info_c.get("categoria", "")
            acao_base = "AT criada (recebido na base)" if "Recebido na base" in origem_elegivel.get(codigo, "") else "AT criada (Hub_Received)"
            if codigo in aceitos:
                if at_code:
                    _CACHE_ATS_RECENTES[codigo] = {"at": at_code, "ts": time.time()}
                    resultados[codigo] = {
                        "ok": True,
                        "na_at": True,
                        "linha": at_code,
                    }
                    registrar_evento_at_bot(codigo, st_c, cat_c, acao_base, at_gerada=at_code, chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=dur_at)
                else:
                    resultados[codigo] = {
                        "ok": False,
                        "linha": f"⚠️ `{codigo}`\nAdicionado à AT, mas não consegui ler o código da AT na tela. Verifique no SPX.",
                    }
                    registrar_evento_at_bot(codigo, st_c, cat_c, "AT sem código lido", erro="Código AT não capturado", chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=dur_at)
            else:
                motivo_err = erros_at.get(codigo, "Recusado pelo SPX.")
                resultados[codigo] = {
                    "ok": False,
                    "linha": f"⚠️ `{codigo}`\nNão foi possível incluir na AT: {motivo_err}",
                }
                registrar_evento_at_bot(codigo, st_c, cat_c, "Falha ao incluir na AT", erro=motivo_err, chat_id=chat_id_ctx, remetente=remetente_ctx, tempo_s=dur_at)

    return resultados, at_criada, None


def _formatar_resposta_lote(itens_entrada, resultados, at_criada):
    avisos_extras = []
    algum_sucesso = bool(at_criada)
    for it in itens_entrada:
        if it["erro_leitura"]:
            avisos_extras.append(it["erro_leitura"])
        else:
            res = resultados.get(it["codigo"])
            if not res:
                continue
            if res.get("na_at"):
                continue
            if res.get("ok"):
                algum_sucesso = True
            avisos_extras.append(res["linha"])

    if at_criada and not avisos_extras:
        return True, at_criada

    if at_criada and avisos_extras:
        bloco_avisos = (
            avisos_extras[0]
            if len(avisos_extras) == 1
            else "\n\n".join(f"*{i}.* {b}" for i, b in enumerate(avisos_extras, 1))
        )
        return True, f"{at_criada}\n---SEPARAR_MSG---\n{bloco_avisos}"

    if len(avisos_extras) == 1:
        return algum_sucesso, avisos_extras[0]

    cabecalho = f"📦 *Verificação Shopee ({len(itens_entrada)} item(ns)):*\n"
    corpo = "\n\n".join(f"*{i}.* {b}" for i, b in enumerate(avisos_extras, 1))
    return algum_sucesso, f"{cabecalho}\n{corpo}"


def processar_lote_shopee(entradas):
    """
    Processa 1 ou várias entradas (caminhos de imagens ou códigos BR... digitados)
    em UMA única sessão do Playwright.
    Retorna: (sucesso_geral: bool, mensagem_formatada_whatsapp: str)
    """
    itens_entrada, codigos_validos = _preparar_itens_entrada(entradas)
    if not codigos_validos:
        linhas_erro = [it["erro_leitura"] for it in itens_entrada if it["erro_leitura"]]
        return False, "\n".join(linhas_erro) or "❌ Nenhum código de barras `BR...` foi identificado nas imagens."

    with sync_playwright() as p:
        try:
            with sessao_shopee(p, user_data_dir=USER_DATA_DIR, headless_fallback=MODO_HEADLESS_SHOPEE) as page:
                try:
                    page.on("dialog", lambda d: d.accept())
                except Exception:
                    pass
                resultados, at_criada, erro_sessao = _executar_lote_na_pagina(page, codigos_validos)
                if erro_sessao:
                    return False, erro_sessao
        except Exception as e:
            return False, f"❌ Erro no robô Shopee AT: {e}"

    return _formatar_resposta_lote(itens_entrada, resultados, at_criada)


def iniciar_worker_persistente(porta=3002, idle_segundos=900):
    """
    Mantém 1 aba headless ultra-leve da Shopee SPX aquecida na memória (orderTracking),
    respondendo cada consulta em ~2-4 segundos via HTTP local (127.0.0.1:3002).
    Fecha o navegador automaticamente após `idle_segundos` sem uso (0 MB em repouso)
    e reabre sob demanda na próxima solicitação.
    """
    job_queue = queue.Queue()
    estado = {"navegador_ativo": False}

    def _playwright_loop():
        pw = None
        ctx_sessao = None
        page = None

        def _fechar_navegador():
            nonlocal pw, ctx_sessao, page
            if ctx_sessao is not None:
                try:
                    ctx_sessao.__exit__(None, None, None)
                except Exception:
                    pass
                ctx_sessao = None
            page = None
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
                pw = None
            if estado["navegador_ativo"]:
                estado["navegador_ativo"] = False
                print("[SPX WORKER] 💤 Navegador SPX fechado (modo repouso).", file=sys.stderr, flush=True)

        def _garantir_pagina():
            nonlocal pw, ctx_sessao, page
            if page is not None:
                try:
                    if not page.is_closed():
                        return page
                except Exception:
                    pass
                _fechar_navegador()

            modo_txt = "headless (invisível)" if MODO_HEADLESS_SHOPEE else "visível"
            print(f"[SPX WORKER] 🚀 Abrindo sessão {modo_txt} persistente do SPX...", file=sys.stderr, flush=True)
            pw = sync_playwright().start()
            ctx_sessao = sessao_shopee(pw, user_data_dir=USER_DATA_DIR, headless_fallback=MODO_HEADLESS_SHOPEE)
            page = ctx_sessao.__enter__()
            try:
                page.on("dialog", lambda d: d.accept())
            except Exception:
                pass
            try:
                page.set_default_navigation_timeout(60000)
                page.goto("https://spx.shopee.com.br/#/orderTracking", wait_until="domcontentloaded")
                page.wait_for_timeout(3000)
            except Exception as e_warm:
                print(f"[SPX WORKER] ⚠️ Aviso no pré-aquecimento: {e_warm}", file=sys.stderr, flush=True)
            estado["navegador_ativo"] = True
            print(f"[SPX WORKER] ✅ SPX pronto e aquecido! (url={page.url})", file=sys.stderr, flush=True)
            return page

        # Pré-aquece o SPX logo ao iniciar para que até a 1ª mensagem já seja rápida
        try:
            _garantir_pagina()
        except Exception as e_init:
            print(f"[SPX WORKER] ⚠️ Falha no pré-aquecimento inicial (tentará novamente no 1º pedido): {e_init}", file=sys.stderr, flush=True)
            _fechar_navegador()

        while True:
            try:
                timeout_q = idle_segundos if estado["navegador_ativo"] else None
                job = job_queue.get(timeout=timeout_q)
            except queue.Empty:
                _fechar_navegador()
                continue

            if job is None:
                _fechar_navegador()
                break

            acao = job.get("acao")
            if acao == "fechar":
                _fechar_navegador()
                job["resultado"] = (True, "Navegador fechado")
                job["evento"].set()
                continue

            entradas = job.get("entradas") or []
            contexto_job = job.get("contexto") or {}
            t0 = time.time()
            try:
                itens_entrada, codigos_validos = _preparar_itens_entrada(entradas)
                if not codigos_validos:
                    linhas_erro = [it["erro_leitura"] for it in itens_entrada if it["erro_leitura"]]
                    msg_err = "\n".join(linhas_erro) or "❌ Nenhum código de barras `BR...` foi identificado nas imagens."
                    job["resultado"] = (False, msg_err, round(time.time() - t0, 2))
                    job["evento"].set()
                    continue

                # Tenta com a página aquecida; se o navegador morreu no meio, reabre 1x e refaz
                sucesso_exec = False
                for tent in range(2):
                    try:
                        pg = _garantir_pagina()
                        resultados, at_criada, erro_sessao = _executar_lote_na_pagina(pg, codigos_validos, contexto=contexto_job)
                        if erro_sessao:
                            job["resultado"] = (False, erro_sessao, round(time.time() - t0, 2))
                        else:
                            ok_f, msg_f = _formatar_resposta_lote(itens_entrada, resultados, at_criada)
                            job["resultado"] = (ok_f, msg_f, round(time.time() - t0, 2))
                        sucesso_exec = True
                        break
                    except Exception as e_pg:
                        print(f"[SPX WORKER] ⚠️ Erro na página (tentativa {tent + 1}/2): {e_pg}", file=sys.stderr, flush=True)
                        _fechar_navegador()
                        if tent == 1:
                            job["resultado"] = (False, f"❌ Erro no robô Shopee AT: {e_pg}", round(time.time() - t0, 2))

                if not sucesso_exec and "resultado" not in job:
                    job["resultado"] = (False, "❌ Falha inesperada no worker Shopee.", round(time.time() - t0, 2))
            except Exception as e_outer:
                job["resultado"] = (False, f"❌ Erro no robô Shopee AT: {e_outer}", round(time.time() - t0, 2))
            finally:
                job["evento"].set()

    thread_pw = threading.Thread(target=_playwright_loop, daemon=True)
    thread_pw.start()

    class _WorkerHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _responder_json(self, status_code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._responder_json(200, {"ok": True, "navegador_ativo": estado["navegador_ativo"]})
            else:
                self._responder_json(404, {"error": "not found"})

        def do_POST(self):
            tam = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(tam) if tam > 0 else b"{}"
            try:
                dados = json.loads(raw.decode("utf-8"))
            except Exception:
                dados = {}

            if self.path == "/fechar":
                ev = threading.Event()
                job = {"acao": "fechar", "evento": ev}
                job_queue.put(job)
                ev.wait(timeout=30)
                self._responder_json(200, {"ok": True})
                return

            if self.path == "/processar":
                entradas = dados.get("entradas") or []
                contexto_req = {
                    "chat_id": dados.get("chatId") or dados.get("chat_id") or "",
                    "remetente": dados.get("remetente") or "",
                }
                ev = threading.Event()
                job = {"acao": "processar", "entradas": entradas, "contexto": contexto_req, "evento": ev}
                job_queue.put(job)
                if not ev.wait(timeout=300):
                    self._responder_json(504, {"sucesso": False, "resposta": "❌ Timeout ao consultar SPX."})
                    return
                ok_res, msg_res, tempo_s = job.get("resultado", (False, "❌ Sem resposta.", 0.0))
                self._responder_json(200, {"sucesso": ok_res, "resposta": msg_res, "tempo_s": tempo_s})
                return

            self._responder_json(404, {"error": "not found"})

    servidor = ThreadingHTTPServer(("127.0.0.1", porta), _WorkerHandler)
    print(f"[SPX WORKER] ⚡ Servidor local rodando em http://127.0.0.1:{porta} (auto-sleep: {idle_segundos}s)", file=sys.stderr, flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        job_queue.put(None)
        servidor.server_close()


def gerar_at_shopee(codigo_rastreio):
    """Mantém compatibilidade com botTelegram.py para chamadas de código único."""
    return processar_lote_shopee([codigo_rastreio])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        porta_arg = 3002
        idle_arg = 900
        if "--port" in sys.argv:
            try:
                porta_arg = int(sys.argv[sys.argv.index("--port") + 1])
            except Exception:
                pass
        if "--idle" in sys.argv:
            try:
                idle_arg = int(sys.argv[sys.argv.index("--idle") + 1])
            except Exception:
                pass
        iniciar_worker_persistente(porta=porta_arg, idle_segundos=idle_arg)
    elif len(sys.argv) > 1:
        sucesso, msg = processar_lote_shopee(sys.argv[1:])
        print(msg)
    else:
        print("Forneça um ou mais caminhos de imagem (ou códigos BR...) como argumento, ou --worker.")
