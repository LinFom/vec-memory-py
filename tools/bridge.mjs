import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import {createHash} from 'node:crypto';

const [plugin, dataDir, serviceBaseURL, spaceId = 'test'] = process.argv.slice(2);
const { createProtocolBridge } = await import(pathToFileURL(plugin));
const bridge = createProtocolBridge({dataDir,config:()=>({serviceBaseURL,serviceToken:process.env.VEC_TOKEN,spaceId})});
const scope = {kind:'private', id:'123'};
const message = {scope, messageId:'m1',actorId:'123',conversationId:'private:123',role:'user',timestamp:Date.now(),text:'我最喜欢喝茉莉花茶['+spaceId+']'};
try {
  assert(await bridge.supports('space-readiness'));
  assert((await bridge.request('readiness',undefined,'GET')).ready);
  await bridge.request('entities/123',{displayName:'Alice'},'PUT');
  const {contactHint} = await import(new URL('./contacts.mjs', pathToFileURL(plugin)));
  await bridge.request('entities/qq:12345',{surfaces:['小明']},'PUT');
  const turnText = '帮我找小明';
  const lookup = () => bridge.request('recall', {
    scope:{kind:'group',id:'456'}, query:turnText, purpose:'automatic',
    agentView:true, preview:true, context:{resolveContacts:true,turnText}
  });
  const roster = [{user_id:12345}];
  const candidates = await lookup();
  assert.match(contactHint(turnText,candidates.contacts,roster), /atUserId=12345/);
  assert.doesNotMatch(contactHint(turnText,candidates.contacts,[{user_id:45678}]), /atUserId=/);
  await bridge.request('entities/qq:23456',{displayName:'other'},'PUT');
  await bridge.request('entity-names',{action:'add',entityId:'23456',surface:'小明'});
  assert.match(contactHint(turnText,(await lookup()).contacts,roster), /同名/);
  console.log('PASS: contact candidates, absent member, ambiguous nickname');
  bridge.enqueue([message]);
  await bridge.flush();
  assert.equal(bridge.status().pending,0);
  const scene=await bridge.request('workspace',{action:'ensureScene',scope,name:'Tea'});
  assert(scene.nameSyncSupported && scene.name==='Tea');
  const created=await bridge.request('workspace',{action:'entry',scope,sceneId:scene.sceneId,text:'Tea',operationId:'scene1',evidenceIds:['m1']});
  assert.equal((await bridge.request('workspace',{action:'query',scope})).entries[0].id,created.entry.id);
  const collision = {...message,text:'这是另一条消息',timestamp:message.timestamp+1};
  const ids=await bridge.syncEvidence([collision]);
  assert.match(ids[0],/^qq-message:/);
  const fact={scope,actorId:'123',kind:'preference',text:'偏好茉莉花茶',source:'assistant'};
  assert((await bridge.submitFact(fact,[message])).result.saved);
  assert((await bridge.submitFact(fact,[message])).result.replayed);
  assert.equal(bridge.status().pendingFacts,0);
  const request={scope,query:'茉莉花茶',purpose:'query',agentView:true,conversationId:message.conversationId};
  const result=await bridge.request('recall',request);
  assert.equal(result.items[0].text,fact.text);
  assert.equal(result.items[0].sourceRefs[0].id,'m1');
  assert.equal((await bridge.request('recall',{...request,preview:true})).receiptId,null);
  const receipt={receiptId:result.receiptId,itemIds:[result.items[0].id]};
  assert.equal((await bridge.request('adoptions',receipt)).adopted,1);
  assert((await bridge.request('adoptions',receipt)).replayed);
  assert(await bridge.supports('recent-memory'));
  const recent = await bridge.request('recent-memory',{scope,title:'饮品选择',detail:'爱喝茉莉花茶',tags:['茶'],evidenceIds:['m1'],operationId:'r1'});
  const found = await bridge.request('recent-memory/query',{scope,query:'饮品选择'});
  assert.equal(found.items[0].id,recent.id);
  const opened = await bridge.request('recent-memory/source',{scope,id:recent.id});
  assert.equal(opened.source.excerpt,message.text);
  assert(opened.reinforced);
  const rows=[{id:'demo',keys:['茶'],when:'点饮料',how:'问是否需要糖'}];
  const key='lessons-private-123';
  const r=await bridge.request('role-memory',{action:'replace',key,expected:null,rows});
  assert.equal(r.revision,createHash('sha256').update(JSON.stringify(rows)).digest('hex'));
  assert.deepEqual((await bridge.request('role-memory',{action:'read',key})).rows,rows);
  await assert.rejects(bridge.request('role-memory',{action:'replace',key,expected:null,rows}));
  const at=Date.now();
  const state=await bridge.request('working-state',{updates:[{key:'thought',at,value:{at,text:'测试'}}]});
  assert.equal(state.slots[0].value.text,'测试');
  console.log('PASS: readiness, conflict, evidence, fact replay, recent source, recall, adoption, role memory, working state');
} finally {
  bridge.stop();
}
