import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const [modulePath, serviceBaseURL]=process.argv.slice(2);
const plugin=await import(pathToFileURL(modulePath));
let globalOverview=false;
plugin.setup({registerTool(){},config:()=>({serviceBaseURL,spaceId:'test',serviceToken:process.env.VEC_TOKEN,protocolV1:true,globalOverview,injectEnabled:true,autoStartService:false,rememberGuideEnabled:false,rememberCheckpointEnabled:false})});
plugin.activate({dataDir:process.env.QQ_AGENT_DATA_DIR,store:{listChats:()=>[]}});
let seq=0;
async function inject(text) {
  const ctx={chatKey:'group:43210',historyStart:1,sessionId:'bench'+seq++,triggerEntries:[{senderId:'10101',text}],messages:[{role:'system',content:'你是群友'},{role:'user',content:text}]};
  const result=await plugin.hooks['before-llm-messages'](ctx);
  if(globalOverview) assert.equal(result?.overview,'多次聊过 · 旅行攻略');
  else assert.equal(result,undefined);
  return ctx.messages.map(m=>m.content).join('\n');
}
try {
  const trail=await inject('我之前考驾照后来怎么样了');
  assert.match(trail,/终于通过了[\s\S]*报名考驾照/);
  assert.match(trail,/当时结果·本人原话/);
  const state=await inject('我奶茶甜度是什么');
  assert.match(state,/无糖/);
  assert.doesNotMatch(state,/七分糖|考驾照|终于通过了/);
  globalOverview=true;
  await inject('之前聊过什么');
  console.log('PASS: installed Agent hook, follow-up, current state, overview');
} finally {
  plugin.deactivate();
}
