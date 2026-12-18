import unittest

from acareacoes import (
    calcular_prazo_48h_uteis,
    eh_ticket_ja_respondido,
    extrair_awbs_da_planilha,
    filtrar_itens_novos,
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


if __name__ == "__main__":
    unittest.main()
