
import os
import glob
import zipfile
import sqlite3
import pandas as pd
import time
import sys
from datetime import datetime
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# Fix encoding para suportar emojis no Windows
sys.stdout.reconfigure(encoding='utf-8')

# --- Configurações ---
USER_DATA_DIR = r"C:\PerfilBotShopee"
DOWNLOAD_DIR = os.path.join(os.getcwd(), "downloads_shopee")
DB_FILE = "piso.db"
# NOTA: O texto do status pode variar. Verifique no site se é 'Hub Received', 'Recebido no hub', etc.
STATUS_TO_FILTER = "Hub_Received" 

# --- Funções Auxiliares ---
def limpar_pasta_downloads():
    """Cria ou limpa o diretório de downloads."""
    print("🧹 Limpando downloads antigos...")
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    for arquivo in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
        try:
            os.remove(arquivo)
        except Exception as e:
            print(f"  - Não foi possível remover {arquivo}: {e}")

def setup_database():
    """Cria o banco de dados e a tabela se não existirem."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS piso_shopee (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL UNIQUE,
            rua TEXT,
            cidade TEXT,
            bairro TEXT,
            data_recebimento TEXT
        )
    """)
    conn.commit()
    conn.close()
    print(f"🗃️ Banco de dados '{DB_FILE}' configurado.")

def insert_data(codigo, rua, cidade, bairro, data_recebimento):
    """Insere ou atualiza um registro no banco de dados."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT OR REPLACE INTO piso_shopee (codigo, rua, cidade, bairro, data_recebimento)
        VALUES (?, ?, ?, ?, ?)
    """, (codigo, rua, cidade, bairro, data_recebimento))
    conn.commit()
    conn.close()

def ler_planilha_segura(caminho):
    """Lê um arquivo .csv, .xlsx ou .zip de forma robusta, tentando diferentes separadores e encodings."""
    print(f"📄 Lendo o arquivo baixado: {os.path.basename(caminho)}")
    if caminho.lower().endswith('.zip'):
        try:
            with zipfile.ZipFile(caminho, 'r') as zip_ref:
                zip_ref.extractall(DOWNLOAD_DIR)
            extraidos = glob.glob(os.path.join(DOWNLOAD_DIR, "*.csv")) + glob.glob(os.path.join(DOWNLOAD_DIR, "*.xlsx"))
            if extraidos:
                caminho = max(extraidos, key=os.path.getmtime)
                print(f"🗜️ Arquivo extraído do ZIP: {os.path.basename(caminho)}")
        except Exception as e:
            print(f"❌ Erro ao extrair ZIP: {e}")
            return pd.DataFrame()

    if caminho.lower().endswith('.csv'):
        tentativas = [
            (',', 'utf-8-sig'), (',', 'utf-8'), (',', 'latin1'),
            (';', 'utf-8-sig'), (';', 'latin1')
        ]
        for sep, enc in tentativas:
            try:
                df = pd.read_csv(caminho, sep=sep, encoding=enc, dtype=str, on_bad_lines='warn')
                if len(df.columns) > 5:
                    df.columns = df.columns.astype(str).str.replace('\ufeff', '', regex=False).str.strip()
                    print(f"✅ Arquivo CSV lido com sucesso (sep='{sep}', encoding='{enc}', {len(df.columns)} colunas).")
                    return df
            except Exception:
                continue
    elif caminho.lower().endswith('.xlsx'):
        try:
            df = pd.read_excel(caminho, dtype=str)
            df.columns = df.columns.astype(str).str.replace('\ufeff', '', regex=False).str.strip()
            print(f"✅ Arquivo XLSX lido com sucesso ({len(df.columns)} colunas).")
            return df
        except Exception as e:
            print(f"❌ Erro ao ler arquivo XLSX: {e}")
            pass
        
    print("❌ Não foi possível ler a planilha com as configurações testadas.")
    return pd.DataFrame()


def encontrar_coluna(colunas, candidatos_exatos, candidatos_parciais=()):
    """Localiza uma coluna pelo nome (inglês ou português), sem depender de índice fixo."""
    mapa = {str(c).strip().lower(): c for c in colunas}
    for cand in candidatos_exatos:
        if cand.lower() in mapa:
            return mapa[cand.lower()]
    for cand in candidatos_parciais:
        cand_l = cand.lower()
        for norm, orig in mapa.items():
            if cand_l in norm:
                return orig
    return None


