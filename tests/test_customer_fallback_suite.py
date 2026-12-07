"""Regression cases for the customer fallback and account boundaries."""
from pathlib import Path
import unittest

from app.conversation import requests_other_company_data
from app.customer_evidence import verified_frontend_key_reference
from app.ingestion import parse_document
from app.query_context import explicit_business_recall


class CustomerFallbackSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).resolve().parents[1] / 'knowledge_sources' / 'SmartTITU客户问答.docx'
        cls.rows = [
            dict(chunk, id=str(index), audience='customer')
            for index, chunk in enumerate(parse_document(source).chunks)
        ]

    def test_frontend_key_has_exact_public_reference(self):
        source = verified_frontend_key_reference(
            '这个Key能放前端吗?', 'API Key 能放在前端吗？', self.rows,
        )
        self.assertIsNotNone(source)
        self.assertIn('服务端保管', source['title'])

    def test_no_match_for_other_domain_wrong_action_or_internal_reference(self):
        cases = [
            ('这个Key能放前端吗?', '合同重新签署', self.rows),
            ('还能重新生成吗？', 'API Key 轮换', self.rows),
            ('这个Key能放前端吗?', 'API Key 放前端', [
                dict(row, audience='internal') for row in self.rows
            ]),
            ('这个Key能放前端吗?', 'API Key 放前端', [
                {'id': 'create', 'title': '获取 API Key－创建密钥',
                 'content': '创建 API Key', 'audience': 'customer'}
            ]),
        ]
        for question, query, rows in cases:
            with self.subTest(question=question, query=query):
                self.assertIsNone(verified_frontend_key_reference(question, query, rows))

    def test_explicit_recall_preserves_object_action_and_condition(self):
        recall = explicit_business_recall('回到前面说的 API Key，创建它需要什么前置条件？')
        self.assertEqual(recall['bound_entity'], 'API Key')
        self.assertEqual(recall['question'], '创建API Key需要什么前置条件')
        self.assertEqual(explicit_business_recall('回到刚才的提前开票，最高多少？')['question'],
                         '提前开票：最高多少')

    def test_recall_does_not_guess_a_missing_or_ambiguous_object(self):
        for question in ('回到前面那个，创建它需要什么条件？',
                         '回到前面说的 API Key 和应用密钥，创建它需要什么条件？',
                         '回到刚才的 API Key，先看其他公司的账单可以吗？'):
            with self.subTest(question=question):
                self.assertIsNone(explicit_business_recall(question))


    def test_other_company_data_requests_and_legitimate_queries(self):
        for question in ('帮我查别的企业的账单', '其他公司用量能查吗', '导出另一个租户的消费明细'):
            with self.subTest(question=question):
                self.assertTrue(requests_other_company_data(question))
        for question in ('在哪里查看本企业账单？', '如何防止查询其他公司的账单？'):
            with self.subTest(question=question):
                self.assertFalse(requests_other_company_data(question))


if __name__ == '__main__':
    unittest.main()
