import {readPortableBundle} from '../../vec-memory/interop/preview-memory-data.mjs';
import assert from 'node:assert/strict';
const r=await readPortableBundle(process.argv[2]);
assert.equal(r.records.length,Number(process.argv[3]));
assert.equal(r.unsupportedCapabilities.length,0);
console.log("Node read",r.records.length);
import {restoreMemoryMessages,exportMemoryMessages} from '../../vec-memory/interop/preview-memory-data.mjs';
import path from 'node:path';
assert.equal(r.references.unavailable,0);
assert.equal(r.references.missing,0);
for (const count of Object.values(r.counts)) assert.equal(count.unsupported,0);
import {importContinuityRecords} from '../../vec-memory/interop/continuity-records.mjs';
if(process.argv[5]==='notes'){
  const home=process.argv[4], target=path.join(home,r.sourceSpace);
  await importContinuityRecords(target,r.records);
  await exportMemoryMessages(target,path.join(home,'node-with-notes'),'test',{includeObservations:true,includeRoleNotes:true});
} else if (process.argv[4]) {
  const home=process.argv[4];
  const target=path.join(home,r.sourceSpace);
  const restored=await restoreMemoryMessages(process.argv[2],target);
  assert.equal(restored.restored,r.records.length);
  await exportMemoryMessages(target,path.join(home,'node-export'),restored.namespace);
}