def parsear_datas_shopee(serie):
    """Converte coluna de data/hora da Shopee suportando variações de formato."""
    s = serie.astype(str).str.strip()
    resultado = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    formatos = [
        '%d-%m-%Y %H:%M',
        '%d-%m-%Y %H:%M:%S',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
        '%d/%m/%Y %H:%M',
        '%d/%m/%Y %H:%M:%S',
    ]
    for fmt in formatos:
        mask = resultado.isna() & s.ne('') & s.str.lower().ne('nan')
        if not mask.any():
            break
        convertido = pd.to_datetime(s[mask], format=fmt, errors='coerce')
        resultado.loc[mask] = convertido
    mask_restante = resultado.isna() & s.ne('') & s.str.lower().ne('nan')
    if mask_restante.any():
        resultado.loc[mask_restante] = pd.to_datetime(s[mask_restante], dayfirst=True, errors='coerce')
    return resultado

# --- Funções Principais com Playwright ---
def download_floor_report(page):
    """Navega para a exportação avançada, filtra por 'Hub Received' e baixa o relatório."""
    try:
        print("🌐 Acessando o portal da Shopee...")
        page.goto("https://spx.shopee.com.br/#/index", wait_until="domcontentloaded")

        print("📦 Navegando para Rastreio de Pedidos...")
        page.locator("span.sub-menu-title", has_text="Pedidos").wait_for(state="visible", timeout=60000)
        page.locator("span.sub-menu-title", has_text="Pedidos").click()
        page.locator("a[title='Rastreio de pedidos']").wait_for(state="visible", timeout=10000)
        page.locator("a[title='Rastreio de pedidos']").click()

        print("⚙️ Abrindo Exportação Avançada...")
        btn_exportar = page.locator("button", has_text="Exportar")
        btn_exportar.wait_for(state="visible", timeout=60000)
        btn_exportar.hover()
        page.locator("div.ssc-dropdown-item", has_text="Exportar Pedido Avançado").click()

        print(f"🔎 Aplicando filtro de Status para '{STATUS_TO_FILTER}'...")
        status_row = page.locator("div.s-tree-node__content").filter(
            has=page.locator(f"span.ssc-tree-node__label:text-is('{STATUS_TO_FILTER}')")
        )
        status_row.locator("label.ssc-checkbox-wrapper").click()
        
        conta_pedido_div = page.locator("div.ssc-form-item", has_text="Conta do pedido:")
        conta_pedido_div.locator("span.ssc-tree-node__label", has_text="All").first.click()

        page.locator("button.ssc-btn-type-primary", has_text="Confirmar").click()

        print("⏳ Aguardando o processamento do relatório no servidor (pode levar alguns minutos)...")
        tarefa_row = page.locator("div.task-row", has_text="Forward Order").first
        botao_baixar = tarefa_row.locator("button", has_text="Baixar")
        botao_baixar.wait_for(state="visible", timeout=300000)

        print("⬇️ Baixando arquivo...")
        with page.expect_download() as download_info:
            botao_baixar.click()
        
        download = download_info.value
        caminho_arquivo = os.path.join(DOWNLOAD_DIR, download.suggested_filename)
        download.save_as(caminho_arquivo)
        print(f"✅ Download concluído: {caminho_arquivo}")
        return caminho_arquivo

    except PlaywrightTimeoutError as e:
        print(f"❌ Erro de Timeout: um elemento não apareceu a tempo. {e}")
        return None
    except Exception as e:
        print(f"❌ Erro inesperado durante o download: {e}")
        return None

def get_order_details(page, codigo):
    """Busca um código, clica na aba de informações e extrai endereço, cidade e bairro."""
    try:
        search_input = page.locator("input[placeholder*='Número de Rastreamento']")
        search_input.fill(codigo)
        search_input.press("Enter")
        time.sleep(2) # Pausa para a página de detalhes do pedido carregar

        # Clica na aba "Informações comprador/vendedor" para revelar os detalhes
        try:
            info_tab = page.locator("div.ssc-tabs-tab", has_text="Informações comprador/vendedor")
            info_tab.wait_for(state="visible", timeout=5000)
            info_tab.click()
            time.sleep(1) # Pausa para o conteúdo da aba carregar
        except PlaywrightTimeoutError:
            print(f"  - Aviso: Não foi possível encontrar a aba 'Informações comprador/vendedor' para o código {codigo}. Tentando continuar.")
            pass

        details = {}
        fields_to_extract = {
            "rua": "Endereço do comprador",
            "cidade": "Cidade",
            "bairro": "Bairro"
        }

        for key, label_text in fields_to_extract.items():
            try:
                label = page.locator(f"label:has-text('{label_text}')")
                base_container = page.locator("div.ssc-form-item", has=label).first
                
                eye_icon = base_container.locator("svg.sensitive-wrap-icon")
                eye_icon.wait_for(state="visible", timeout=5000)
                eye_icon.click()

                # Pausa para esperar a descriptografia
                time.sleep(0.5)
                
                data_div = base_container.locator("div.sensitive-wrap-data")
                details[key] = data_div.inner_text()
            except PlaywrightTimeoutError:
                print(f"  - Não foi possível encontrar ou revelar o campo '{label_text}' para o código {codigo}.")
                details[key] = None
        
        return details.get("rua"), details.get("cidade"), details.get("bairro")
    except Exception as e:
        print(f"  - Erro ao processar o código {codigo}: {e}")
        return None, None, None

