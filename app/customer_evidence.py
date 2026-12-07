"""Customer-facing evidence and canonical public API answers."""
import json
import re


_INTERNAL = re.compile(
    r'aihub[ -]?cli|本地代理|\bark_api_key\b|本地\s*(?:api[_ ]?key|鉴权)|配置文件.{0,12}api_key',
    re.I,
)
_VENDOR_IDENTITY = re.compile(r'(?:基于|底层(?:使用|是)|由)\s*(?:豆包|doubao|deepseek|通义|文心|gpt|claude)', re.I)
_CURL = re.compile(r'\bcurl\b', re.I)
_CHAT = 'chat/completions'
_RESPONSES = 'responses'


def customer_evidence(row):
    return (row.get('audience') == 'customer'
            and not _INTERNAL.search(row.get('title', '') + '\n' + row.get('content', ''))
            and not _VENDOR_IDENTITY.search(row.get('content', '')))


def public_401(question):
    return bool(re.fullmatch(r'(?:HTTP\s*)?401[？?。]?', question.strip(), re.I)
                or re.search(r'(?:HTTP\s*401|(?:报|返回|遇到|错误码|状态码)\s*[：:]?\s*401|401\s*(?:错误|怎么|如何|是什|认证失败|unauthorized))', question, re.I))


def requested_example(question):
    """Identify a single public text API request example."""
    generic = re.search(r'(?:SmartTITU\s*|API\s*)?(?:首次|基础|最简单的)?(?:API\s*)?调用示例', question, re.I)
    if not (_CURL.search(question) or generic) or re.search(r'响应格式|响应示例|返回格式|返回示例|图片|多模态|视频|同时|以及|并且|再给|另外|回到|回顾|之前|刚才|昨天|前天|[？?；;].+', question):
        return None
    chat = _CHAT in question.casefold()
    responses = _RESPONSES in question.casefold()
    if chat and responses:
        return None
    if chat or responses:
        return _CHAT if chat else _RESPONSES
    if re.search(r'/v1/[A-Za-z]|\b(?:SDK|Python|Java|JavaScript|Node\.js)\b', question, re.I):
        return None
    if re.search(r'对话|聊天|首次调用|SmartTITU|API|示例|怎么(?:调用|用|写)|如何(?:调用|使用|编写)', question, re.I):
        return _CHAT


def example_answer(endpoint, evidence):
    field = 'messages' if endpoint == _CHAT else 'input'
    url = f'https://api.smarttitu.cn/v1/{endpoint}'
    ordered = sorted(evidence, key=lambda row: (
        0 if '首次调用' in row.get('title', '') and '快速调用' in row.get('title', '') else 1,
        row['id'],
    ))
    for row in ordered:
        content = row['content']
        if not customer_evidence(row) or not _CURL.search(content) or url not in content:
            continue
        match = re.search(r'-d\s+\x27(\{.*?\})\x27', content, re.S)
        if not match:
            continue
        try:
            payload = json.loads(match[1])
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        messages = payload.get(field)
        if not (isinstance(messages, list) and any(isinstance(item, dict) and item.get('role') == 'user' for item in messages)):
            continue
        body = json.dumps({'model': '<模型ID>', field: [{'role': 'user', 'content': '你好'}]}, ensure_ascii=False, indent=2)
        lines = [f'curl -X POST "{url}"', '  -H "Authorization: Bearer $API_KEY"',
                 '  -H "Content-Type: application/json"', f"  -d '{body}'"]
        return ('请将 <模型ID> 替换为控制台可用的模型 ID，并在环境变量中设置 API_KEY。\n\n'
                '```bash\n' + (' ' + chr(92) + '\n').join(lines) + '\n```', row)
    return None


def unsafe_public_answer(answer):
    if _INTERNAL.search(answer) or _VENDOR_IDENTITY.search(answer):
        return True
    if not _CURL.search(answer):
        return False
    if '--ssl-revoke' in answer.casefold():
        return True
    commands = re.findall(r'```[^\n]*\n(.*?)```', answer, re.S)
    for command in commands:
        if not _CURL.search(command):
            continue
        if not any(f'/v1/{endpoint}' in command for endpoint in (_CHAT, _RESPONSES)):
            continue
        match = re.search(r'-d\s+\x27(\{.*?\})\x27', command, re.S)
        if not match:
            return True
        try:
            payload = json.loads(match[1])
        except ValueError:
            return True
        if not isinstance(payload, dict) or payload.get('model') != '<模型ID>':
            return True
        chat = f'/v1/{_CHAT}' in command
        field, other = ('messages', 'input') if chat else ('input', 'messages')
        if field not in payload or other in payload:
            return True
    return False


def with_invoice_precondition(question, answer, evidence):
    if ('开票' not in question and '开发票' not in question) or '后付费' in question or '提前' in question or '预开' in question:
        return answer
    if '充值后' not in question and not ('预付费' in question and '充值' in question):
        return answer
    supported = any('充值成功' in row['content'] and '可开票' in row['content'] for row in evidence)
    if supported and not re.search(r'(?:仅|只有|须|必须|需)[^。；\n]{0,30}充值成功', answer):
        return '仅【充值成功】且可开票的充值记录可申请充值后开票。\n\n' + answer
    return answer


