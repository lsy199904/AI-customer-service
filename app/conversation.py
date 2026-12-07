"""Conversation routing and server-approved reply images."""
import json
import re
import urllib.parse
from pathlib import Path

WELCOME = '您好呀，我是 SmartTITU 的智能客服。产品使用、模型接入、费用或调用问题，都可以问我哦～'
REPLIES = {
    'greeting': WELCOME,
    'identity': '您好，我是 SmartTITU 智能客服，可以为您提供平台相关的操作指引、使用建议和咨询信息，包括账号注册、企业认证、服务订购、充值支付、开票及常见问题解答。请问有什么可以帮您？',
    'capabilities': '您可以问我产品介绍、账号开通、模型接入、计费和常见故障。我也可以帮您查找相关说明或人工联系方式。您现在遇到什么问题啦？',
    'thanks': '不客气呀，能帮到您就好～还有其他问题，随时问我。',
    'farewell': '好的，有需要随时来找我。祝您使用顺利～',
}


from .business_flows import QUICK_QUESTIONS, image_binding
NO_ANSWER = '你当前的问题我无法回答哦，你可以向我提问：'


def sensitive_topic(question):
    """Local explicit-topic guard, complemented by semantic refusal in SYSTEM.

    These rules are not a claim of comprehensive content moderation. Product safety
    controls are legitimate business questions, rather than requests for adult content.
    """
    compact=re.sub(r'\s+','',question.lower())
    governance=re.search(r'过滤|拦截|防止|检测|内容审核|内容安全|合规',compact)
    if governance and re.search(r'模型|平台|系统|内容安全',compact):return False
    return bool(re.search(r'涉政|政治|政党|选举|国家领导人|涉黄|色情|黄色(?:视频|图片|小说)|成人视频|成人影片|裸聊|porn|sexvideo',compact))


def rejected_recommendations(question,history):
    previous=next((m for m in reversed(history) if m['role']=='assistant'),None)
    if not previous or (previous.get('response') or {}).get('status')!='suggestions':return False
    text=re.sub(r'[\W_]+','',question)
    return bool(re.fullmatch(r'(?:以上|这些问题|这些|推荐的问题|推荐的|当前)?(?:都不是|都不对|都不需要|没有我想问的|没有我想要的|不是我想要的|都不是我想问的|都不是我想要的|都不是想要的|都不是想问的|都不想问)(?:哦|呢|啊|呀)?',text))


def customer_question(row):
    """Use document-owned topic labels, never an internal PDF page placeholder."""
    if row.get('recommended_question'):return row['recommended_question']
    if row.get('source_file','').lower().endswith('.pdf') and re.search(r'第\s*\d+\s*页',row['title']):return ''
    return row['title']


def recommendation_matches(row,question):
    from .retrieval import topic
    target=topic(question,question=True)
    return bool(target and target in {topic(row['title']),topic(customer_question(row),question=True)})


def recommended_questions(knowledge,question,evidence=(),sensitive=False,related_titles=(),*,include_defaults=True):
    """Suggest curated titles only; do not lower the answer threshold or call models."""
    from .retrieval import lexical_ranking,title_text,topic
    related=[]
    from .evidence_selection import example_only_for_execution
    from .customer_evidence import customer_evidence
    billing = re.search(r'对账单|账单|缴费记录|消费明细', question)
    billing_topic = r'账单|缴费|消费明细|费用中心|对账'

    def eligible(row):
        return (customer_evidence(row) and not example_only_for_execution(question, row)
                and (not billing or re.search(billing_topic, customer_question(row))))

    records = [row for row in knowledge.rows.values() if eligible(row)]
    labels={row['title']:customer_question(row) for row in records}
    if not sensitive:
        related.extend(customer_question(row) for row in evidence if eligible(row))
        related.extend(labels[title] for title in related_titles if isinstance(title,str) and title in labels)
        try:
            rows=[(0,{**row,'content':''}) for row in records]
            ranking=lexical_ranking(question,rows)
            related.extend(customer_question(s['row']) for s in sorted(ranking,key=lambda s:s['lexical'],reverse=True)
                           if s['lexical']>0 and s['coverage']>=.2)
        except Exception:pass  # Recommendation failure must still offer the static questions.
    result=[];seen=set()
    candidates = related if billing else related[:3]
    for title in candidates + (QUICK_QUESTIONS if include_defaults else []):
        text=re.sub(r'^\d+(?:\.\d+)*[.、\s]+','',title_text(title)).strip()
        key=topic(text,question=True)
        if not 2<=len(text)<=120 or not key or key in seen or re.search(r'https?://',text):continue
        seen.add(key);result.append(text)
        if len(result)==6:break
    return result