def get_city_from_cep(cep):
    """Mapeia um CEP para uma cidade com base nas regras fornecidas."""
    if not isinstance(cep, str):
        return "Cidade Desconhecida"
    
    cep = ''.join(filter(str.isdigit, cep))
    
    cep_map = {
        '35930': 'João Monlevade', '35931': 'João Monlevade', '35932': 'João Monlevade',
        '35920': 'Nova Era',
        '35935': 'São Gonçalo do Rio Abaixo',
        '35980': 'Bela Vista de Minas',
        '35940': 'Rio Piracicaba', '35943': 'Rio Piracicaba', '35945': 'Rio Piracicaba',
        '35960': 'Santa Bárbara', '35961': 'Santa Bárbara', '35963': 'Santa Bárbara', '35966': 'Santa Bárbara',
        '35969': 'Catas Altas',
        '35970': 'Barão de Cocais', '35975': 'Barão de Cocais',
        '35984': 'Dionísio', '35985': 'Dionísio',
        '35986': 'São José do Goiabal',
        '35993': 'São Domingos do Prata', '35995': 'São Domingos do Prata', '35997': 'São Domingos do Prata',
    }

    for prefix, city in cep_map.items():
        if cep.startswith(prefix):
            return city
            
    return "Cidade Desconhecida"

