import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import pandas as pd

import operacao_db
import shopee_expedicao
import termometro_operacao


class TestTorreOperacao(unittest.TestCase):
    def test_log_at_bot_e_snapshots_no_sqlite(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_tmp = os.path.join(tmpdir, "test_op.db")
            with patch.object(operacao_db, "DB_OPERACAO_PATH", db_tmp):
                operacao_db.registrar_evento_at_bot(
                    codigo_br="BR265317766185W",
                    status_spx="HUB_LHUnloaded",
                    categoria="outro",
                    acao="AT criada (recebido na base)",
                    at_gerada="AT20261222ABCDE",
                    chat_id="120363142128658382@g.us",
                    remetente="Joao",
                    tempo_s=12.4,
                )
                logs = operacao_db.carregar_logs_at_bot(dias=7)
                self.assertEqual(len(logs), 1)
                self.assertEqual(logs[0]["codigo_br"], "BR265317766185W")
                self.assertEqual(logs[0]["at_gerada"], "AT20261222ABCDE")

    def test_shopee_aging_e_filtro_local(self):
        df_bruto = pd.DataFrame([
            {
                "SLS Tracking Number": "BR260000000001A",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Zipcode Name": "35930001",
                "Driver Name": "AFONSO",
                "Status": "Delivering",
                "Current Station Received Time": "20-12-2026 08:30",
            },
            {
                "SLS Tracking Number": "BR260000000002B",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Zipcode Name": "35930001",
                "Driver Name": "",
                "Status": "Hub_Received",
                "Current Station Received Time": "22-12-2026 05:10",
            },
            {
                # Coleta indo para outro estado -> deve ser ignorada
                "SLS Tracking Number": "BR260000000003C",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "LM Hub_SP_Guarulhos_142",
                "Zipcode Name": "03676080",
                "Driver Name": "",
                "Status": "Hub_Received",
                "Current Station Received Time": "22-12-2026 09:00",
            },
        ])
        mapa_ceps = {"35930001": "João Monlevade"}
        df_out = shopee_expedicao.processar_dataframe_shopee(
            df_bruto, mapa_ceps=mapa_ceps, data_referencia=datetime(2026, 12, 22, 11, 0)
        )
        self.assertEqual(len(df_out), 2)
        row1 = df_out[df_out["Tracking Number"] == "BR260000000001A"].iloc[0]
        row2 = df_out[df_out["Tracking Number"] == "BR260000000002B"].iloc[0]
        self.assertEqual(row1["aging"], 2)
        self.assertEqual(row1["Status"], "Em Rota")
        self.assertEqual(row1["Cidade"], "João Monlevade")
        self.assertEqual(row2["aging"], 0)
        self.assertEqual(row2["Status"], "Em Base")

    def test_termometro_ritmo_e_motorista_travado(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_tmp = os.path.join(tmpdir, "test_termo.db")
            with patch.object(operacao_db, "DB_OPERACAO_PATH", db_tmp):
                awbs_a = [f"A{i:03d}" for i in range(20)]
                awbs_b = [f"B{i:03d}" for i in range(12)]

                # 09:00 — ambos saem
                operacao_db.salvar_snapshot_motoristas(
                    "imile",
                    [
                        {"base": "JML", "motorista": "CARLOS", "total_em_rota": 20, "total_piso": 0, "awbs_rota": awbs_a},
                        {"base": "JML", "motorista": "TRAVADO", "total_em_rota": 12, "total_piso": 0, "awbs_rota": awbs_b},
                    ],
                    data_hora_dt=datetime(2026, 12, 22, 9, 0, 0),
                )
                # 10:00 — CARLOS entrega 6; TRAVADO 0
                operacao_db.salvar_snapshot_motoristas(
                    "imile",
                    [
                        {"base": "JML", "motorista": "CARLOS", "total_em_rota": 14, "total_piso": 0, "awbs_rota": awbs_a[6:]},
                        {"base": "JML", "motorista": "TRAVADO", "total_em_rota": 12, "total_piso": 0, "awbs_rota": awbs_b},
                    ],
                    data_hora_dt=datetime(2026, 12, 22, 10, 0, 0),
                )
                # 11:00 — CARLOS entrega mais 8 (total 14); TRAVADO ainda 0 após 2h!
                operacao_db.salvar_snapshot_motoristas(
                    "imile",
                    [
                        {"base": "JML", "motorista": "CARLOS", "total_em_rota": 6, "total_piso": 0, "awbs_rota": awbs_a[14:]},
                        {"base": "JML", "motorista": "TRAVADO", "total_em_rota": 12, "total_piso": 0, "awbs_rota": awbs_b},
                    ],
                    data_hora_dt=datetime(2026, 12, 22, 11, 0, 0),
                )

                an = termometro_operacao.analisar_termometro("imile", base="JML", data_dia="2026-12-22")
                self.assertTrue(an["tem_dados"])
                self.assertEqual(an["entregas_dia"], 14)
                self.assertEqual(an["entregas_ultima_hora"], 8)
                self.assertEqual(an["ritmo_hora"], 8.0)
                self.assertEqual([t["motorista"] for t in an["travados"]], ["TRAVADO"])

                txt = termometro_operacao.formatar_termometro_whatsapp(an, "iMile JML")
                self.assertIn("MOTORISTAS TRAVADOS", txt)
                self.assertIn("TRAVADO", txt)
                self.assertIn("Carlos (+8)", txt)


if __name__ == "__main__":
    unittest.main()
