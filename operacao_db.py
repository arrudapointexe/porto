import json
import os
import sqlite3
from datetime import datetime, timedelta

DIRETORIO_BASE = os.path.dirname(os.path.abspath(__file__))
DB_OPERACAO_PATH = os.path.join(DIRETORIO_BASE, "operacao_log.db")


def _conectar():
    conn = sqlite3.connect(DB_OPERACAO_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def inicializar_db_operacao():
    """Cria as tabelas de log do Robô de AT Shopee e de snapshots horários do Termômetro."""
    conn = _conectar()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS at_bot_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_hora TEXT NOT NULL,
                data_dia TEXT NOT NULL,
                chat_id TEXT DEFAULT '',
                remetente TEXT DEFAULT '',
                codigo_br TEXT NOT NULL,
                status_spx TEXT DEFAULT '',
                categoria TEXT DEFAULT '',
                acao TEXT DEFAULT '',
                at_gerada TEXT DEFAULT '',
                responsavel TEXT DEFAULT '',
                erro TEXT DEFAULT '',
                tempo_s REAL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_at_logs_dia ON at_bot_logs (data_dia)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_at_logs_br ON at_bot_logs (codigo_br)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots_ritmo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_hora TEXT NOT NULL,
                data_dia TEXT NOT NULL,
                operacao TEXT NOT NULL,
                base TEXT NOT NULL,
                motorista TEXT NOT NULL,
                total_em_rota INTEGER NOT NULL DEFAULT 0,
                total_piso INTEGER NOT NULL DEFAULT 0,
                awbs_rota_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_snap_op_dia ON snapshots_ritmo (operacao, data_dia, data_hora)"
        )
        conn.commit()
    finally:
        conn.close()


def registrar_evento_at_bot(
    codigo_br,
    status_spx="",
    categoria="",
    acao="",
    at_gerada="",
    responsavel="",
    erro="",
    chat_id="",
    remetente="",
    tempo_s=0.0,
):
    """Salva uma consulta/ação executada pelo robô de AT da Shopee."""
    try:
        inicializar_db_operacao()
        agora = datetime.now()
        conn = _conectar()
        try:
            conn.execute(
                """
                INSERT INTO at_bot_logs (
                    data_hora, data_dia, chat_id, remetente, codigo_br,
                    status_spx, categoria, acao, at_gerada, responsavel, erro, tempo_s
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agora.strftime("%Y-%m-%d %H:%M:%S"),
                    agora.strftime("%Y-%m-%d"),
                    str(chat_id or ""),
                    str(remetente or ""),
                    str(codigo_br or "").strip().upper(),
                    str(status_spx or "")[:120],
                    str(categoria or "")[:60],
                    str(acao or "")[:80],
                    str(at_gerada or "")[:40],
                    str(responsavel or "")[:120],
                    str(erro or "")[:250],
                    float(tempo_s or 0.0),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[OPERACAO_DB] Aviso ao registrar log AT: {e}")


def salvar_snapshot_motoristas(operacao, registros, data_hora_dt=None):
    """
    Grava snapshot atual por (base, motorista) para cálculo do Termômetro.
    registros: lista de dicts com:
      {'base': str, 'motorista': str, 'total_em_rota': int, 'total_piso': int, 'awbs_rota': list[str]}
    """
    if not registros:
        return None
    inicializar_db_operacao()
    agora = data_hora_dt or datetime.now()
    dh_str = agora.strftime("%Y-%m-%d %H:%M:%S")
    dia_str = agora.strftime("%Y-%m-%d")

    conn = _conectar()
    try:
        rows = []
        for r in registros:
            awbs = sorted({str(a).strip() for a in (r.get("awbs_rota") or []) if str(a).strip()})
            rows.append(
                (
                    dh_str,
                    dia_str,
                    str(operacao).strip().lower(),
                    str(r.get("base") or "GERAL").strip().upper(),
                    str(r.get("motorista") or "(Sem Motorista)").strip(),
                    int(r.get("total_em_rota") or len(awbs)),
                    int(r.get("total_piso") or 0),
                    json.dumps(awbs, ensure_ascii=False),
                )
            )
        conn.executemany(
            """
            INSERT INTO snapshots_ritmo (
                data_hora, data_dia, operacao, base, motorista,
                total_em_rota, total_piso, awbs_rota_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        # Mantém histórico leve (remove snapshots com mais de 30 dias)
        limite_30d = (agora - timedelta(days=30)).strftime("%Y-%m-%d")
        conn.execute("DELETE FROM snapshots_ritmo WHERE data_dia < ?", (limite_30d,))
        conn.commit()
        return dh_str
    finally:
        conn.close()


def carregar_snapshots_dia(operacao, data_dia=None, base=None):
    inicializar_db_operacao()
    dia = data_dia or datetime.now().strftime("%Y-%m-%d")
    conn = _conectar()
    try:
        if base:
            cur = conn.execute(
                """
                SELECT * FROM snapshots_ritmo
                WHERE operacao = ? AND data_dia = ? AND base = ?
                ORDER BY data_hora ASC
                """,
                (str(operacao).lower(), dia, str(base).upper()),
            )
        else:
            cur = conn.execute(
                """
                SELECT * FROM snapshots_ritmo
                WHERE operacao = ? AND data_dia = ?
                ORDER BY data_hora ASC
                """,
                (str(operacao).lower(), dia),
            )
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def carregar_logs_at_bot(dias=14):
    inicializar_db_operacao()
    limite = (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d")
    conn = _conectar()
    try:
        cur = conn.execute(
            """
            SELECT * FROM at_bot_logs
            WHERE data_dia >= ?
            ORDER BY data_hora DESC
            """,
            (limite,),
        )
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