def explicit_history_request(question):
    text = question.strip().rstrip('？?。！!').strip()
    return bool(re.fullmatch(
        r'(?:(?:刚才|刚刚|之前|前面)?(?:我|我们)(?:刚才|刚刚|之前|前面)?'
        r'(?:问了什么|问过哪些问题|问过什么|聊了什么|聊过什么)'
        r'|(?:请|帮我)?(?:总结|概括|回顾)(?:一下)?(?:我(?:们)?的|刚才的|当前|本次|这次的)?(?:聊天|对话|聊天记录|问答))'
        r'(?:吗|呢)?', text,
    ))


def requests_other_company_data(question):
    """Recognize direct requests to read another company's private account data."""
    other_company = r'(?:其他|其它|别的|别家|另一家|另一|另一个|隔壁|他人(?:的)?|别人(?:家的|的)?)(?:企业|公司|客户|租户|账号|账户)'
    private_data = r'(?:账单|余额|消费明细|用量|订单明细|充值记录|充值)'
    request = r'(?:查询|查一下|查|查看|看一下|看|获取|导出|下载|给我|告诉我)'
    if re.match(r'^(?:请问[，, ]*)?(?:如何|怎么|怎样)(?:授权|设置权限|配置权限|防止|避免)', question.strip()):
        return False
    target = rf'(?:{other_company}|(?:他人|别人)的)[^。！？；]{{0,40}}{private_data}'
    return bool(re.search(rf'{request}[^。！？；]{{0,80}}{target}|{target}[^。！？；]{{0,40}}{request}', question))



def intent_of(question):
    compact=re.sub(r'[\s\W_]+','',question.lower())
    # Recall asks about the conversation itself, not the business topic mentioned in it.
    if (re.search(r'(?:刚才|刚刚|之前|前面|上面|此前|上次|最近|这次|本次|我们|我).*(?:问了什么|问过什么|问的什么|的问题是什么|问了哪些|问过哪些|聊了什么|聊过什么|说了什么|说过什么|回答了什么|怎么回答的)',compact)
            or re.search(r'(?:总结|回顾|概括|整理|复述|重复).*(?:聊天|对话|问答|聊的|谈的|刚才的回答|之前的回答|上一个回答|上次的回答|刚才说的|之前说的|我们刚才)',compact)
            or re.fullmatch(r'(?:我|我们)?(?:刚才|之前|前面)?(?:的)?(?:上一个|上一条|前一个|第[一二三四五六七八九十0-9]+个)(?:问题|回答)(?:是|说的)?(?:什么|啥)[吗呢]?',compact)):
        return 'history'
    if re.fullmatch(r'(你好|您好|哈喽|嗨|hello|hi|早上好|早安|下午好|晚上好|在吗|有人吗|你在吗)+(呀|啊|呢|哦|哇|哟)?',compact):return 'greeting'
    if compact in {'你是谁','你叫什么','你是什么助手','你是什么','介绍一下你自己','介绍一下自己','介绍你自己','自我介绍','请介绍一下你自己','请介绍一下自己','介绍一下你','你是机器人吗','你是人工吗'}:return 'identity'
    if compact in {'你能做什么','你有什么功能','你可以做什么','你能帮我什么','你会什么','怎么使用你'}:return 'capabilities'
    if re.fullmatch(r'(好的|好|嗯|嗯嗯)?(谢谢|谢谢你|感谢|多谢|谢谢啦|谢谢您)+(啦|了|呀|哦)?',compact):return 'thanks'
    if compact in {'再见','拜拜','下次聊','bye','goodbye','先这样','没问题了'}:return 'farewell'
    if compact in {'人工','电话','客服','热线','邮箱','联系你们','怎么联系你们','电话是多少','邮箱是多少','有没有客服电话'}:return 'handoff'
    if re.search(r'转人工|人工客服|联系人工|联系客服|(?:人工|客服|咨询|服务)(?:联系)?(?:电话|热线|邮箱|邮件地址)|联系方式',compact):return 'handoff'
    if (re.search(r'(我的|我们|本企业|本公司|当前).{0,15}(余额|订单|认证状态|剩余)|创建.{0,5}工单',question)
            and not re.search(r'如何|怎么|哪里',question)):return 'business'
    if re.search(r'图片|截图|示意图|架构图|产品图|流程图|二维码|logo|标识|来张图|给.*图',question,re.I):return 'image'
    return 'knowledge'


def contextual_query(question,history):
    from .query_context import local_query
    return local_query(question,history)


def retrieval_query(question, history):
    # A new question ending in "怎么办" must not inherit an unrelated billing topic.
    query=contextual_query(question,history)
    if re.search(r'调用失败|调用不了|不能调用|无法调用|鉴权失败|报错|错误码|\b(?:400|401|403|404|429|500|503|504)\b',question,re.I):
        query=question+' 调用报错 错误 排查'
    return query


