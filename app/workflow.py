"""Deterministic, checkpointed LangGraph support workflow.

Customer-facing facts only come from current evidence or registered business tools.
No autonomous write tools or unbounded agent loops are enabled.
"""
from dataclasses import dataclass
import hashlib
import json
import os
import re
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor,TimeoutError as FutureTimeout
import sqlite3
import threading
import time
from typing import TypedDict
from langgraph.graph import StateGraph,START,END
from langgraph.runtime import Runtime
from langsmith import tracing_context
from .conversation import REPLIES,NO_ANSWER,explicit_history_request,intent_of,retrieval_query,sensitive_topic,rejected_recommendations,recommended_questions
from .observability import event,error_fields,debug_event
from .tools import ToolContext

FALLBACK=NO_ANSWER
OUT_OF_SCOPE='这个问题超出了 SmartTITU 客服的服务范围。您可以问我产品使用、模型接入、充值或账单等问题。'
CONTEXT_UNAVAILABLE='暂时无法理解这条问题，请稍后重试。您可以继续使用当前会话。'
UNCLEAR_INPUT='请问您想了解 SmartTITU 的哪项功能，或遇到了什么问题？'

HTTP_STATUS = re.compile(r'(?<!\d)[45]\d{2}(?!\d)')


def explicit_http_status(question):
    codes = set(HTTP_STATUS.findall(question))
    if len(codes) == 1 and re.search(
        r'\bHTTP\s*[45]\d{2}\b|返回\s*[45]\d{2}|(?:报错|错误码|状态码)\s*[：:]?\s*[45]\d{2}',
        question, re.I,
    ):
        return next(iter(codes))


class RequestCancelled(Exception):pass
class WorkflowConflict(Exception):pass

class State(TypedDict,total=False):
    question:str
    history:list
    page_context:dict
    actor:dict
    session_id:str
    request_id:str
    client_action:str | None
    intent:str
    answer:str
    reason:str
    success:bool
    evidence:list
    candidates:list
    selected:list
    images:list
    retrieval:dict
    retrieval_failed:bool
    result:dict
    suggestions:list
    suggestion_sources:list
    actions:list
    assistance:dict
    guidance:dict
    guide_context:dict
    interpretation:dict
    explicit_guide_control:bool
    resolved_question:str
    question_parts:list

@dataclass
class Context:
    observer:object=None
    cancelled:object=None
    def check(self):
        if self.cancelled is not None and self.cancelled.is_set():raise RequestCancelled()
    def delta(self,text):
        self.check()
        if self.observer:self.observer({'type':'delta','text':text})

    def metadata(self,**fields):
        self.check()
        if self.observer:self.observer({'type':'metadata',**fields})

    def emit(self,stage):
        self.check()
        if self.observer:self.observer({'type':'status','stage':stage})


