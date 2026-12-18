import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pandas as pd

from acareacoes import (
    calcular_prazo_48h_uteis,
    classificar_foto_prova,
    eh_ticket_ja_respondido,
    enviar_resumo_acareacoes_telegram,
    extrair_awbs_da_planilha,
    extrair_caminhos_data_pic,
    filtrar_itens_novos,
    montar_legenda_acareacao_html,
    remover_awbs_ausentes_da_planilha,
    sincronizar_linhas_da_planilha,
)


class TestAcareacoes(unittest.TestCase):
    def test_filtra_itens_que_ja_estao_na_planilha(self):
        itens = [
            {"codigo": "1111111111111"},
            {"codigo": "2222222222222"},
            {"codigo": "3333333333333"},
        ]
        awbs_existentes = {"1111111111111", "3333333333333"}

        novos = filtrar_itens_novos(itens, awbs_existentes)

        self.assertEqual([item["codigo"] for item in novos], ["2222222222222"])

    def test_extrai_awbs_da_planilha_ignorando_cabecalho(self):
        valores = [
            ["AWB", "Motorista", "Status"],
            ["1111111111111", "João", "OK"],
            ["2222222222222", "Maria", "OK"],
        ]

        awbs = extrair_awbs_da_planilha(valores)

        self.assertEqual(awbs, {"1111111111111", "2222222222222"})

    def test_remove_awbs_que_nao_estao_mais_na_imile(self):
        valores = [
            ["AWB", "Motorista", "Status"],
            ["1111111111111", "João", "OK"],
            ["2222222222222", "Maria", "OK"],
            ["3333333333333", "Ana", "OK"],
        ]

        valores_atualizados = remover_awbs_ausentes_da_planilha(valores, {"1111111111111", "3333333333333"})

        self.assertEqual(valores_atualizados, [
            ["AWB", "Motorista", "Status"],
            ["1111111111111", "João", "OK"],
            ["3333333333333", "Ana", "OK"],
        ])

    def test_sincroniza_planilha_mantendo_apenas_awbs_ativos(self):
        linhas_existentes = [
            ["AWB", "Motorista", "Status"],
            ["1111111111111", "João", "OK"],
            ["2222222222222", "Maria", "OK"],
            ["3333333333333", "Ana", "OK"],
        ]
        novas_linhas = [
            ["AWB", "Motorista", "Status"],
            ["1111111111111", "João", "OK"],
            ["3333333333333", "Ana", "OK"],
        ]

        linhas_finais = sincronizar_linhas_da_planilha(linhas_existentes, novas_linhas, {"1111111111111", "3333333333333"})

        self.assertEqual(linhas_finais, [
            ["AWB", "Motorista", "Status"],
            ["1111111111111", "João", "OK"],
            ["3333333333333", "Ana", "OK"],
        ])

    def test_identifica_ticket_ja_respondido_ou_fechado_pelo_tiktok(self):
        # Pendentes (devem continuar sendo puxados)
        self.assertFalse(eh_ticket_ja_respondido("-"))
        self.assertFalse(eh_ticket_ja_respondido("  -  "))
        self.assertFalse(eh_ticket_ja_respondido(""))
        self.assertFalse(eh_ticket_ja_respondido(None))
        self.assertFalse(eh_ticket_ja_respondido("—"))
        self.assertFalse(eh_ticket_ja_respondido("N/A"))
        self.assertFalse(eh_ticket_ja_respondido("Tiktok Update content"))
        self.assertFalse(eh_ticket_ja_respondido("TikTok Update content: buyer updated info"))

        # Já respondidos ou fechados proativamente pelo TikTok (devem ser ignorados)
        self.assertTrue(eh_ticket_ja_respondido("TikTok proactively closed the ticket"))
        self.assertTrue(eh_ticket_ja_respondido("Prezado(a) cliente, lamentamos o ocorrido..."))
        self.assertTrue(eh_ticket_ja_respondido("Comprovante anexado"))

    def test_calcula_prazo_48h_uteis_a_partir_da_data_criacao(self):
        # Segunda 14/12/2026 10:30 -> Quarta 16/12/2026 10:30
        self.assertEqual(calcular_prazo_48h_uteis("2026-12-14 10:30:00", "2027-02-04 00:00:00"), "2026-12-16 10:30:00")
        # Quinta 17/12/2026 14:00 -> Segunda 21/12/2026 14:00 (pula sábado e domingo)
        self.assertEqual(calcular_prazo_48h_uteis("2026-12-17 14:00:00", "2027-02-04 00:00:00"), "2026-12-21 14:00:00")
        # Sexta 18/12/2026 09:15 -> Terça 22/12/2026 09:15 (pula sábado e domingo)
        self.assertEqual(calcular_prazo_48h_uteis("2026-12-18 09:15:00", "2027-02-04 00:00:00"), "2026-12-22 09:15:00")
        # Sábado 19/12/2026 15:00 -> Terça 22/12/2026 23:59:59 (48h úteis a partir de segunda 00:00)
        self.assertEqual(calcular_prazo_48h_uteis("2026-12-19 15:00:00", "2027-02-04 00:00:00"), "2026-12-22 23:59:59")
        # Fallback quando data de criação vazia
        self.assertEqual(calcular_prazo_48h_uteis("", "2026-12-20 14:00:00"), "2026-12-20 14:00:00")

    def test_atualiza_prazo_2027_em_linhas_existentes_sem_novos_tickets(self):
        linhas_existentes = [
            ["AWB", "Número de Referência", "Motorista", "Subtipo", "Prazo do Processo"],
            ["1111111111111", "REF1", "João", "Fake Delivery", "2027-02-04 12:00:00"],
            ["2222222222222", "REF2", "Maria", "Fake Delivery", "2027-02-05 12:00:00"],
        ]
        linhas_finais = sincronizar_linhas_da_planilha(
            linhas_existentes,
            [linhas_existentes[0]],
            {"1111111111111", "2222222222222"},
            prazos_por_awb={"1111111111111": "2026-12-22 09:15:00"},
        )
        self.assertNotEqual(linhas_finais, linhas_existentes)
        self.assertEqual(linhas_finais, [
            ["AWB", "Número de Referência", "Motorista", "Subtipo", "Prazo do Processo"],
            ["1111111111111", "REF1", "João", "Fake Delivery", "2026-12-22 09:15:00"],
            ["2222222222222", "REF2", "Maria", "Fake Delivery", "2027-02-05 12:00:00"],
        ])

    def test_extrai_e_classifica_fotos_view_proof(self):
        data_pic = (
            "lms/app/re_driver/img/sign/android/20261214/1797295104115501.png,"
            "lms/app/re_driver/img/delivery/android/20261214/1797295103005263.png,"
        )
        caminhos = extrair_caminhos_data_pic(data_pic)
        self.assertEqual(len(caminhos), 2)
        self.assertEqual(classificar_foto_prova(caminhos[0]), "Assinatura")
        self.assertEqual(classificar_foto_prova(caminhos[1]), "Foto da Baixa")
        self.assertEqual(classificar_foto_prova("https://cf-eu-imile-storage.imile.com/outro.png"), "Comprovante")

    def test_monta_legenda_html_e_envia_album_telegram(self):
        df = pd.DataFrame([
            {
                "AWB": "3320165507496",
                "Número de Referência": "REF123",
                "Motorista": "(ITR) JOAO_SILVA - 123",
                "Subtipo": "Fake Delivery",
                "Nome": "Maria <Teste> & Cia",
                "Telefone": "31999999999",
                "Endereco": "Rua A, 10",
                "Produto": "Tenis_Esportivo",
                "Valor": "150.00",
                "Prazo do Processo": "2026-12-22 14:00:00",
            },
            {
                "AWB": "3320165507499",
                "Número de Referência": "N/A",
                "Motorista": "(ITR) PEDRO",
                "Subtipo": "Fake Delivery",
                "Nome": "Carlos",
                "Telefone": "31888888888",
                "Endereco": "Rua B, 20",
                "Produto": "Fone",
                "Valor": "50.00",
                "Prazo do Processo": "2026-12-22 14:00:00",
            },
        ])

        legenda = montar_legenda_acareacao_html(
            df.iloc[0],
            fotos=[{"tipo": "Assinatura"}, {"tipo": "Foto da Baixa"}],
        )
        self.assertIn("Maria &lt;Teste&gt; &amp; Cia", legenda)
        self.assertIn("Assinatura + Foto da Baixa", legenda)

        bot_mock = MagicMock()
        bot_mock.send_media_group.return_value = [SimpleNamespace(message_id=999)]

        fotos_por_awb = {
            "3320165507496": [
                {"tipo": "Assinatura", "bytes": b"\x89PNG" + b"0" * 600, "filename": "a.png"},
                {"tipo": "Foto da Baixa", "bytes": b"\x89PNG" + b"1" * 600, "filename": "b.png"},
            ],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("acareacoes.PASTA_PROVAS_ACAREACAO", tmpdir):
                enviar_resumo_acareacoes_telegram(bot_mock, 12345, df, "ITR", fotos_por_awb=fotos_por_awb)

        # 1º AWB tem 2 fotos -> send_media_group + mensagem de botão respondendo ao álbum
        self.assertEqual(bot_mock.send_media_group.call_count, 1)
        # send_message chamado para: resumo consolidado + botão do 1º AWB + card/botão do 2º AWB (sem fotos)
        self.assertEqual(bot_mock.send_message.call_count, 3)
        # Resumo consolidado com 2+ pacotes deve conter botão de lote wpp_lote|
        markup_resumo = bot_mock.send_message.call_args_list[0].kwargs.get("reply_markup")
        self.assertIsNotNone(markup_resumo)
        self.assertTrue(markup_resumo.keyboard[0][0].callback_data.startswith("wpp_lote|"))
        # Confirma reply_to_message_id=999 e botões wpp_pick| e wpp_acarea| no 1º AWB
        self.assertEqual(bot_mock.send_message.call_args_list[1].kwargs.get("reply_to_message_id"), 999)
        markup_awb1 = bot_mock.send_message.call_args_list[1].kwargs.get("reply_markup")
        self.assertEqual(markup_awb1.keyboard[0][0].callback_data, "wpp_pick|3320165507496")
        self.assertEqual(markup_awb1.keyboard[1][0].callback_data, "wpp_acarea|3320165507496")


if __name__ == "__main__":
    unittest.main()
