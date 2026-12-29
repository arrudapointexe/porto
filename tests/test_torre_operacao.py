import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import pandas as pd

import gerar_vencimentos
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

    def test_imile_sao_goncalo_vai_para_jml_e_colunas_aging_0d_a_7p(self):
        # Regra operacional: São Gonçalo do Rio Abaixo (com acento e ç) é ITR na iMile, mas vai pro grupo de JML
        cid_norm = gerar_vencimentos.normalizar_cidade("São Gonçalo do Rio Abaixo")
        self.assertEqual(cid_norm, "SAO GONCALO DO RIO ABAIXO")
        self.assertEqual(
            gerar_vencimentos.resolver_base_envio_imile("ITR", cid_norm),
            "JML",
        )
        self.assertEqual(
            gerar_vencimentos.resolver_base_envio_imile("ITR", "ITABIRA"),
            "ITR",
        )

        df_imile = pd.DataFrame([
            {
                "Base": "ITR",
                "Waybill No": "W1",
                "Consignee City": "São Gonçalo do Rio Abaixo",
                "Driver Name": "ALEXANDRA",
                "Last scan type": "Out For Delivery",
                "aging": 0,
                "Type": "Not Closed",
            },
            {
                "Base": "ITR",
                "Waybill No": "W2",
                "Consignee City": "São Gonçalo do Rio Abaixo",
                "Driver Name": "ALEXANDRA",
                "Last scan type": "Out For Delivery",
                "aging": 9,
                "Type": "Not Closed",
            },
            {
                "Base": "ITR",
                "Waybill No": "W3",
                "Consignee City": "Itabira",
                "Driver Name": "ITABIRA_MOT",
                "Last scan type": "Out For Delivery",
                "aging": 4,
                "Type": "Not Closed",
            },
        ])
        regs = termometro_operacao._extrair_registros_imile(df_imile)
        mapa = {(r["base"], r["motorista"]): r["total_em_rota"] for r in regs}
        self.assertEqual(mapa.get(("JML", "ALEXANDRA")), 2)
        self.assertNotIn(("ITR", "ALEXANDRA"), mapa)
        self.assertEqual(mapa.get(("ITR", "ITABIRA_MOT")), 1)

        # Verifica HTML com colunas 0d e 7d+ e destaque de atraso
        df_html = pd.DataFrame([
            {"Waybill Status": "EM ROTA", "City": "SAO GONCALO DO RIO ABAIXO", "Driver Name": "ALEXANDRA", "aging": 0},
            {"Waybill Status": "EM ROTA", "City": "SAO GONCALO DO RIO ABAIXO", "Driver Name": "ALEXANDRA", "aging": 9},
            {"Waybill Status": "EM ROTA", "City": "NOVA ERA", "Driver Name": "BRUNO", "aging": 0},
        ])
        html = gerar_vencimentos.gerar_tabela_html(df_html, titulo="TESTE JML")
        self.assertIn(">0d<", html)
        self.assertIn(">7d+<", html)
        self.assertIn("ag-5p", html)
        self.assertIn("mot-crit", html)
        self.assertIn("SAO GONCALO DO RIO ABAIXO (Base ITR)", html)
        # Motorista mais atrasado (ALEXANDRA com 9d) aparece antes de BRUNO (0d)
        self.assertLess(html.index("ALEXANDRA"), html.index("BRUNO"))

    def test_shopee_dias_sem_movimentar_e_tabela_colunas(self):
        df_bruto = pd.DataFrame([
            {
                # Chegou dia 18, mas saiu em entrega hoje (22) -> 0 dias sem movimentar!
                "SLS Tracking Number": "BR260000000101A",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Zipcode Name": "35930001",
                "Driver Name": "MOTORISTA_ATIVO",
                "Status": "Delivering",
                "Current Station Received Time": "18-12-2026 08:00",
                "Delivering Time": "22-12-2026 07:30",
            },
            {
                # Chegou dia 18, saiu em entrega dia 19 e não movimentou mais -> 3 dias sem movimentar!
                "SLS Tracking Number": "BR260000000102B",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Zipcode Name": "35930001",
                "Driver Name": "MOTORISTA_ATRASADO",
                "Status": "Delivering",
                "Current Station Received Time": "18-12-2026 08:00",
                "Delivering Time": "19-12-2026 09:00",
            },
            {
                # Santa Bárbara -> Base_Envio = SNB, OnHold desde dia 17 -> 5 dias sem movimentar!
                "SLS Tracking Number": "BR260000000103C",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Zipcode Name": "35960000",
                "Driver Name": "MOTORISTA_SNB",
                "Status": "OnHold",
                "Current Station Received Time": "16-12-2026 08:00",
                "OnHold Time": "17-12-2026 14:00",
            },
        ])
        mapa_ceps = {"35930001": "João Monlevade", "35960000": "Santa Bárbara"}
        df_out = shopee_expedicao.processar_dataframe_shopee(
            df_bruto, mapa_ceps=mapa_ceps, data_referencia=datetime(2026, 12, 22, 15, 0)
        )
        r1 = df_out[df_out["Tracking Number"] == "BR260000000101A"].iloc[0]
        r2 = df_out[df_out["Tracking Number"] == "BR260000000102B"].iloc[0]
        r3 = df_out[df_out["Tracking Number"] == "BR260000000103C"].iloc[0]
        self.assertEqual(r1["aging"], 0)
        self.assertEqual(r1["aging_chegada"], 4)
        self.assertEqual(r1["Base_Envio"], "JML")
        self.assertEqual(r2["aging"], 3)
        self.assertEqual(r3["aging"], 5)
        self.assertEqual(r3["Base_Envio"], "SNB")

        html_sp = shopee_expedicao._montar_html_em_rota_shopee(df_out, "TESTE SHOPEE")
        self.assertIn(">0d<", html_sp)
        self.assertIn(">3d<", html_sp)
        self.assertIn(">5d<", html_sp)
        self.assertIn("ag-5p", html_sp)
        # Motorista atrasado aparece antes do motorista 0d na mesma cidade
        self.assertLess(html_sp.index("MOTORISTA_ATRASADO"), html_sp.index("MOTORISTA_ATIVO"))

        # Valida separação Em Rota + Ocorrência (grupos) vs Expedir/Em Base (Liderança) no resumo aging
        res_rota_jml = termometro_operacao.resumir_aging_shopee(df_out, base="JML", escopo="em_rota")
        res_rota_snb = termometro_operacao.resumir_aging_shopee(df_out, base="SNB", escopo="em_rota")
        res_rest_snb = termometro_operacao.resumir_aging_shopee(df_out, base="SNB", escopo="restante")
        self.assertEqual(res_rota_jml["total"], 2)
        self.assertEqual(res_rota_snb["total"], 1)  # OnHold (Ocorrência) vai junto com Em Rota!
        self.assertEqual(res_rota_snb["criticos_4p"], 1)
        self.assertIsNone(res_rest_snb)
        txt_lider = termometro_operacao.formatar_resumo_lideranca_whatsapp("Shopee SNB", res_rota_snb)
        self.assertIn("LIDERANÇA", txt_lider)
        self.assertIn("5d:", txt_lider)

    def test_shopee_sem_cep_usa_pickup_time_e_mapa_motorista(self):
        # Simula export Shopee novo (55 colunas, sem Zipcode Name/Postal Code, Delivering Time vazio, Pick Up Time preenchido)
        df_bruto = pd.DataFrame([
            {
                "SLS Tracking Number": "BR260000009001A",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Driver Name": "KELVE ALEXANDRE FERREIRA DE CARVALHO",
                "Status": "Delivering",
                "Current Station Received Time": "28-12-2026 08:00",
                "Pick Up Time": "29-12-2026 10:30",
                "Delivering Time": "",
            },
            {
                "SLS Tracking Number": "BR260000009002B",
                "Current Station": "XPT_MG_João Monlevade",
                "Destination Station": "XPT_MG_João Monlevade",
                "Driver Name": "MOTORISTA EXCLUSIVO SHOPEE",
                "Status": "Delivering",
                "Current Station Received Time": "25-12-2026 08:00",
                "Pick Up Time": "26-12-2026 09:00",
                "Delivering Time": "",
            },
        ])
        mapa_mot = {"KELVE ALEXANDRE": "Santa Bárbara"}
        df_out = shopee_expedicao.processar_dataframe_shopee(
            df_bruto,
            mapa_ceps={},
            mapa_motoristas=mapa_mot,
            data_referencia=datetime(2026, 12, 29, 13, 0),
        )
        r1 = df_out[df_out["Tracking Number"] == "BR260000009001A"].iloc[0]
        r2 = df_out[df_out["Tracking Number"] == "BR260000009002B"].iloc[0]
        self.assertEqual(r1["Cidade"], "Santa Bárbara")
        self.assertEqual(r1["Base_Envio"], "SNB")
        self.assertEqual(r1["aging"], 0)  # Pick Up Time foi hoje (29/12)!
        self.assertEqual(r1["aging_chegada"], 1)
        self.assertEqual(r2["Cidade"], "Sem Cidade (XPT-JML)")
        self.assertEqual(r2["Base_Envio"], "JML")
        self.assertEqual(r2["aging"], 3)  # Pick Up Time foi dia 26/12 -> 3d sem movimentar


if __name__ == "__main__":
    unittest.main()
