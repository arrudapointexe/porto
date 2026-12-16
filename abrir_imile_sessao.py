import os
import sys
import time
import shutil
import subprocess
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

DIRETORIO_BASE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(DIRETORIO_BASE, ".env"))

from imile_utils import (
    IMILE_CDP_URL,
    IMILE_MASTER_USER,
    cdp_disponivel,
    _esta_na_tela_login,
    _obter_pagina_cdp,
    _obter_pagina_shopee_cdp,
)

PERFIL_CHROME = os.path.join(DIRETORIO_BASE, "chrome_imile_profile")
PORTA_CDP = int(IMILE_CDP_URL.rsplit(":", 1)[-1]) if ":" in IMILE_CDP_URL else 9222


def localizar_chrome():
    candidatos = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        shutil.which("msedge"),
    ]
    for caminho in candidatos:
        if caminho and os.path.exists(caminho):
            return caminho
    return None


def abrir_chrome_permanente():
    if cdp_disponivel(IMILE_CDP_URL):
        print(f"✅ Navegador permanente da iMile já está rodando em {IMILE_CDP_URL}!")
        return True

    chrome_exe = localizar_chrome()
    if not chrome_exe:
        print("❌ Google Chrome (ou Edge) não encontrado nos caminhos padrão do Windows.")
        return False

    os.makedirs(PERFIL_CHROME, exist_ok=True)
    print(f"🚀 Abrindo navegador permanente dos bots ({os.path.basename(chrome_exe)}) na porta {PORTA_CDP}...")

    cmd = [
        chrome_exe,
        f"--remote-debugging-port={PORTA_CDP}",
        f"--user-data-dir={PERFIL_CHROME}",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        "https://ds.imile.com/",
        "https://spx.shopee.com.br/#/index",
    ]

    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    subprocess.Popen(cmd, creationflags=creationflags)

    for _ in range(25):
        if cdp_disponivel(IMILE_CDP_URL):
            print(f"✅ Navegador permanente pronto em {IMILE_CDP_URL}!")
            return True
        time.sleep(0.5)

    print("❌ O navegador abriu, mas a porta CDP 9222 não respondeu a tempo.")
    return False


def preparar_login_master():
    senha = os.getenv("IMILE_PASS", "")
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(IMILE_CDP_URL)
        page = _obter_pagina_cdp(browser)
        page.wait_for_timeout(3000)

        if "imile.com" not in (page.url or "").lower():
            page.goto("https://ds.imile.com/", wait_until="domcontentloaded")
            page.wait_for_timeout(3000)

        if _esta_na_tela_login(page):
            print(f"🔑 Preenchendo login master ({IMILE_MASTER_USER}) automaticamente...")
            try:
                page.fill('input[type="text"]', IMILE_MASTER_USER)
                if senha:
                    page.fill('input[type="password"]', senha)
                print("👉 Agora clique em Login e conclua a verificação em 2 etapas (2FA) na janela do Chrome.")
                print("📌 Depois de entrar, DEIXE ESSA JANELA ABERTA (pode minimizar). Os bots vão trabalhar nela!")
            except Exception as e:
                print(f"⚠️ Faça o login manualmente com {IMILE_MASTER_USER} na janela aberta ({e}).")
        else:
            print("✅ Sessão iMile já está logada e pronta para todos os robôs (JML, ITR e SNB)!")

        # Garante a 2ª guia da Shopee SPX aberta na MESMA instância do Chrome (economiza RAM)
        page_spx = _obter_pagina_shopee_cdp(browser)
        page_spx.wait_for_timeout(2000)
        url_spx = (page_spx.url or "").lower()
        if "login" in url_spx or "signin" in url_spx:
            print("👉 Na 2ª guia (Shopee SPX), faça login 1 única vez para o robô de AT trabalhar nela sem abrir outro Chrome!")
        else:
            print("✅ 2ª guia da Shopee SPX já está aberta e pronta na mesma janela do Chrome!")


if __name__ == "__main__":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    if abrir_chrome_permanente():
        preparar_login_master()