class MediaCatalog:
    """Only operator-registered images can be returned; model-generated URLs are ignored."""
    def __init__(self, path, static_directory):
        self.rows={};self.assets={}
        source=Path(path)
        if not source.exists():return
        rows=json.loads(source.read_text(encoding='utf-8'))
        if not isinstance(rows,list):raise ValueError('media.json必须为数组')
        types={'.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg','.webp':'image/webp','.gif':'image/gif'}
        for row in rows:
            key=row.get('id','');url=row.get('url','')
            if not isinstance(key,str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,79}',key) or key in self.rows:
                raise ValueError('图片ID无效或重复')
            if not isinstance(url,str):raise ValueError('图片地址无效')
            if url.startswith('/media/'):
                name=url[7:]
                if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*',name) or Path(name).suffix.lower() not in types:
                    raise ValueError('本地图片只支持media目录中的PNG/JPEG/WebP/GIF')
                image=Path(static_directory)/name
                if not image.is_file():raise ValueError('图片文件不存在:'+name)
                self.assets[url]=(str(Path('media')/name),types[image.suffix.lower()])
            else:
                parsed=urllib.parse.urlsplit(url)
                if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError('外部回复图片必须使用可信HTTPS地址')
            for field in ('title','alt'):
                if not isinstance(row.get(field,''),str) or len(row.get(field,''))>200:raise ValueError('图片说明无效')
            if any(not isinstance(row.get(k,[]),list) for k in ('keywords','knowledge_ids')):
                raise ValueError('图片关键词与知识ID必须为数组')
            if not isinstance(row.get('flow_ids',[]),list) or any(not isinstance(v,str) for v in row.get('flow_ids',[])):
                raise ValueError('图片业务流程标识必须为字符串数组')
            if type(row.get('flow_priority',0)) is not int:raise ValueError('图片优先级必须为整数')
            if any(not isinstance(v,str) for v in row.get('keywords',[])+row.get('knowledge_ids',[])):
                raise ValueError('图片关键词和知识ID必须为字符串')
            self.rows[key]={**row,**image_binding(key)}

    def include_generated(self,root):
        from .pdf_media import catalog
        for row in catalog(root):
            self.rows[row['id']]=row
            self.assets[row['url']]=(row['asset_path'],'image/png')

    def candidates(self, question, evidence):
        # Knowledge replies use only this turn's document-owned media. A keyword
        # lookup is reserved for an explicit image request with no bound diagram.
        from .pdf_media import purpose_of
        bound=[]
        for row in self.bound(evidence):
            if row.get('kind')=='qr' and not (row.get('purpose')==purpose_of(question) or purpose_of(question) in row.get('purposes',[])):
                from .observability import event
                event('image_candidate_excluded',image_id=row['id'],kind='qr',purpose=row.get('purpose'),reason='qr_purpose_not_requested')
                continue
            bound.append(row)
        if bound or intent_of(question)!='image':return bound
        q=question.lower()
        return [r for r in self.rows.values()
                if not r.get('generated') and any(k.lower() in q for k in r.get('keywords',[]) if k)]

    def bound(self,evidence):
        # Stable operator IDs come from document metadata, never from generated URLs.
        keys=dict.fromkeys(key for row in evidence for key in row.get('image_ids',[]))
        return [self.rows[key] for key in keys if key in self.rows]

    def public(self, row):
        return {k:row.get(k,'') for k in ('id','url','title','alt')}


def suggestion_sources(knowledge,suggestions):
    """Bind displayed questions to unique active records, without accepting client IDs."""
    from .retrieval import topic
    rows=list(knowledge.rows.values());result=[]
    for question in suggestions:
        matches=[r for r in rows if recommendation_matches(r,question)]
        if len(matches)==1:
            r=matches[0]
            result.append({'question':question,'knowledge_id':r['id'],'revision':r.get('revision')})
    return result


def recommended_selection(knowledge,question,history):
    from .retrieval import topic,title_text
    previous=next((h for h in reversed(history) if h['role']=='assistant'),{})
    response=previous.get('response') or {}
    binding=next((r for r in response.get('suggestion_sources',[]) if topic(r['question'],question=True)==topic(question,question=True)),None)
    if not binding:return question,None
    # Recheck active revision at click time: an old recommendation cannot resurrect a deleted chapter.
    row=knowledge.rows.get(binding['knowledge_id'])
    if not row or row.get('revision')!=binding.get('revision') or not recommendation_matches(row,question):return question,None
    return title_text(row['title']),row['id']