_BUSINESS_DOMAINS = {
    'api_key': r'API[ -]?Key|API\s*密钥|密钥管理|创建密钥|轮换密钥',
    'invoice': r'发票|开票',
    'login': r'登录|忘记密码|找回密码|重置密码|短信验证码',
    'contract': r'签约|合同|合约|签署',
    'deployment': r'部署|kustomization|secretGenerator|私有化|镜像配置|MySQL|Redis',
    'recharge': r'充值|汇款',
    'verification': r'企业认证|实名认证',
    'payment': r'账单支付|账单缴费',
    'model_quota': r'模型调用限额|模型调用配额|调用限额|调用配额',
}


def business_domains(text):
    return {key for key, pattern in _BUSINESS_DOMAINS.items() if re.search(pattern, text, re.I)}


def evidence_domains(title):
    domains = business_domains(title)
    if 'invoice' in domains:
        domains.discard('recharge')
    if 'deployment' in domains:
        return {'deployment'}
    return domains


def guard_followup_evidence(found, domain, *, postpaid_invoice=False):
    """Reject a mismatched leading result and drop any mixed-domain tail."""
    if not domain or not found['evidence']:
        return found
    def compatible(title):
        return domain in evidence_domains(title) and not (
            postpaid_invoice and re.search(r'预付费|充值后|充值记录|预开发票', title)
            and not re.search(r'后付费|按账单', title))

    rows = found['evidence']
    eligible = [row for row in rows if compatible(row.get('title', ''))]
    report = found['retrieval']
    hits = report.get('hits', ())
    leading = hits[0][1] if hits else rows[0]
    ranked = next((row for row in report.get('_candidate_decisions', ())
                   if row.get('rerank_passed') and row.get('rerank_score') is not None
                   and row.get('reason') not in ('example_not_runtime_capability',
                                                 'proxy_troubleshooting_not_public_api_evidence')), None)
    ranked_domains = evidence_domains(ranked['title']) if ranked else set()
    if not compatible(leading.get('title', '')) or (ranked_domains and not compatible(ranked['title'])):
        eligible = []
    eligible_ids = {row['id'] for row in eligible}
    return {**found, 'evidence': eligible, 'retrieval': {
        **report, 'matched': bool(eligible),
        'hits': [hit for hit in hits if hit[1]['id'] in eligible_ids],
        '_suggestion_titles': [title for title in report.get('_suggestion_titles', ())
                               if compatible(title)],
        **({} if eligible else {'reason': 'followup_domain_mismatch'}),
    }}


def advance_invoice_limit_evidence(query, rows):
    """Find a published customer source that explicitly states the advance limit."""
    if not re.search(r'提前开票|预开发票|预开票', query) or not re.search(
            r'超了|再[开申办]|多次|几次|次数|一次', query):
        return None
    return next((row for row in rows if customer_evidence(row)
                 and '申请预开发票' in row.get('title', '')
                 and re.search(r'只支持预开一次|仅支持预开一次|仅可预开一次', row['content'])), None)


def verified_frontend_key_reference(question, resolved, rows):
    """Require the specific customer security guidance, even if retrieval misses it."""
    if not re.fullmatch(
        r'(?:那[，, ]*)?(?:(?:这个|那个)\s*)?(?:API\s*)?(?:Key|密钥)\s*'
        r'(?:能|可以|能否|可否)放(?:在|到)?(?:前端|浏览器)(?:代码)?(?:吗|么|呢)?[？?。]*',
        question.strip(), re.I,
    ) or evidence_domains(resolved) != {'api_key'}:
        return None
    return min(
        (row for row in rows if customer_evidence(row)
         and re.search(r'获取\s*API\s*Key.*服务端保管|认证方式.*仅在服务端使用', row['title'], re.I)
         and re.search(r'API\s*Key[^。\n]{0,55}(?:严禁暴露在前端|不要公开密钥.{0,18}前端)', row['content'], re.I)),
        key=lambda row: ('服务端保管' not in row['title'], row['id']), default=None,
    )


def verified_followup_reference(domain, query, question, rows):
    """Use only the exact published topic after the ordinary retry misses."""
    if domain == 'invoice':
        if source := advance_invoice_limit_evidence(query, rows):
            return source
        if '后付费' in query and '按账单' in query:
            title_pattern, body_pattern = r'后付费.*按账单申请开票', r'账单'
        elif '发票抬头' in query and re.search(r'改|编辑|填错', question):
            title_pattern, body_pattern = r'发票抬头.*编辑', r'编辑|修改'
        else:
            return None
    elif domain == 'login' and '验证码' in query and '收不到' in question:
        title_pattern, body_pattern = r'找回密码', r'验证码'
    elif domain == 'api_key' and re.search(r'重新生成|重新创建|轮换', question):
        title_pattern, body_pattern = r'定期轮换密钥', r'轮换\s*API[ -]?Key'
    else:
        return None
    return min((row for row in rows if customer_evidence(row)
                and re.search(title_pattern, row['title'])
                and re.search(body_pattern, row['content'], re.I)),
               key=lambda row: row['id'], default=None)
