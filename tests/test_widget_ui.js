'use strict';
// Optional browser check: NODE_PATH=<directory containing playwright> node tests/test_widget_ui.js
const assert=require('assert'),fs=require('fs');
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 try {
  const page=await browser.newPage({viewport:{width:1100,height:900}}),requests=[],errors=[];let guideStep=0;
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('https://widget.test/**',async route=>{
   const req=route.request(),path=new URL(req.url()).pathname.replace(/^\/smart-bot(?=\/)/,'');
   if(path==='/')return route.fulfill({contentType:'text/html',body:'<!doctype html><html lang="zh"><head><meta charset="utf-8"></head><body style="background:#eef3fb"><script src="/widget.js"></script></body></html>'});
   if(path==='/widget.js')return route.fulfill({contentType:'text/javascript',body:fs.readFileSync('app/static/widget.js','utf8')});
   if(['/media/hub-03.png','/media/business-verification.png'].includes(path))return route.fulfill({contentType:'image/png',body:fs.readFileSync('app/static'+path)});
   let data;
   if(path==='/v1/bootstrap')data={welcome:'您好，我是 SmartTITU 智能客服。',link_policy:{hosts:['www.smarttitu.cn']},quick_questions:['注册流程','企业认证流程','服务订购流程','客户充值流程','账单支付流程','在线开票流程'],capabilities:{streaming:false}};
   else if(path==='/v1/sessions'&&req.method()==='GET')data={items:[]};
   else if(path==='/v1/sessions')data={session_id:'preview-session'};
   else if(path.endsWith('/messages')){
    const body=req.postDataJSON();requests.push({headers:req.headers(),body});
    data={answer:'1. 您可以在操作审计页面查看平台操作记录。\n2. 官网：https://www.smarttitu.cn\n\n图片展示：\n![套餐版本介绍](https://widget.test/media/hub-03.png)\n更多详情请参考手册：\nhttps://raw.githubusercontent.com/lsy199904/AI-customer-service/main/docs/sources/manual.pdf',status:'answered',request_id:body.request_id,
      images:[{id:'plan',title:'套餐版本介绍',url:'/media/hub-03.png'},{id:'plan-duplicate',title:'套餐版本介绍',url:'/media/hub-03.png'}],
      citations:[{id:'KB-test','title':'问题44 操作审计'}]};
    if(body.message==='转人工客服'){data.handoff=true;data.contact={phone:'4008841883',email:'help@china-entercom.net'};}
    if(body.message==='企业认证流程'){
      data.answer='登录后完善企业资料，选择在线或线下认证，并根据页面提示办理。';data.images=[];data.actions=[{type:'guide',label:'带我一步步办理',message:'分步指导：企业认证流程'}];
    }
    if(body.message==='支付不了'){
      data.answer='您遇到的是账单支付，还是充值支付的问题？';data.images=[];data.citations=[];data.intent='clarification';data.actions=[{type:'clarify',label:'账单支付流程',message:'账单支付流程'},{type:'clarify',label:'客户充值流程',message:'客户充值流程'}];
    }
    if(['分步指导：企业认证流程','这一步已完成','返回上一步','结束指导'].includes(body.message)){
      guideStep=body.message==='这一步已完成'?1:0;
      data.answer=body.message==='结束指导'?'已结束这段分步指导。':guideStep?'进入企业认证页面，选择在线认证或线下认证。':'登录后完善企业名称、行业和公司地址等资料，按页面提示提交。';
      data.guidance={flow_id:'verification',title:'企业认证流程',step:guideStep,total:4,stages:['完善企业资料','选择认证方式','办理认证与审核','查看认证结果'],status:body.message==='结束指导'?'ended':'active'};
      data.images=[{id:'business-verification',title:'企业认证流程',url:'/media/business-verification.png'}];data.citations=[{id:'KB-test',title:'问题6 企业认证流程'}];
      data.actions=body.message==='结束指导'?[]:[{type:'guide',label:'这一步已完成',message:'这一步已完成'},{type:'guide',label:'这一步怎么做',message:'这一步怎么做'},...(guideStep?[{type:'guide',label:'返回上一步',message:'返回上一步'}]:[]),{type:'guide',label:'结束指导',message:'结束指导'}];
    }
    if(body.message==='只显示图片')data.answer='图片展示：\n![套餐版本介绍](https://widget.test/media/hub-03.png)';
    if(body.message==='旧版三条推荐')data={answer:'暂未找到资料。',status:'suggestions',
      suggestions:['如何查看账单？','账单支付流程','如何查看用量？'],
      actions:[{type:'handoff',label:'以上都不是，转人工',message:'转人工客服'}]};
    if(body.message==='测试失败')data={answer:'暂时无法完成回答，请稍后重试。',status:'suggestions',request_id:body.request_id,suggestions:['操作审计']};
   }else if(path==='/v1/sources/KB-test')data={id:'KB-test',title:'问题44 操作审计',content:'审计说明',source_file:'用户手册.docx'};
   else return route.fulfill({status:404,body:''});
   return route.fulfill({contentType:'application/json',body:JSON.stringify(data)});
  });
  await page.goto('https://widget.test/');
  await page.evaluate(async()=>{window.SmartTITUAssistant.configure({getToken:async()=> 'preview-only'});await window.SmartTITUAssistant.ask('操作审计');});
  const original=await page.locator('#smarttitu-panel').boundingBox();
  await page.getByRole('button',{name:'放大窗口',exact:true}).click();
  assert((await page.locator('#smarttitu-panel').boundingBox()).width>original.width);
  await page.getByRole('button',{name:'还原窗口',exact:true}).click();
  assert.equal((await page.locator('#smarttitu-panel').boundingBox()).width,original.width);
  assert.equal(await page.locator('.message.user .message-avatar svg').count(),1);
  assert.equal(await page.locator('.message.user .message-role').innerText(),'您');
  assert.equal(await page.locator('.message.assistant .message-avatar svg').count(),2);
  assert.equal(await page.getByRole('button',{name:'用户手册：操作审计',exact:true}).count(),1);
  assert.equal(await page.locator('.bubble a').getAttribute('target'),'_blank');
  assert.equal(await page.locator('.reply-images .image-button').count(),1);
  await page.locator('.image-button img').evaluate(img=>img.decode());
  assert(await page.locator('.image-button img').evaluate(img=>img.naturalWidth>0));
  assert.equal(await page.locator('.bubble img').count(),0);
  const reply=await page.locator('.message.assistant .bubble').last().innerText();
  assert(!reply.includes('图片展示')&&!reply.includes('更多详情')&&!reply.includes('raw.githubusercontent.com'));
  assert.equal(requests[0].headers['x-request-id'],requests[0].body.request_id);
  assert(requests[0].headers['x-widget-id'].startsWith('window-'));
  assert.equal(await page.locator('.composer .quick button').count(),6);
  assert.equal(await page.locator('.media-card .original-link').count(),1);
  assert.equal(await page.locator('.media-footer .image-caption').innerText(),'套餐版本介绍');
  if(process.env.UI_SCREENSHOT){
   await page.getByRole('button',{name:'用户手册：操作审计',exact:true}).scrollIntoViewIfNeeded();
   await page.locator('#smarttitu-panel').screenshot({path:process.env.UI_SCREENSHOT});
   await page.getByRole('button',{name:'放大窗口',exact:true}).click();
   await page.locator('#smarttitu-panel').screenshot({path:process.env.UI_SCREENSHOT.replace(/\.png$/,'-放大.png')});
   await page.getByRole('button',{name:'还原窗口',exact:true}).click();
  }
  await page.getByRole('button',{name:'用户手册：操作审计',exact:true}).click();
  assert.equal(await page.locator('.source-content h3').innerText(),'用户手册：操作审计');
  await page.getByRole('button',{name:'← 返回对话'}).click();
  await page.evaluate(()=>window.SmartTITUAssistant.ask('只显示图片'));
  assert.equal(await page.locator('.message.assistant').last().locator('.bubble').count(),0);
  assert.equal(await page.locator('.message.assistant').last().locator('.image-button').count(),1);
  await page.evaluate(()=>window.SmartTITUAssistant.ask('测试失败'));
  await page.getByText('反馈问题',{exact:true}).click();
  assert.equal(await page.getByRole('button',{name:'复制问题编号',exact:true}).count(),1);
  assert((await page.locator('details').innerText()).includes(requests.at(-1).body.request_id));
  await page.evaluate(()=>window.SmartTITUAssistant.ask('旧版三条推荐'));
  const buttons=page.locator('.message.assistant').last().locator('.suggestions button');
  assert.equal(await buttons.count(),4);
  assert.deepEqual((await buttons.allTextContents()).slice(0,3),['如何查看账单？','账单支付流程','如何查看用量？']);
  assert.equal((await buttons.last().textContent()),'以上都不是，转人工');
  assert.equal((await buttons.allTextContents()).filter(text=>text==='账单支付流程').length,1);
  await page.setViewportSize({width:375,height:812});
  assert(await page.locator('#smarttitu-panel').evaluate(el=>el.getBoundingClientRect().width<=window.innerWidth));
  await page.getByRole('button',{name:'放大窗口',exact:true}).click();
  assert(await page.locator('#smarttitu-panel').evaluate(el=>{const r=el.getBoundingClientRect();return r.left>=0&&r.right<=innerWidth&&r.bottom<=innerHeight;}));
  if(process.env.UI_SCREENSHOT)await page.locator('#smarttitu-panel').screenshot({path:process.env.UI_SCREENSHOT.replace(/\.png$/,'-手机.png')});
  await page.emulateMedia({reducedMotion:'reduce'});
  assert.equal(await page.locator('.message').last().evaluate(el=>getComputedStyle(el).animationName),'none');
  await page.evaluate(()=>{
   const original=window.fetch;window.restoreFetch=()=>{window.fetch=original;};
   window.fetch=async(url,options)=>{
    if(String(url).endsWith('/v1/bootstrap')){const response=await original(url,options),body=await response.json();body.capabilities.streaming=true;return new Response(JSON.stringify(body));}
    if(String(url).endsWith('/messages/stream')){
     const encoder=new TextEncoder(),request=JSON.parse(options.body);
     return new Response(new ReadableStream({start(controller){
      const emit=(kind,data)=>controller.enqueue(encoder.encode('event: '+kind+'\n'+'data: '+JSON.stringify(data)+'\n\n'));
      emit('status',{stage:'generating'});emit('delta',{text:'第一段文字'});
      window.finishStream=()=>{emit('delta',{text:'，第二段文字。'});emit('complete',{answer:'第一段文字，第二段文字。',status:'answered',request_id:request.request_id,images:[{id:'plan',title:'套餐版本介绍',url:'/media/hub-03.png'}],citations:[{id:'KB-test',title:'操作审计'}]});controller.close();};
     }}),{headers:{'Content-Type':'text/event-stream'}});
    }
    return original(url,options);
   };
   window.pendingStream=window.SmartTITUAssistant.ask('真正流式测试');
  });
  await page.locator('.message.streaming .bubble').waitFor();
  assert.equal(await page.locator('.message.streaming .bubble').innerText(),'第一段文字');
  assert.equal(await page.locator('.message.streaming .image-button').count(),0);
  await page.evaluate(async()=>{window.finishStream();await window.pendingStream;});
  assert.equal(await page.locator('.message.streaming').count(),0);
  assert.equal(await page.locator('.message.assistant .bubble').last().innerText(),'第一段文字，第二段文字。');
  assert.equal(await page.locator('.message.assistant').last().locator('.image-button').count(),1);
  const panel=page.locator('#smarttitu-panel');
  const priorBounds=await panel.boundingBox();
  await page.getByRole('button',{name:'全屏',exact:true}).click();
  const viewport=page.viewportSize(), fullBounds=await panel.boundingBox();
  assert.equal(fullBounds.width,viewport.width);
  assert.equal(fullBounds.height,viewport.height);
  await page.getByRole('button',{name:'退出全屏',exact:true}).click();
  assert.equal((await panel.boundingBox()).width,priorBounds.width);

  await page.evaluate(()=>{window.pendingStream=window.SmartTITUAssistant.ask('需要停止的请求');});
  await page.locator('.message.streaming .bubble').waitFor();
  const composerInput=page.getByRole('textbox',{name:'客服问题'});
  await composerInput.fill('预先输入的下一问');
  assert.equal(await page.getByRole('button',{name:'发送',exact:true}).isEnabled(),true);
  await page.getByRole('button',{name:'停止回答',exact:true}).click();
  await page.evaluate(()=>window.pendingStream);
  assert.equal(await page.locator('.message.assistant').last().locator('.paused-reply').innerText(),'这条消息已暂停');
  assert.equal(await page.locator('.composer .notice').isVisible(),false);
  assert.equal(await page.locator('.message.streaming').count(),0);
  assert.equal(await page.locator('.message.assistant .bubble').last().innerText(),'第一段文字');
  assert.equal(await composerInput.inputValue(),'预先输入的下一问');
  await composerInput.fill('新的问题');
  await page.getByRole('button',{name:'发送',exact:true}).click();
  await page.locator('.message.streaming .bubble').waitFor();
  await page.evaluate(()=>window.finishStream());
  await page.locator('.message.assistant').last().getByText('第一段文字，第二段文字。',{exact:true}).waitFor();
  await page.evaluate(()=>{window.pendingStream=window.SmartTITUAssistant.ask('等待被下一问中断');});
  await page.locator('.message.streaming .bubble').waitFor();
  await composerInput.fill('生成中直接发送的下一问');
  await composerInput.press('Enter');
  await page.locator('.message.user').last().getByText('生成中直接发送的下一问',{exact:true}).waitFor();
  await page.locator('.message.streaming .bubble').waitFor();
  await page.evaluate(()=>window.finishStream());
  await page.locator('.message.assistant').last().getByText('第一段文字，第二段文字。',{exact:true}).waitFor();
  assert.equal(await page.locator('.message.streaming').count(),0);
  assert.equal(await page.locator('.paused-reply').last().innerText(),'这条消息已暂停');
  await page.evaluate(()=>{window.restoreFetch();return window.SmartTITUAssistant.ask('企业认证流程');});
  await page.locator('.message.assistant').last().getByRole('button',{name:'带我一步步办理',exact:true}).click();
  await page.locator('.guidance-card').waitFor();
  assert.equal(await page.locator('.guidance-card [aria-current="step"]').innerText(),'1\n完善企业资料');
  await page.locator('.message.assistant').last().getByRole('button',{name:'这一步已完成',exact:true}).click();
  await page.locator('.guidance-card').last().getByText('选择认证方式',{exact:true}).waitFor();
  await page.waitForFunction(()=>document.querySelector('#smarttitu-assistant-widget').shadowRoot.querySelectorAll('.guidance-card').length===2);
  assert((await page.locator('.guidance-card [aria-current="step"]').last().innerText()).includes('选择认证方式'));
  assert(await page.getByRole('button',{name:'这一步已完成',exact:true}).first().isDisabled());
  if(process.env.V2_SCREENSHOT){
   await page.setViewportSize({width:1100,height:1000});
   await page.locator('.guidance-card').last().scrollIntoViewIfNeeded();
   await page.locator('#smarttitu-panel').screenshot({path:process.env.V2_SCREENSHOT});
  }
  await page.locator('.message.assistant').last().getByRole('button',{name:'返回上一步',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#smarttitu-assistant-widget').shadowRoot.querySelectorAll('.guidance-card').length===3);
  assert((await page.locator('.guidance-card [aria-current="step"]').last().innerText()).includes('完善企业资料'));
  await page.locator('.message.assistant').last().getByRole('button',{name:'结束指导',exact:true}).click();
  await page.locator('.guidance-badge').last().getByText('已结束',{exact:true}).waitFor();
  await page.evaluate(()=>window.SmartTITUAssistant.ask('支付不了'));
  assert.equal(await page.locator('.message.assistant').last().locator('.assistant-actions button').count(),2);
  await page.evaluate(()=>{window.copiedContacts=[];Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async value=>window.copiedContacts.push(value)}});return window.SmartTITUAssistant.ask('转人工客服');});
  await page.getByRole('button',{name:'复制电话',exact:true}).click();
  await page.getByRole('button',{name:'复制邮箱',exact:true}).click();
  assert.deepEqual(await page.evaluate(()=>window.copiedContacts),['4008841883','help@china-entercom.net']);
  assert.equal(await page.locator('.contact a').count(),0);
  assert.equal(await page.getByRole('button',{name:'复制电话',exact:true}).innerText(),'已复制');
  assert.deepEqual(errors,[]);
  console.log('Browser checks passed: message avatars and roles, manual labels, clickable URLs, correlation headers, feedback IDs and mobile width');
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