def main():
    """Função principal que orquestra todo o processo."""
    if os.path.exists(DB_FILE):
        os.remove(DB_FILE)
        print(f"♻️ Banco de dados antigo '{DB_FILE}' removido.")

    setup_database()
    limpar_pasta_downloads()

    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR, headless=False, accept_downloads=True, slow_mo=50
        )
        page = browser.pages[0]

        report_file_path = download_floor_report(page)
        if not report_file_path:
            print("❌ Falha ao baixar o relatório. Abortando script.")
            browser.close()
            return

        df = ler_planilha_segura(report_file_path)
        if df.empty:
            print("❌ O DataFrame está vazio. Abortando.")
            browser.close()
            return

        col_tracking = encontrar_coluna(
            df.columns,
            candidatos_exatos=['sls tracking number', 'tracking number', 'número de rastreamento', 'numero de rastreamento', 'order id'],
            candidatos_parciais=['tracking number', 'rastreamento', 'order id'],
        )
        col_date = encontrar_coluna(
            df.columns,
            candidatos_exatos=[
                'current station received time',
                'hora de recebimento na estação atual',
                'hora de recebimento na estacao atual',
                'received time',
                'hora de recebimento',
                'data de recebimento',
            ],
            candidatos_parciais=['current station received', 'received time', 'recebimento'],
        )
        col_cep = encontrar_coluna(
            df.columns,
            candidatos_exatos=['zipcode name', 'postal code', 'zipcode', 'zip code', 'cep', 'código postal', 'codigo postal'],
            candidatos_parciais=['zipcode', 'postal code', 'zip code', 'cep'],
        )
        col_cep_fallback = encontrar_coluna(
            [c for c in df.columns if c != col_cep],
            candidatos_exatos=['postal code', 'zipcode name', 'cep', 'código postal', 'codigo postal'],
            candidatos_parciais=['postal code', 'zipcode', 'cep'],
        )

        if not all([col_tracking, col_date, col_cep]):
            print(f"❌ Colunas essenciais não encontradas. Código:'{col_tracking}', Data:'{col_date}', CEP:'{col_cep}'.")
            print(f"📋 Colunas disponíveis ({len(df.columns)}): {list(df.columns)}")
            browser.close()
            return

        print(f"✅ Colunas encontradas: Código='{col_tracking}', Data='{col_date}', CEP='{col_cep}'" + (f" (fallback='{col_cep_fallback}')" if col_cep_fallback else ""))
        
        # --- FILTRO DE DATA ---
        print("🔎 Filtrando pacotes recebidos no dia de hoje...")
        today = pd.Timestamp.now().normalize()
        df[col_date] = parsear_datas_shopee(df[col_date])
        original_count = len(df)
        df = df[df[col_date].dt.normalize() == today].copy()
        print(f"✅ Filtro de data aplicado. Pacotes de hoje: {len(df)} (de {original_count} no total).")
        if df.empty:
            print("ℹ️ Nenhum pacote de hoje no relatório. Encerrando.")
            browser.close()
            return

        # --- FILTRO DE CIDADE POR CEP ---
        print("🔎 Mapeando cidades pelo CEP e aplicando filtros...")
        serie_cep = df[col_cep].fillna('').astype(str).str.strip()
        if col_cep_fallback:
            vazio_mask = serie_cep.eq('') | serie_cep.str.lower().eq('nan')
            serie_cep = serie_cep.where(~vazio_mask, df[col_cep_fallback].fillna('').astype(str).str.strip())
        df['cidade_mapeada'] = serie_cep.apply(get_city_from_cep)
        
        # 1. Manter apenas as cidades que foram mapeadas com sucesso
        pre_filter_count = len(df)
        df = df[df['cidade_mapeada'] != 'Cidade Desconhecida'].copy()
        print(f"✅ Mapeamento concluído. Cidades conhecidas: {len(df)} (de {pre_filter_count}).")

        # 2. Excluir as cidades indesejadas
        excluded_cities = ['Santa Bárbara', 'Catas Altas', 'Barão de Cocais']
        pre_exclusion_count = len(df)
        df = df[~df['cidade_mapeada'].isin(excluded_cities)].copy()
        print(f"✅ Filtro de exclusão aplicado. Pacotes restantes: {len(df)} (de {pre_exclusion_count}).")

        if df.empty:
            print("ℹ️ Nenhum pacote restante após todos os filtros. Encerrando.")
            browser.close()
            return
        
        # --- INÍCIO DA BUSCA INDIVIDUAL ---
        print("\n🚚 Iniciando a processamento dos detalhes de cada pedido...")
        page.goto("https://spx.shopee.com.br/#/orderDetail/search", wait_until="domcontentloaded")

        for pos, (_, row) in enumerate(df.iterrows(), 1):
            codigo = str(row[col_tracking]).strip()
            data_recebimento = row[col_date]

            if not codigo or pd.isna(codigo) or 'BR' not in codigo:
                continue

            data_str = pd.to_datetime(data_recebimento).strftime('%d/%m/%Y %H:%M:%S') if pd.notna(data_recebimento) else ""
            cidade_mapeada = row['cidade_mapeada']
            
            print(f"\nProcessing {pos}/{len(df)}: {codigo} (Cidade Mapeada: {cidade_mapeada})")
            
            rua, cidade, bairro = get_order_details(page, codigo)
            if rua or cidade or bairro:
                insert_data(codigo, rua, cidade, bairro, data_str)
                print(f"  - ✔️ Sucesso! Rua: {rua}, Cidade: {cidade}, Bairro: {bairro}. Dados salvos.")
            else:
                print(f"  - ❌ Falha ao extrair informações para o código {codigo}.")
                insert_data(codigo, 'N/A', cidade_mapeada, 'N/A', data_str)

        print("\n📦 Exportando dados para Excel...")
        conn = sqlite3.connect(DB_FILE)
        df_export = pd.read_sql_query("SELECT * FROM piso_shopee", conn)
        conn.close()
        
        arquivo_saida = f"resultado_piso_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        df_export.to_excel(arquivo_saida, index=False)
        print(f"✅ Arquivo exportado com sucesso: {arquivo_saida}")

        print("\n🎉 Processo concluído com sucesso!")
        browser.close()

if __name__ == "__main__":
    while True:
        print("\n" + "="*50)
        print(f"🕒 Iniciando varredura do Piso Shopee: {time.strftime('%d/%m/%Y %H:%M:%S')}")
        print("="*50)
        try:
            main()
        except Exception as e:
            print(f"❌ Erro na execução principal: {e}")
        
        print("\n⏳ Aguardando 15 minutos para a próxima varredura...")
        time.sleep(900) # Aguarda 15 minutos (900 segundos)
