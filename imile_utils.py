import os
import re
import time
import urllib.request
from contextlib import contextmanager
from dotenv import load_dotenv

try:
    import msvcrt
except ImportError:
    msvcrt = None

DIRETORIO_UTILS = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(DIRETORIO_UTILS, ".env"))

IMILE_CDP_URL = os.getenv("IMILE_CDP_URL", "http://127.0.0.1:9222").strip()
IMILE_MASTER_USER = os.getenv("IMILE_MASTER_USER", "21011500301").strip()
IMILE_MASTER_BASES = {
    b.strip().upper()
    for b in os.getenv("IMILE_MASTER_BASES", "JML,ITR,SNB").split(",")
    if b.strip()
}
IMILE_LOCK_FILE = os.path.join(DIRETORIO_UTILS, ".imile_sessao.lock")
SHOPEE_LOCK_FILE = os.path.join(DIRETORIO_UTILS, ".shopee_sessao.lock")


def cdp_disponivel(cdp_url=None, timeout=1.5) -> bool:
    """Verifica rapidamente se o Chrome permanente dos bots está aberto na porta CDP."""
    url_base = (cdp_url or IMILE_CDP_URL).rstrip("/")
    try:
        with urllib.request.urlopen(f"{url_base}/json/version", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def usa_sessao_compartilhada(sigla) -> bool:
    sigla_norm = str(sigla or "").strip().upper()
    return bool(sigla_norm) and (sigla_norm in IMILE_MASTER_BASES) and cdp_disponivel()


@contextmanager
def _lock_sessao_imile(timeout=600):
    """
    Trava entre processos/threads para evitar que dois robôs troquem a base
    simultaneamente na mesma guia do Chrome permanente.
    """
    if msvcrt is None:
        yield
        return

    os.makedirs(DIRETORIO_UTILS, exist_ok=True)
    f = open(IMILE_LOCK_FILE, "a+b")
    f.seek(0)
    if os.path.getsize(IMILE_LOCK_FILE) == 0:
        f.write(b"0")
        f.flush()

    inicio = time.time()
    travado = False
    aviso_mostrado = False
    try:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                travado = True
                break
            except OSError:
                if not aviso_mostrado:
                    print("⏳ Outro robô está usando a guia permanente da iMile. Aguardando a vez...")
                    aviso_mostrado = True
                if time.time() - inicio > timeout:
                    raise TimeoutError("Tempo esgotado aguardando liberação da guia permanente da iMile.")
                time.sleep(1.5)
        yield
    finally:
        if travado:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        try:
            f.close()
        except Exception:
            pass


def _esta_na_tela_login(page) -> bool:
    try:
        url = (page.url or "").lower()
        if "ds-login.imile.com" in url or "/login" in url:
            return True
        if page.locator('input[type="password"]').first.is_visible(timeout=800):
            return True
    except Exception:
        pass
    return False


def _fechar_popups_imile(page):
    try:
        btn_close = page.locator('.close-icon').first
        if btn_close.is_visible(timeout=1200):
            btn_close.click(force=True)
            page.wait_for_timeout(500)
    except Exception:
        pass


def login_imile(page, usuario, senha, timeout_2fa=180):
    """
    Realiza o login no portal da iMile (se já não estiver logado em ds.imile.com).
    Se houver verificação em duas etapas, aguarda a conclusão na janela aberta.
    """
    url_atual = (page.url or "").lower()
    if "ds.imile.com" in url_atual and not _esta_na_tela_login(page):
        print("✅ Sessão iMile já está logada! Pulando login.")
        _fechar_popups_imile(page)
        return

    print("Acessando o portal iMile...")
    page.goto("https://ds-login.imile.com/", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)

    # Caso redirecione automaticamente porque os cookies ainda estão válidos
    if "ds.imile.com" in (page.url or "").lower() and not _esta_na_tela_login(page):
        print("✅ Cookies válidos! Sessão iMile restaurada automaticamente.")
        _fechar_popups_imile(page)
        return

    page.fill('input[type="text"]', str(usuario or ""))
    page.fill('input[type="password"]', str(senha or ""))
    page.get_by_role("button", name=re.compile(r"^\s*(登录|Conecte-se|Login|Entrar)\s*$", re.IGNORECASE)).first.click()

    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(5000)

    # Se caiu na verificação em 2 etapas, aguarda o usuário concluir na janela aberta
    if _esta_na_tela_login(page):
        print("⚠️ Verificação em 2 etapas detectada! Conclua o código na janela do Chrome da iMile...")
        limite = time.time() + timeout_2fa
        while time.time() < limite:
            if "ds.imile.com" in (page.url or "").lower() and not _esta_na_tela_login(page):
                break
            page.wait_for_timeout(1500)
        if _esta_na_tela_login(page):
            raise TimeoutError("Tempo esgotado aguardando conclusão da verificação em 2 etapas na iMile.")

    _fechar_popups_imile(page)
    page.wait_for_timeout(2000)
    print("Login na iMile realizado com sucesso.")


ALIASES_BASE_IMILE = {}


def _padrao_base_imile(sigla_alvo: str):
    siglas = ALIASES_BASE_IMILE.get(sigla_alvo.upper(), [sigla_alvo.upper()])
    grupo = "|".join(re.escape(s) for s in siglas)
    return re.compile(rf"DS\s+(?:{grupo})\s*\|\s*BRA", re.IGNORECASE)


def _ler_base_atual_topo(page) -> str:
    """Lê o texto do seletor de base no topo da tela (ex: 'DS JML | BRA')."""
    try:
        loc = page.locator(
            '.ProTopbar-ActionItem-text',
            has_text=re.compile(r"DS\s+[A-Z0-9]{2,5}\s*\|\s*BRA", re.IGNORECASE),
        ).first
        if loc.is_visible(timeout=1500):
            return (loc.inner_text() or "").strip()
    except Exception:
        pass

    try:
        return page.evaluate(r'''() => {
            const regex = /DS\s+[A-Z0-9]{2,5}\s*\|\s*BRA/i;
            const candidates = Array.from(document.querySelectorAll('div, span, button, a, p'));
            let melhor = null;
            for (const el of candidates) {
                const txt = (el.innerText || '').trim();
                if (!txt || txt.length > 40 || !regex.test(txt)) continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0 || rect.top < 0 || rect.top > 110) continue;
                if (!melhor || txt.length < melhor.txt.length) {
                    melhor = { txt, top: rect.top };
                }
            }
            return melhor ? melhor.txt : "";
        }''') or ""
    except Exception:
        return ""


def _clicar_seletor_base_topo(page) -> bool:
    """Abre o dropdown de troca de base no cabeçalho (ex: 'DS JML | BRA') com clique real de mouse."""
    regex_qualquer_base = re.compile(r"DS\s+[A-Z0-9]{2,5}\s*\|\s*BRA", re.IGNORECASE)

    # Se o dropdown já estiver aberto, não clica novamente para não fechá-lo
    try:
        if page.locator('li[role="menuitem"]', has_text=regex_qualquer_base).first.is_visible(timeout=500):
            return True
    except Exception:
        pass

    try:
        loc = page.locator('.ProTopbar-ActionItem-text', has_text=regex_qualquer_base).first
        if loc.is_visible(timeout=3000):
            # Move o mouse para longe primeiro para resetar estado de hover/popover do MUI
            page.mouse.move(10, 10)
            page.wait_for_timeout(300)
            box = loc.bounding_box()
            if box:
                page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            else:
                loc.click()
            return True
    except Exception:
        pass

    try:
        loc = page.get_by_text(regex_qualquer_base).first
        if loc.is_visible(timeout=3000):
            page.mouse.move(10, 10)
            page.wait_for_timeout(300)
            loc.click()
            return True
    except Exception:
        pass
    return False


def trocar_base_imile(page, sigla):
    """
    Troca a base ativa no topo do portal ds.imile.com (ex.: 'DS ITR | BRA',
    'DS JML | BRA', 'DS SBN | BRA') sem precisar refazer login.
    """
    sigla_alvo = str(sigla or "").strip().upper()
    if not sigla_alvo:
        return

    # Fecha qualquer modal/drawer aberto antes de acessar o cabeçalho
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
    except Exception:
        pass

    # Garante que estamos no portal ds.imile.com com o cabeçalho visível
    if "ds.imile.com" not in (page.url or "").lower():
        page.goto("https://ds.imile.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

    _fechar_popups_imile(page)

    padrao_alvo = _padrao_base_imile(sigla_alvo)

    # Aguarda o seletor de base aparecer no cabeçalho
    base_atual = ""
    for _ in range(10):
        base_atual = _ler_base_atual_topo(page)
        if base_atual:
            break
        page.wait_for_timeout(1000)

    if not base_atual:
        page.goto("https://ds.imile.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        _fechar_popups_imile(page)
        base_atual = _ler_base_atual_topo(page)

    if base_atual and padrao_alvo.search(base_atual):
        print(f"[{sigla_alvo}] ✅ Base já selecionada no topo: {base_atual}")
        return

    print(f"[{sigla_alvo}] 🔄 Trocando base ativa ('{base_atual or 'desconhecida'}' -> '{sigla_alvo}')...")

    for tentativa in range(3):
        if not _clicar_seletor_base_topo(page):
            page.wait_for_timeout(1000)
            continue

        page.wait_for_timeout(1000)

        seletores_opcao = [
            page.locator('li[role="menuitem"]', has_text=padrao_alvo).first,
            page.locator('.ImileSelect-list .ImileMenuItem-primary', has_text=padrao_alvo).first,
            page.locator('.ImileMenuItem-root', has_text=padrao_alvo).first,
        ]

        clicou_opcao = False
        for loc in seletores_opcao:
            try:
                if loc.is_visible(timeout=2000):
                    loc.click()
                    clicou_opcao = True
                    break
            except Exception:
                continue

        # Se a lista for filtrável e o item não estava visível, digita no campo "please enter..."
        if not clicou_opcao:
            try:
                campo_busca = page.locator('input[placeholder*="please enter" i], input[placeholder*="digite" i], input[placeholder*="pesquis" i]').first
                if campo_busca.is_visible(timeout=1500):
                    termo_busca = ALIASES_BASE_IMILE.get(sigla_alvo, [sigla_alvo])[0]
                    campo_busca.fill(f"DS {termo_busca}")
                    page.wait_for_timeout(800)
                    for loc in seletores_opcao:
                        try:
                            if loc.is_visible(timeout=2000):
                                loc.click()
                                clicou_opcao = True
                                break
                        except Exception:
                            continue
            except Exception:
                pass

        if clicou_opcao:
            # Se aparecer modal de confirmação ao trocar de estação, confirma automaticamente
            page.wait_for_timeout(800)
            try:
                btn_ok = page.locator('button:has-text("Confirm"), button:has-text("OK"), button:has-text("Confirmar")').first
                if btn_ok.is_visible(timeout=1000):
                    btn_ok.click()
            except Exception:
                pass

            # Aguarda o topo atualizar para a nova base
            for _ in range(15):
                page.wait_for_timeout(1000)
                novo_topo = _ler_base_atual_topo(page)
                if novo_topo and padrao_alvo.search(novo_topo):
                    page.wait_for_load_state("domcontentloaded")
                    page.wait_for_timeout(2500)
                    _fechar_popups_imile(page)
                    print(f"[{sigla_alvo}] ✅ Base trocada com sucesso para: {novo_topo}")
                    return

        print(f"[{sigla_alvo}] ⚠️ Tentativa {tentativa + 1}/3 de trocar base não confirmada. Tentando novamente...")
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(800)
        except Exception:
            pass

    raise RuntimeError(f"Não foi possível trocar para a base '{sigla_alvo}' no seletor do topo da iMile.")


def _obter_pagina_cdp(browser):
    """Seleciona a guia da iMile já aberta no Chrome permanente (ou cria uma se não houver)."""
    context = browser.contexts[0] if browser.contexts else browser.new_context(accept_downloads=True)
    paginas = context.pages

    # 1. Prioriza guia já aberta em ds.imile.com
    for pg in paginas:
        url = (pg.url or "").lower()
        if "ds.imile.com" in url and "ds-login.imile.com" not in url:
            return pg

    # 2. Segunda opção: guia em ds-login.imile.com
    for pg in paginas:
        if "imile.com" in (pg.url or "").lower():
            return pg

    # 3. Usa a primeira guia que não seja da Shopee ou abre uma nova
    for pg in paginas:
        if "shopee" not in (pg.url or "").lower():
            return pg
    return context.new_page()


def _obter_pagina_shopee_cdp(browser):
    """Seleciona a guia da Shopee SPX já aberta no Chrome permanente (ou abre uma 2ª guia sem tocar na iMile)."""
    context = browser.contexts[0] if browser.contexts else browser.new_context(accept_downloads=True)
    paginas = context.pages

    for pg in paginas:
        if "spx.shopee.com.br" in (pg.url or "").lower():
            return pg

    for pg in paginas:
        if "shopee.com.br" in (pg.url or "").lower():
            return pg

    # Abre uma 2ª guia dedicada para a Shopee SPX sem mexer na guia da iMile
    pg_nova = context.new_page()
    try:
        pg_nova.goto("https://spx.shopee.com.br/#/index", wait_until="domcontentloaded")
    except Exception:
        pass
    return pg_nova


@contextmanager
def _lock_sessao_arquivo(caminho_lock, nome_robo="Shopee", timeout=600):
    if msvcrt is None:
        yield
        return

    os.makedirs(DIRETORIO_UTILS, exist_ok=True)
    f = open(caminho_lock, "a+b")
    f.seek(0)
    if os.path.getsize(caminho_lock) == 0:
        f.write(b"0")
        f.flush()

    inicio = time.time()
    travado = False
    aviso_mostrado = False
    try:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                travado = True
                break
            except OSError:
                if not aviso_mostrado:
                    print(f"⏳ Outro robô está usando a guia permanente da {nome_robo}. Aguardando a vez...")
                    aviso_mostrado = True
                if time.time() - inicio > timeout:
                    raise TimeoutError(f"Tempo esgotado aguardando liberação da guia permanente da {nome_robo}.")
                time.sleep(1.0)
        yield
    finally:
        if travado:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        try:
            f.close()
        except Exception:
            pass


@contextmanager
def sessao_shopee(p, user_data_dir=r"C:\PerfilBotShopee", headless_fallback=True):
    """
    Reutiliza a MESMA instância do Chrome permanente da iMile (porta 9222) em uma
    2ª guia dedicada para a Shopee SPX — economiza RAM/CPU e evita abrir outro Chrome.
    Se a porta 9222 não estiver aberta, usa o perfil local como fallback.
    """
    if cdp_disponivel():
        with _lock_sessao_arquivo(SHOPEE_LOCK_FILE, nome_robo="Shopee SPX"):
            browser = p.chromium.connect_over_cdp(IMILE_CDP_URL)
            page = _obter_pagina_shopee_cdp(browser)
            try:
                yield page
            finally:
                # Nunca fecha a guia nem o Chrome permanente!
                pass
    else:
        browser = p.chromium.launch_persistent_context(
            user_data_dir=user_data_dir,
            headless=headless_fallback,
            accept_downloads=True,
            args=["--disable-gpu", "--disable-dev-shm-usage"],
        )
        page = browser.pages[0] if browser.pages else browser.new_page()
        try:
            yield page
        finally:
            try:
                browser.close()
            except Exception:
                pass


@contextmanager
def sessao_imile(p, sigla, usuario=None, senha=None, headless_fallback=True, viewport_1920=False, ir_para_home=True):
    """
    Context manager unificado para os robôs da iMile.

    - Se a base estiver em IMILE_MASTER_BASES (JML, ITR, SNB) e o Chrome permanente
      estiver aberto na porta CDP (9222), reutiliza a guia já logada e troca a base
      pelo seletor do topo (SEM fazer login/2FA novamente e SEM fechar o navegador).
    - Caso contrário, abre um navegador Playwright normal (fallback).
    """
    sigla_norm = str(sigla or "").strip().upper()
    senha_efetiva = senha or os.getenv("IMILE_PASS")

    if sigla_norm in IMILE_MASTER_BASES and cdp_disponivel():
        with _lock_sessao_imile():
            print(f"[{sigla_norm}] 🔗 Conectando à guia permanente da iMile ({IMILE_CDP_URL})...")
            browser = p.chromium.connect_over_cdp(IMILE_CDP_URL)
            page = _obter_pagina_cdp(browser)
            try:
                page.bring_to_front()
            except Exception:
                pass

            try:
                if "imile.com" not in (page.url or "").lower():
                    page.goto("https://ds.imile.com/", wait_until="domcontentloaded")
                    page.wait_for_timeout(3000)

                if _esta_na_tela_login(page):
                    login_imile(page, IMILE_MASTER_USER, senha_efetiva)

                if ir_para_home:
                    try:
                        # Fecha drawers/overlays e garante menu lateral limpo
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(300)
                        if "#/home" not in (page.url or "").lower() and (page.url or "").rstrip("/") != "https://ds.imile.com":
                            page.goto("https://ds.imile.com/", wait_until="domcontentloaded")
                            page.wait_for_timeout(3000)
                    except Exception:
                        pass

                trocar_base_imile(page, sigla_norm)
                yield page
            finally:
                # Limpa popups/drawers abertos, mas NUNCA fecha a guia nem o Chrome permanente!
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
    else:
        if sigla_norm in IMILE_MASTER_BASES:
            print(
                f"[{sigla_norm}] ⚠️ Navegador permanente da iMile ({IMILE_CDP_URL}) não está aberto. "
                f"Execute 'ABRIR_IMILE_BOTS.bat' para evitar login/2FA! Usando modo padrão..."
            )

        launch_args = ["--disable-blink-features=AutomationControlled", "--start-maximized"]
        browser = p.chromium.launch(headless=headless_fallback, args=launch_args)
        if viewport_1920:
            context = browser.new_context(
                viewport={"width": 1920, "height": 1080},
                locale="en-US",
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                accept_downloads=True,
            )
        else:
            context = browser.new_context(no_viewport=True, accept_downloads=True)

        page = context.new_page()
        try:
            usuario_efetivo = usuario or IMILE_MASTER_USER
            login_imile(page, usuario_efetivo, senha_efetiva)
            if sigla_norm in IMILE_MASTER_BASES and str(usuario_efetivo).strip() == IMILE_MASTER_USER:
                trocar_base_imile(page, sigla_norm)
            yield page
        finally:
            try:
                context.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass
