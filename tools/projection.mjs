import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
const [old,source]=process.argv.slice(2);
const load = name=>import(pathToFileURL(path.resolve(old,'src/core',name+'.mjs')));
const {ManualRevisions}=await load('manual-revisions');
const {digest}=await load('durable-log');
const {resolveSlotRows}=await load('factstore');
const root=path.resolve(source,'legacy/data/memory-vec');
const mapping=JSON.parse(fs.readFileSync(path.join(source,'mapping.json')));
const versions=new Map();
for (const line of fs.readFileSync(path.join(root,'facts/slots.jsonl'),'utf8').split('\n').filter(Boolean)){
  const row=JSON.parse(line);
  if (!versions.has(row.key)) versions.set(row.key,[]);
  versions.get(row.key).push(row);
}
const slots=new Map([...versions].filter(([k])=>!Object.hasOwn(mapping.merged,k)).map(([k,rows])=>[k,resolveSlotRows(rows)]));
const store=new ManualRevisions(root,{slots});
const visible=store.items().filter(i=>!i.hidden && i.value!==null);
const checks=visible.map(i=>digest([i.key,i.itemKey,i.value])).sort();
console.log(JSON.stringify({visible:checks.length,digest:digest(checks)}));