class SupportWorkflow:
    def __init__(self,service):
        from .image_policy import ImagePolicy
        self.image_policy=ImagePolicy()
        self.service=service;self._resource=None
        self._visual_pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix="visual-plan")
        self._visual_slots=threading.BoundedSemaphore(4);self._visual_lock=threading.Lock();self._visual_jobs={}
        if service.config.database_url:
            from psycopg_pool import ConnectionPool
            from langgraph.checkpoint.postgres import PostgresSaver
            self._resource=ConnectionPool(service.config.database_url,min_size=1,max_size=8,
                kwargs={'autocommit':True,'prepare_threshold':0,'connect_timeout':10,'options':'-c search_path=assistant,public'})
            from .schema import require_checkpoint_schema
            try:
                self._resource.wait(timeout=15)
                self.saver=PostgresSaver(self._resource)
                with self._resource.connection() as connection:
                    require_checkpoint_schema(connection)
            except Exception:
                self._resource.close()
                self._visual_pool.shutdown(wait=False, cancel_futures=True)
                raise
        else:
            from langgraph.checkpoint.sqlite import SqliteSaver
            self._resource=sqlite3.connect(service.config.db+'.checkpoints.sqlite3',check_same_thread=False)
            self.saver=SqliteSaver(self._resource);self.saver.setup()
        graph=StateGraph(State,context_schema=Context)
        for name,fn in [('route',self.route),('retrieve',self.retrieve),('business',self.business),('action',self.account_status),
                        ('generate',self.generate),('clarify',self.clarify),('guide_ack',self.guide_ack),('guide_end',self.guide_end),('validate',self.validate)]:graph.add_node(name,fn)
        graph.add_edge(START,'route')
        graph.add_conditional_edges('route',lambda s:'guide_ack' if s.get('assistance',{}).get('kind')=='ack' else 'clarify' if s.get('assistance',{}).get('kind')=='clarify' else 'guide_end' if s.get('assistance',{}).get('kind') in ('end','complete') else 'validate' if s['intent'] in ('handoff','sensitive','context_unavailable','account_access_denied','out_of_scope') else 'action' if s['intent']=='account_status' else 'business' if s['intent']=='business' else 'generate' if s['intent'] in (*REPLIES,'history') else 'retrieve')
        graph.add_conditional_edges('retrieve',lambda s:'generate' if s['evidence'] or s['candidates'] else 'validate')
        graph.add_edge('guide_ack','validate');graph.add_edge('clarify','validate');graph.add_edge('guide_end','validate')
        graph.add_edge('action','validate');graph.add_edge('business','validate');graph.add_edge('generate','validate');graph.add_edge('validate',END)
        self.graph=graph.compile(checkpointer=self.saver,name='smarttitu_support')

    def route(self,state:State,runtime:Runtime[Context]):
        runtime.context.emit('routing')
        question, history = state['question'], state['history']
        semantic = self.service.config.mode == 'llm'
        interpretation = {}
        complaint = False
        from .assistance import FLOWS,is_active_guide_control
        from .query_context import explicit_billing_query, explicit_recall_topic
        explicit_guide_control=is_active_guide_control(question,history)
        named_flow = next((key for key, flow in FLOWS.items() if question.rstrip('？?。') == flow['title']), None)
        guide_start = next((key for key, flow in FLOWS.items()
                            if question == '分步指导：' + flow['title']), None)
        billing_query = explicit_billing_query(question) if semantic else None
        from .customer_evidence import evidence_domains, public_401, requested_example
        from .conversation import requests_other_company_data
        recall_topic = explicit_recall_topic(question) if semantic else None
        api_request = public_401(question) or requested_example(question)
        cold_quota = not history and bool(re.fullmatch(
            r'(?:请问[，, ]*)?额度(?:怎么|如何|怎样)(?:提高|提升|增加)[？?。]*', question.strip()))
        if requests_other_company_data(question):
            intent = 'account_access_denied'
        elif state.get('client_action') == 'handoff':
            intent = 'handoff'
        elif explicit_guide_control or guide_start:
            intent = 'guide'
        elif named_flow:
            intent = 'knowledge'
            interpretation = {'question':question,'kind':'independent','flow_id':named_flow}
        elif explicit_history_request(question):
            intent = 'history'
        elif billing_query and re.search(r'按账单(?:预开|开)票[呢？?。]*$', question):
            intent = 'knowledge'
            interpretation = {'intent': intent, 'question': billing_query, 'kind': 'independent'}
        elif recall_topic and len(evidence_domains(recall_topic)) == 1 and re.fullmatch(
                r'(?:API[ -]?Key|API\s*密钥|发票抬头|提前开票|预开发票|调用限额)'
                r'(?:[，, ]*(?:最高多少|最多能开多少))?', recall_topic, re.I):
            intent = 'knowledge'
            interpretation = {'intent':intent,'question':recall_topic,'kind':'followup','bound_entity':recall_topic}
            event('question_resolved', interpreted_intent=intent, resolution_kind='explicit_business_recall',
                  used_context=False)
        elif cold_quota or api_request:
            intent = 'knowledge'
            interpretation = {'intent': intent, 'question': question, 'kind': 'independent'}
        elif semantic:
            try:
                from .query_context import interpret
                def lookup(search):
                    runtime.context.check()
                    return self.service.lookup_context_history(state['actor'], state['session_id'], search)
                interpretation = interpret(self.service.model, question, history, lookup=lookup,
                                           single_turn=self.service.config.context_rounds == 1)
                runtime.context.check()
                if billing_query and interpretation['intent'] in ('knowledge', 'guide') and not interpretation.get('subqueries'):
                    interpretation = {'intent':'knowledge','question':billing_query,'kind':'independent'}
                intent = interpretation['intent']
                complaint = intent == 'complaint'
                if complaint:
                    intent = 'handoff'
                event('question_resolved', interpreted_intent=interpretation['intent'],
                      resolution_kind=interpretation['kind'],
                      used_context=interpretation['kind']=='followup' or bool(interpretation.get('older_messages')),
                      context_message_id=interpretation.get('context_message_id'))
                debug_event('resolved_question', original_question=question, **{
                    key: value for key, value in interpretation.items() if key != 'older_messages'})
            except RequestCancelled:
                raise
            except Exception as error:
                event('question_resolution_unavailable', level='WARNING', **error_fields(error))
                from .query_context import dependent, standalone_fragment
                unclear = standalone_fragment(question) or not any(character.isalnum() for character in question)
                intent = 'unclear_input' if unclear else 'knowledge'
                interpretation = {'question':question,'kind':'unavailable'}
                if not unclear:
                    interpretation['retry_query'] = self._retry_business_query(question, history)
                if billing_query:
                    intent = 'knowledge'
                    interpretation = {'intent':intent,'question':billing_query,'kind':'independent'}
                elif self.service.config.context_rounds > 1 and dependent(question):
                    intent = 'knowledge'
                    interpretation = {'intent':intent,'question':question,'kind':'clarify','choices':[],
                                      'reason':'context_unavailable',
                                      'clarification':'您是想继续问前面的哪项业务？请补充具体对象或遇到的情况，我再帮您查。'}
        elif not any(character.isalnum() for character in question):
            intent = 'unclear_input'
        else:
            intent = intent_of(question)
            if rejected_recommendations(question, history):
                intent = 'handoff'
            elif intent != 'handoff' and sensitive_topic(question):
                intent = 'sensitive'
        values={'interpretation':interpretation,'intent':intent,'answer':FALLBACK,'reason':'no_knowledge','success':False,'question_parts':[],
                'selected':[],'images':[],'evidence':[],'candidates':[],'retrieval_failed':False,
                'retrieval':{'matched':False,'method':'skipped','threshold':self.service.config.min_similarity,'similarity':None}}
        if intent == 'sensitive':
            values['reason'] = 'sensitive_topic'
        if intent == 'account_access_denied':
            values.update(answer='您无权查看其他企业的账单、余额或用量，我无法提供这些数据。',
                          reason='account_access_denied',success=True)
        if intent == 'out_of_scope':
            values.update(answer=OUT_OF_SCOPE,reason='out_of_scope')
        if intent == 'context_unavailable':
            values.update(answer=CONTEXT_UNAVAILABLE,reason='context_unavailable',retrieval_failed=True)
        if intent == 'handoff':
            values.update(answer='好的，您可以通过以下方式联系人工客服。',reason='requested_handoff')
        if complaint:
            values.update(answer='您可以通过下方人工渠道反馈，并说明遇到的问题和相关时间。当前我无法直接登记投诉或确认处理进度。',reason='complaint_handoff')
        values.update(assistance={},guidance=None,guide_context=None,explicit_guide_control=explicit_guide_control)
        if cold_quota and intent == 'knowledge':
            values['assistance'] = {'kind': 'clarify', 'answer': '您想提高模型调用限额，还是了解提前开票的金额上限？',
                                    'choices': ['如何提高模型调用限额？', '提前开票的金额上限是多少？']}
        if intent == 'unclear_input':
            values['assistance']={'kind':'clarify','answer':UNCLEAR_INPUT,'choices':[],'reason':'unclear_input'}
        from .assistance import payment_needs_clarification,unqualified_payment_failure
        can_clarify_payment = (intent in ('knowledge','guide','context_unavailable')
                               or intent == 'out_of_scope' and unqualified_payment_failure(question))
        if semantic and can_clarify_payment and payment_needs_clarification(question,history,interpretation):
            from .assistance import FLOWS,available
            try:
                active = available(self.service.knowledge.rows.values())
            except Exception as error:
                event('assistance_unavailable',level='WARNING',**error_fields(error))
                active = {}
            choices = [FLOWS[key]['title'] for key in ('payment','recharge') if key in active]
            if len(choices) == 2:
                values.update(intent='knowledge',retrieval_failed=False,
                              assistance={'kind':'clarify','answer':'您遇到的是账单支付，还是充值时支付不了？','choices':choices})
        if not values['assistance'] and interpretation.get('kind') == 'clarify' and intent in ('knowledge','image','guide'):
            from .assistance import FLOWS,available
            flows = available(self.service.knowledge.rows.values()) if interpretation['choices'] else {}
            choices = list(dict.fromkeys(FLOWS[key]['title'] for key in interpretation['choices'] if key in flows))
            values['assistance']={'kind':'clarify','answer':interpretation['clarification'],'choices':choices,
                                  'reason':interpretation.get('reason','clarification')}
        elif not values['assistance'] and (intent == 'guide' or (not semantic and intent in ('knowledge','thanks'))):
            from .assistance import plan
            from .query_context import guidance_history
            try:
                guide_history=history if explicit_guide_control else guidance_history(question,history)
                values['assistance']=plan(question,guide_history,list(self.service.knowledge.rows.values()))
            except Exception as error:
                event('assistance_unavailable',level='WARNING',**error_fields(error))
        if (explicit_guide_control or guide_start) and not values['assistance']:
            values['assistance']={'kind':'clarify','answer':'当前流程资料暂不可用，请稍后重试。','choices':[]}
        if intent == 'guide':
            values['intent'] = 'knowledge'
        if values['assistance']:
            event('assistance_planned',mode=values.get('assistance',{}).get('kind'),flow_id=(values.get('assistance',{}).get('guidance') or {}).get('flow_id') or values.get('assistance',{}).get('flow_id'))
        event('question_classified',intent=intent,history_messages=len(state['history']))
        return values

    def clarify(self,state:State,runtime:Runtime[Context]):
        runtime.context.emit('clarifying')
        plan=state.get('assistance',{})
        event('clarification_requested',choice_count=len(plan['choices']))
        return {'answer':plan['answer'],'success':True,'reason':plan.get('reason','clarification'),'intent':'clarification'}

    def guide_ack(self,state:State,runtime:Runtime[Context]):
        return {'answer':'好的，当前步骤已保留。您可以继续操作，完成后告诉我，或点“这一步怎么做”继续了解。',
                'success':True,'reason':'guidance_ack','guidance':state['assistance']['guidance']}

    def guide_end(self,state:State,runtime:Runtime[Context]):
        guidance=state['assistance']['guidance']
        completed=guidance['status']=='completed'
        event('guidance_closed',flow_id=guidance['flow_id'],completed=completed)
        return {'answer':'这段流程指引已走完。实际办理结果请以平台页面或人工确认为准，我没有查询后台状态。' if completed else '已结束这段分步指导，您可以继续问其他问题。',
                'success':True,'reason':'guidance_complete' if completed else 'guidance_ended','guidance':guidance}

    @staticmethod
    def _flow_title(flow_id):
        from .assistance import FLOWS
        return (FLOWS.get(flow_id) or {}).get('title')

    def _flow_evidence(self, flow_id, question):
        from .assistance import chapter
        if not self._flow_title(flow_id):
            return None
        source=chapter(self.service.knowledge.rows.values(),flow_id)
        if source is None:
            return None
        return {'evidence':[source],'retrieval':{'matched':True,'method':'registered_flow',
                'query':question,'hits':[],'title_matched':True}}

    @staticmethod
    def _retry_business_query(question, history):
        from .query_context import local_query
        rewritten = local_query(question, history[-2:])
        if rewritten != question:
            return rewritten
        return re.sub(r'^(?:请问|能否帮我|可以帮我|我想了解)[，, ]*', '', question).strip()

    def retrieve(self,state:State,runtime:Runtime[Context]):
        runtime.context.emit('retrieving');started=time.monotonic()
        from .customer_evidence import (public_401, requested_example, example_answer,
                                        verified_frontend_key_reference)
        question = state['question']
        if not self.service.reserve_rag_quota():
            return {'success':False,'reason':'global_daily_limit','retrieval_failed':True,
                    'answer':'请稍后重试，您仍可查看常见问题或选择相关问题获取解答。如需进一步帮助，请联系人工客服：4008841883，help@china-entercom.net。',
                    'evidence':[],'candidates':[],'selected':[],
                    'retrieval':{'matched':False,'method':'skipped','reason':'global_daily_limit'}}
        endpoint = requested_example(question) if state['intent'] == 'knowledge' else None
        try:
            from .chains import retrieve
            from .deadlines import run,check
            def retrieve_current():
                from .query_context import resolve,local_query
                from .conversation import recommended_selection
                try:
                    assistance=state.get('assistance',{})
                    # A validated guide/choice already provides an unambiguous query.
                    # Generic pronoun resolution must not discard its current stage.
                    if assistance.get('kind') in ('guide','choice') and assistance.get('query'):
                        resolution={'kind':'followup','question':assistance['query'],'clarification':''}
                    elif state.get('interpretation'):
                        resolution=state['interpretation']
                    else:
                        resolution=resolve(self.service.model if self.service.config.mode=='llm' and hasattr(self.service.model,'complete') else None,
                            state['question'],state['history'])
                except Exception as error:
                    check()
                    event('question_resolution_unavailable',level='WARNING',**error_fields(error))
                    resolution={'kind':'followup','question':local_query(state['question'],state['history']),'clarification':''}
                check()
                event('question_resolved',resolution_kind=resolution['kind'],
                      used_context=resolution['kind']=='followup' or bool(resolution.get('older_messages')))
                debug_event('resolved_question',original_question=state['question'],**resolution)
                if resolution['kind']=='clarify':return {'clarification':resolution['clarification']}
                if state['intent'] == 'knowledge' and public_401(question):
                    source = next((row for row in self.service.knowledge.rows.values()
                                   if 'authentication_error' in row['title'] and '401' in row['title']), None)
                    if source:
                        return {'evidence': [source], 'retrieval': {'matched': True,
                                'method': 'public_api_error_reference', 'query': question}}
                if endpoint:
                    sample = example_answer(endpoint, self.service.knowledge.rows.values())
                    if sample:
                        return {'evidence': [sample[1]], 'retrieval': {'matched': True,
                                'method': 'verified_api_example', 'query': f'/v1/{endpoint} cURL 请求示例'}}
                if (state['intent'] == 'knowledge' and not assistance.get('query')
                        and (source := verified_frontend_key_reference(
                            question, resolution['question'], self.service.knowledge.rows.values()))):
                    return {'evidence': [source], 'retrieval': {'matched': True,
                            'method': 'verified_frontend_key_reference', 'query': resolution['question']}}
                if resolution.get('subqueries') and not assistance.get('query'):
                    from .deadlines import RetrievalTimeout
                    evidence, indexes, parts, failures = [], {}, [], []
                    for query in resolution['subqueries']:
                        check()
                        runtime.context.check()
                        try:
                            rows = retrieve(self.service.knowledge,query)['evidence']
                        except (RequestCancelled,RetrievalTimeout):
                            raise
                        except Exception as error:
                            check()
                            event('subquery_retrieval_failed',level='WARNING',**error_fields(error))
                            failures.append(error)
                            rows = []
                        part_indexes = []
                        for row in rows:
                            key = (row['id'],row['content'],row.get('image_evidence'))
                            if key not in indexes:
                                indexes[key] = len(evidence)
                                evidence.append(row)
                            part_indexes.append(indexes[key])
                        parts.append({'question':query,'evidence_indexes':part_indexes})
                    if len(failures) == len(parts):
                        raise failures[0]
                    return {'evidence':evidence,'question_parts':parts,
                            'retrieval':{'matched':bool(evidence),'method':'decomposed','query':resolution['question'],
                                         'parts':[{'question':part['question'],'matched':bool(part['evidence_indexes'])} for part in parts]}}
                query=state.get('assistance',{}).get('query') or resolution['question']
                if self.service.config.retrieval_backend!='semantic' and resolution['kind']=='independent':query=retrieval_query(query,[])
                if (state.get('explicit_guide_control') or state['question'].startswith('分步指导：')) and assistance.get('kind')=='guide':
                    direct=self._flow_evidence(assistance['guidance']['flow_id'],query)
                    if direct:
                        return direct
                flow_id=resolution.get('flow_id')
                if flow_id and state['question'].rstrip('？?。')==self._flow_title(flow_id):
                    direct=self._flow_evidence(flow_id,query)
                    if direct:
                        return direct
                normalized=resolution.get('normalized_query')
                picked,preferred=recommended_selection(self.service.knowledge,state['question'] if normalized else query,state['history'])
                resolved=picked if preferred or not normalized else query
                from .customer_evidence import (evidence_domains as business_domains, guard_followup_evidence,
                                                verified_followup_reference)
                domains = business_domains(resolution.get('bound_entity') or query)
                domain = next(iter(domains)) if len(domains) == 1 and (
                    resolution['kind'] == 'followup' or '按账单开票' in query and query != question
                ) else None
                if resolution.get('bound_entity'):
                    resolved, preferred = query, None
                found=retrieve(self.service.knowledge,resolved,preferred_id=preferred) if preferred else retrieve(self.service.knowledge,resolved)
                postpaid_invoice = domain == 'invoice' and '后付费' in query and '按账单' in query
                found = guard_followup_evidence(found, domain, postpaid_invoice=postpaid_invoice)
                def partial_only(result):
                    selected = [row.get('semantic_support') or {} for row in
                                result['retrieval'].get('_candidate_decisions', []) if row.get('selected')]
                    return bool(selected) and all(row.get('support') == 'partial' for row in selected)

                weak_evidence = partial_only(found)
                retry_query=state['question'] if normalized else resolution.get('retry_query')
                if endpoint and not example_answer(endpoint, found['evidence']):
                    field = 'messages' if endpoint == 'chat/completions' else 'input'
                    retry_query = f'/v1/{endpoint} cURL 请求示例 {field}'
                    weak_evidence = True
                if not retry_query and not found['evidence']:
                    retry_query = self._retry_business_query(resolved, state['history'])
                if weak_evidence and resolution['kind']=='independent' and resolved!=state['question']:
                    retry_query=state['question']
                if resolution['kind']=='independent':
                    retry_query = explicit_http_status(state['question']) or retry_query
                if domain and (not found['evidence'] or weak_evidence) and (retry_query == resolved
                        or business_domains(retry_query or '') != {domain}):
                    if domain == 'api_key' and re.search(r'重新生成|重新创建|轮换', question):
                        retry_query = f'{query.rstrip("？?。")} 创建新密钥 轮换'
                    else:
                        retry_query = query if query != resolved else f"{query.rstrip('？?。')} 操作指引"
                if (retry_query and retry_query!=resolved and (not found['evidence'] or weak_evidence)
                        and not assistance.get('query')):
                    check()
                    retry=guard_followup_evidence(retrieve(self.service.knowledge,retry_query), domain,
                                                  postpaid_invoice=postpaid_invoice)
                    if domain and not retry['evidence']:
                        source = verified_followup_reference(
                            domain, query, question, self.service.knowledge.rows.values())
                        if source:
                            retry = guard_followup_evidence({
                                'evidence': [source], 'retrieval': {'matched': True,
                                'method': 'verified_followup_reference', 'query': retry_query},
                            }, domain, postpaid_invoice=postpaid_invoice)
                    if retry['evidence'] and (not weak_evidence or not partial_only(retry)):
                        found,resolved=retry,retry_query
                if not found['evidence'] and not assistance.get('query'):
                    if flow_id and (direct := self._flow_evidence(flow_id, resolved)):
                        direct = guard_followup_evidence(direct, domain, postpaid_invoice=postpaid_invoice)
                        if direct['evidence']:
                            return direct
                found['retrieval'].setdefault('query',resolved)
                return found
            found=run(retrieve_current,self.service.config.retrieval_timeout)
            if found.get('clarification'):
                return {'success':True,'intent':'clarification','reason':'followup_clarification','answer':found['clarification'],
                        'assistance':{'kind':'clarify','choices':found.get('choices',[])},'evidence':[],'candidates':[]}
            runtime.context.check()
            if endpoint and not example_answer(endpoint, found['evidence']):
                sample = example_answer(endpoint, self.service.knowledge.rows.values())
                found['evidence'] = [sample[1]] if sample else []
                found['retrieval']['matched'] = bool(sample)
            report=found['retrieval']
            evidence=found['evidence'];candidates=self.service.media.candidates(report.get('query',state['question']),evidence)
            hits=report.get('hits',[])
            event('retrieval_candidates',selection_policy=report.get('selection_policy'),
                similarity_knowledge_id=report.get('similarity_knowledge_id'),
                candidates=report.get('_candidate_decisions',[]),configuration=report.get('_configuration'))
            debug_event('retrieval_evidence',query=report.get('query'),evidence=evidence,report={k:v for k,v in report.items() if k!='hits'})
            event('retrieval_completed',matched=report.get('matched'),similarity=report.get('similarity'),
                  threshold=report.get('threshold'),title_matched=report.get('title_matched'),
                  evidence_count=len(evidence),evidence_ids=[r['id'] for r in evidence],
                  rerank_scores=[round(float(hit[0]),6) for hit in hits],
                  elapsed_ms=round((time.monotonic()-started)*1000,2))
            values={'retrieval':report,'evidence':evidence,'candidates':candidates,'resolved_question':report.get('query',state['question']),
                    'question_parts':found.get('question_parts',[])}
            if state.get('assistance',{}).get('kind')=='guide':
                from .assistance import stage_context
                guidance=state['assistance']['guidance'];current=stage_context(guidance,evidence)
                from .assistance import chapter,revision,guide_state
                row=chapter(evidence,guidance['flow_id'])
                if row and guidance['source_revision']!=revision(row):
                    guidance=guide_state(guidance['flow_id'],0,row,notice='知识内容已更新，已回到第一步。');current=stage_context(guidance,evidence)
                if current:
                    values.update(guidance=guidance,guide_context=current)
                    event('guidance_step_selected',flow_id=guidance['flow_id'],step=guidance['step']+1,total=guidance['total'])
                else:
                    # Never advance a stale guide using a different chapter or no evidence.
                    values.update(evidence=[],candidates=[],retrieval={**report,'matched':False,'reason':'guidance_source_unavailable'})
                    event('guidance_source_unavailable',level='WARNING',flow_id=guidance['flow_id'])
            if not evidence and not candidates and state['intent']=='image':
                values['answer']=NO_ANSWER
            return values
        except RequestCancelled:raise
        except Exception as error:
            event('retrieval_failed',level='WARNING',elapsed_ms=round((time.monotonic()-started)*1000,2),**error_fields(error))
            from .deadlines import RetrievalTimeout
            if isinstance(error,RetrievalTimeout):
                self.service.observe('retrieval_timeout',0)
                return {'reason':'retrieval_timeout','answer':'当前无法完成知识查询。您可以查看相关问题，或联系人工客服 4008841883、help@china-entercom.net。',
                    'retrieval_failed':True,'retrieval':{'matched':False,'method':self.service.config.retrieval_backend,'reason':'retrieval_timeout','timeout_seconds':self.service.config.retrieval_timeout,'similarity':None}}
            self.service.observe('retrieval_failed',0)
            return {'reason':'retrieval_unavailable','answer':'当前无法完成知识查询。您可以查看相关问题，或联系人工客服 4008841883、help@china-entercom.net。',
                'retrieval_failed':True,'retrieval':{'matched':False,'method':self.service.config.retrieval_backend,'reason':'retrieval_unavailable','similarity':None}}
        finally:self.service.observe('retrieval',time.monotonic()-started)

    def account_status(self,state:State,runtime:Runtime[Context]):
        return {'answer':'我目前无法直接查询您企业的实时账户数据。您可以登录 SmartTITU 企业服务门户查看，或点击「联系人工」协助核实。',
                'reason':'account_status_unavailable','success':True}

    def business(self,state:State,runtime:Runtime[Context]):
        runtime.context.emit('business');q=state['question']
        name='create_ticket' if '工单' in q else 'query_balance' if '余额' in q or '剩余' in q else 'query_order' if '订单' in q else 'query_verification'
        ctx=ToolContext(state['actor']['tenant_id'],state['actor']['sub'],state['session_id'],state['request_id'])
        try:
            result=self.service.tools.invoke(name,{'question':q},ctx)
            return {'answer':result['answer'],'success':True,'reason':'business_tool'}
        except LookupError:
            return {'answer':'我暂时还无法直接查询企业的实时余额、订单或认证状态，也不能替您创建工单。您可以联系人工客服进一步处理。','reason':'business_tool_unavailable'}
        except Exception as error:
            event('business_tool_failed',level='ERROR',**error_fields(error))
            return {'answer':'业务查询暂时不可用，请稍后再试或联系人工客服。','reason':'business_tool_unavailable'}

    def generate(self,state:State,runtime:Runtime[Context]):
        runtime.context.emit('generating');s=self.service;intent=state['intent'];conversation=intent in REPLIES or intent == 'history'
        from .pdf_media import reserved_qr,generation_evidence
        qr=reserved_qr(state.get('resolved_question') or state['question'],state['candidates'])
        from .customer_evidence import (public_401, requested_example, example_answer,
                                        with_invoice_precondition, unsafe_public_answer)
        if state['retrieval'].get('method') == 'verified_frontend_key_reference':
            return {'answer': '不能。API Key 只能在服务端保管和使用，不能放在前端或浏览器代码中。'
                    '前端需要调用时，请让自己的后端发起请求。',
                    'success': True, 'reason': 'knowledge', 'selected': state['evidence'], 'candidates': []}
        if intent == 'knowledge' and public_401(state['question']):
            source = next((row for row in state['evidence'] if 'authentication_error' in row['title']), None)
            return {'answer': 'HTTP 401 表示认证失败。请核对以下几项：\n'
                    '1. 在 SmartTITU 控制台确认 API Key 正确、有效，且未过期或被禁用。\n'
                    '2. 请求头使用 `Authorization: Bearer <API Key>`，确认 Bearer 后有空格。\n'
                    '3. 客户端 Base URL 填写 `https://api.smarttitu.cn/v1`。',
                    'success': True, 'reason': 'knowledge', 'selected': [source] if source else [], 'candidates': []}
        if intent == 'knowledge' and (endpoint := requested_example(state['question'])):
            sample = example_answer(endpoint, state['evidence'])
            if sample:
                return {'answer': sample[0], 'success': True, 'reason': 'knowledge',
                        'selected': [sample[1]], 'candidates': []}
            return {'reason': 'insufficient_evidence', 'candidates': []}
        self.start_visual(state)
        if (state.get('explicit_guide_control') or state['question'].startswith('分步指导：')) and (stage:=state.get('guide_context')):
            answer=f"第 {stage['step']} 步 · {stage['stage']}\n\n{stage['stage_evidence']}"
            return {'answer':answer,'reason':'guidance','success':True,'selected':state['evidence']}
        # The product identity is owned by the service, independent of the model vendor.
        if intent=='history' and not state['history']:
            return {'answer':'当前可用的会话上下文里还没有之前的问答记录。您可以告诉我想回顾的话题。','reason':'history','success':True}
        if intent in REPLIES:return {'answer':REPLIES[intent],'reason':intent,'success':True}
        if s.config.mode!='llm':
            if conversation:return {'answer':REPLIES.get(intent,'暂时无法整理聊天记录，请稍后重试。'),'reason':intent,'success':True}
            if state['candidates'] and intent=='image':return {'answer':'找到这些相关图片，您可以点击放大查看。还想了解哪一部分呢？','reason':'image','success':True,'selected':state['evidence']}
            if state['evidence']:
                cleaned=generation_evidence(state['evidence'],bool(qr))
                text=state['guide_context']['stage_evidence'] if state.get('guide_context') else cleaned[0]['content']
                supported=[r for r in state['evidence'] if qr and qr['id'] in r.get('image_ids',[])]
                if qr:text='可以使用下方'+qr['title']+'查看资料提供的入口。'
                return {'selected':supported[:1] or [state['evidence'][0]],'answer':text,'reason':'guidance' if state.get('guide_context') else 'extractive','success':True}
            return {}
        started=time.monotonic()
        try:
            from .public_links import PublicLinks
            link_stream=PublicLinks().stream()
            check_facts = not conversation
            sent_delta = False

            def forward_delta(text):
                nonlocal sent_delta
                runtime.context.check()
                if value := link_stream.feed(text):
                    runtime.context.delta(value)
                    sent_delta = True
            interpretation=state.get('interpretation',{})
            resolved=state['retrieval'].get('query',state['question'])
            if (interpretation.get('kind') in ('followup','mixed') or interpretation.get('normalized_query')) and not state.get('guide_context'):
                resolved=interpretation['question']
            evidence=generation_evidence(state['evidence'],bool(qr))
            context={**state['page_context'],'_intent':intent,'_media':state['candidates'],
                '_resolved_question':resolved,
                '_question_parts':state.get('question_parts',[]),
                '_runtime_tools':sorted(s.tools.tools),
                '_on_delta':forward_delta if runtime.context.observer else None,
                '_guidance':state.get('guide_context'),'_reserved_qr':bool(qr)}
            history=[]
            if intent=='history':
                history=state['history']
                older=interpretation.get('older_messages',[])
                if older:
                    observed={(item.get('created_at'),item['role']) for item in older}
                    history=older+[item for item in history[-6:] if (item.get('created_at'),item['role']) not in observed]
            question=state.get('assistance',{}).get('resolved_question') or state['question']
            result=s.model.answer(question,history,evidence,context)
            if runtime.context.observer and (tail := link_stream.finish()):
                runtime.context.delta(tail)
                sent_delta = True
            if link_stream.blocked:event('public_links_filtered',blocked_tokens=link_stream.blocked)
            result={**result,'answer':PublicLinks().clean(result['answer'])}
            runtime.context.check()
            event('generation_completed',citations=len(result.get('citation_ids',[])),
                  history_messages=len(history),elapsed_ms=round((time.monotonic()-started)*1000,2))
            def insufficient():
                code = explicit_http_status(state['question'])
                if code and intent=='knowledge':
                    source = next((row for row in evidence if code in HTTP_STATUS.findall(row['title'])), None)
                    if source and (answer := PublicLinks().clean(source['content']).strip()):
                        event('http_status_source_fallback', status_code=code, evidence_id=source['id'])
                        return {'answer':answer,'reason':'knowledge','success':True,'selected':[source]}
                return {'reason':'insufficient_evidence'}
            if not result['answerable'] or not result['answer'].strip():return insufficient()
            if check_facts:
                from .grounding import unsupported_business_facts
                unsupported=unsupported_business_facts(result['answer'],evidence,state.get('guide_context'))
                if unsupported:
                    event('business_answer_revision',unsupported_count=len(unsupported))
                    result=s.model.answer(question,history,evidence,{**context,
                        '_on_delta':None,'_grounding_feedback':unsupported})
                    runtime.context.check()
                    result={**result,'answer':PublicLinks().clean(result['answer'])}
                    if (not result['answerable'] or not result['answer'].strip()
                            or unsupported_business_facts(result['answer'],evidence,state.get('guide_context'))):
                        event('business_answer_revision_rejected')
                        return insufficient()
                if unsafe_public_answer(result['answer']):
                    event('customer_answer_rejected', reason='internal_or_invalid_public_example')
                    return {'reason': 'insufficient_evidence'}
                result['answer'] = with_invoice_precondition(resolved, result['answer'], evidence)
                if not sent_delta and result['answer'].strip():
                    runtime.context.delta(result['answer'])
            selected=[r for r in state['evidence'] if r['id'] in result['citation_ids']]
            if not conversation:
                from .grounding import unsupported_literals,citation_ids
                from .observability import grounding_warning
                # Diagnostics are advisory, including checker failures; model/transport errors above remain errors.
                try:
                    violations=unsupported_literals(result['answer'],state['evidence'],state.get('guide_context'))
                    if violations:grounding_warning(violations,state['evidence'],state.get('guide_context'))
                except Exception as error:event('generation_grounding_check_unavailable',level='WARNING',**error_fields(error))
                supporting=set(citation_ids(result['answer'],selected))
                narrowed=[r for r in selected if r['id'] in supporting]
                if narrowed:selected=narrowed
                if qr:
                    supported=[r for r in state['evidence'] if qr['id'] in r.get('image_ids',[])]
                    selected=list({r['id']:r for r in [*selected,*supported]}.values())
                elif state.get('question_parts'):
                    selected=list({r['id']:r for r in selected}.values())
                runtime.context.metadata(citations=[s.citation(r) for r in selected],images=[],media_pending=self.visual_pending(state))
            return {'selected':selected,'images':[],'answer':result['answer'],'reason':'guidance' if state.get('guide_context') else intent,'success':True}
        except RequestCancelled:raise
        except Exception as error:
            event('generation_failed',level='ERROR',evidence_count=len(state['evidence']),
                  history_messages=len(state['history']),elapsed_ms=round((time.monotonic()-started)*1000,2),**error_fields(error))
            s.observe('generation_failed',0)
            if conversation:return {'answer':REPLIES.get(intent,'暂时无法整理聊天记录，请稍后重试。'),'success':True,'reason':'conversation_fallback'}
            return {'reason':'model_unavailable','answer':'当前无法完成知识查询。您可以查看相关问题，或联系人工客服 4008841883、help@china-entercom.net。'}
        finally:s.observe('generation',time.monotonic()-started)

    def validate(self,state:State,runtime:Runtime[Context]):
        runtime.context.emit('assembling');s=self.service
        # Citations, visual intent and asset choice are separate decisions. Never re-add bound images.
        selected=state['selected'];images=[]
        if state['success'] and state['candidates']:
            event('image_selection_started')
            if self.image_policy.parallel(s.config.mode,s.model):
                decision=self.finish_visual(state)
            else:
                decision=self.image_policy.propose(s.config.mode,s.model,state['question'],state['answer'],[],selected,state['candidates'],state.get('guide_context'),state.get('resolved_question'))
            from .pdf_media import reserved_qr
            qr=reserved_qr(state.get('resolved_question') or state['question'],state['candidates'])
            decision=self.image_policy.guard(state['question'],decision)
            if qr:decision={'need_images':True,'reason':'explicit_image','flow_ids':[],'multiple_flows':False,'image_ids':[qr['id']]}
            runtime.context.check()
            chosen,report=self.image_policy.assemble(decision,state['candidates'],selected,state['evidence'])
            images=[s.media.public(r) for r in chosen]
            if s.config.mode!='llm' and state['reason']=='image':
                chosen_ids={r['id'] for r in chosen}
                selected=[r for r in selected if chosen_ids & set(r.get('image_ids',[]))]
            event('image_selection_completed',**report)
        else:
            self.discard_visual(state)
            event('image_selection_completed',need_images=False,reason='no_successful_visual_evidence',
                primary_flows=[],candidates=[],selected_images=[],excluded_images=[])
        values={'selected':selected,'images':images,'suggestions':[],'suggestion_sources':[],'actions':[]}
        if not state['success'] and state['intent']!='handoff':
            values.update(images=[],selected=[],suggestions=recommended_questions(s.knowledge,state['question'],
                state['evidence'],sensitive=state['intent'] in ('sensitive','out_of_scope') or state['retrieval_failed'],
                related_titles=state['retrieval'].get('_suggestion_titles',[])))
            if state['reason'] in ('no_knowledge','insufficient_evidence','sensitive_topic'):values['answer']=NO_ANSWER
            if s.config.mode == 'llm' and state['intent'] == 'knowledge' and not state['retrieval_failed']:
                values['suggestions'] = recommended_questions(
                    s.knowledge, state['question'], state['evidence'],
                    related_titles=state['retrieval'].get('_suggestion_titles', []),
                    include_defaults=False)[:3]
                if state['interpretation'].get('kind') == 'followup' or state['retrieval'].get('reason') == 'followup_domain_mismatch':
                    from .customer_evidence import evidence_domains as business_domains
                    domains = business_domains(state['retrieval'].get('query', ''))
                    if len(domains) == 1:
                        values['suggestions'] = [title for title in values['suggestions']
                                                 if domains & business_domains(title)]
                from .customer_evidence import requested_example
                if requested_example(state['question']):
                    values['suggestions'] = [title for title in values['suggestions']
                                             if re.search(r'cURL|请求示例|API.*接入', title, re.I)]
                related = bool(values['suggestions'])
                if not related:
                    values['suggestions'] = recommended_questions(s.knowledge, state['question'], sensitive=True)[:3]
                values['answer'] = (
                    ('请选择您要查看的 API 请求示例。' if requested_example(state['question']) else '您是想问下面哪一项？')
                    if related else '我暂时没有找到对应资料。您可以查看下面的常见问题，或联系人工客服。'
                )
            label = '以上都不是，转人工' if values['suggestions'] else '联系人工'
            values['actions'] = [{'type':'handoff','label':label,'message':'转人工客服'}]
        if values['suggestions'] and state['intent'] not in ('sensitive','out_of_scope') and not state['retrieval_failed']:
            from .conversation import suggestion_sources
            try:values['suggestion_sources']=suggestion_sources(s.knowledge,values['suggestions'])
            except Exception:pass
        from .assistance import FLOWS,actions_for
        plan=state.get('assistance',{})
        if state['success'] and plan.get('kind')=='clarify':
            values['actions']=[{'type':'clarify','label':q,'message':q} for q in plan['choices']]
        elif state['success'] and state.get('guidance'):
            values['actions']=actions_for(state['guidance'],list(s.knowledge.rows.values()))
        elif state['success'] and state['intent']=='knowledge':
            from .assistance import available,wants_process_guidance
            supported = available(state['selected'])
            flow_id = plan.get('flow_id') or (next(iter(supported)) if len(supported)==1 else None)
            if flow_id in supported and wants_process_guidance(state['question'],flow_id):
                values['actions']=[{'type':'guide','label':'带我一步步办理','message':'分步指导：'+FLOWS[flow_id]['title']}]
        if not state['success']:values['guidance']=None
        event('response_assembled',success=state['success'],reason=state['reason'],
              selected_count=len(values.get('selected',state['selected'])),image_count=len(values['images']),
              suggestion_count=len(values['suggestions']))
        return values

    def invoke(self,state,observer=None,cancelled=None):
        key=self.key(state)
        now=time.time()
        with self.service.lock,self.service.db:
            self.service.db.execute('INSERT INTO workflow_runs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET updated=excluded.updated',(key,state['session_id'],state['request_id'],'running',now,now))
        config={'configurable':{'thread_id':key},'recursion_limit':12}
        context=Context(observer,cancelled)
        try:
            with tracing_context(enabled=False):
                previous=self.graph.get_state(config)
                if previous.values:
                    if (previous.values.get('question')!=state['question']
                            or previous.values.get('client_action')!=state.get('client_action')):
                        raise WorkflowConflict('工作流请求编号冲突')
                    stored_history=previous.values.get('history',[])+previous.values.get('interpretation',{}).get('older_messages',[])
                    if any((h.get('created_at') or 0)<self.service.cutoff() for h in stored_history):
                        # A resumed request must never reintroduce expired conversation text.
                        self.saver.delete_thread(key)
                        previous=self.graph.get_state(config)
                    # Resume only the same authorized request; checkpoints never override identity checks.
                    result=(self.graph.invoke(state,config,context=context) if not previous.values else
                            self.graph.invoke(None,config,context=context) if previous.next else previous.values)
                else:result=self.graph.invoke(state,config,context=context)
        finally:self.discard_visual(state)
        return result,key

    def start_visual(self,state):
        s=self.service
        from .pdf_media import reserved_qr
        if reserved_qr(state.get('resolved_question') or state['question'],state['candidates']):return
        if not [r for r in state['candidates'] if r.get('kind')!='qr'] or not self.image_policy.parallel(s.config.mode,s.model):return
        if not self._visual_slots.acquire(blocking=False):
            event('image_planning_unavailable',reason='visual_capacity');return
        ctx=copy_context();key=self.key(state)
        event('image_planning_started',parallel=True)
        try:
            job=self._visual_pool.submit(ctx.run,self.image_policy.propose,s.config.mode,s.model,state['question'],'',[],
                state['evidence'],state['candidates'],state.get('guide_context'),state.get('resolved_question'))
        except Exception:
            self._visual_slots.release();return
        job.add_done_callback(lambda future:self._visual_slots.release())
        with self._visual_lock:self._visual_jobs[key]=job

    def visual_pending(self,state):
        with self._visual_lock:job=self._visual_jobs.get(self.key(state))
        return job is not None and not job.done()

    def finish_visual(self,state):
        with self._visual_lock:job=self._visual_jobs.pop(self.key(state),None)
        if job is not None:
            try:return job.result(timeout=min(2.0,max(0.0,float(os.getenv('MEDIA_FINAL_WAIT_SECONDS','0.35')))))
            except FutureTimeout:
                job.cancel();event('image_planning_unavailable',reason='visual_wait_timeout')
            except Exception as error:event('image_planning_unavailable',level='WARNING',**error_fields(error))
        return self.image_policy.unavailable()

    def discard_visual(self,state):
        with self._visual_lock:job=self._visual_jobs.pop(self.key(state),None)
        if job is not None:job.cancel()

    @staticmethod
    def key(state):
        return hashlib.sha256(json.dumps([state['actor']['tenant_id'],state['actor']['sub'],state['session_id'],state['request_id']],ensure_ascii=False).encode()).hexdigest()

    def close(self):
        with self._visual_lock:
            for job in self._visual_jobs.values():job.cancel()
            self._visual_jobs.clear()
        self._visual_pool.shutdown(wait=False,cancel_futures=True)
        if self._resource is not None:self._resource.close();self._resource=None
