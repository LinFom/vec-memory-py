import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const [modulePath,dir,checksum]=process.argv.slice(2);
const {createBackup,createBackupTo,inspectBackupFile}=await import(pathToFileURL(path.resolve(modulePath)));
const password=process.env.VEC_BACKUP_PASSWORD;
const root=path.join(dir,'source');
const folder=path.join(root,'spaces','test');
fs.mkdirSync(folder,{recursive:true});
fs.writeFileSync(path.join(root,'access.json'),JSON.stringify({adminHash:'fixture'}));
fs.writeFileSync(path.join(folder,'example.txt'),'合成测试');
for (const encrypted of [0,1]){
  const opts={spaceId:'test',mode:'full',password:encrypted ? password:undefined};
  fs.writeFileSync(path.join(dir,'1-'+encrypted+'.vmb'),createBackup(root,opts));
  await createBackupTo(root,path.join(dir,'2-'+encrypted+'.vmb'),opts);
}
await createBackupTo(root,path.join(dir,'service.vmb'),{mode:'full',password});
const report=await inspectBackupFile(path.join(dir,'python.vmb'),password);
assert.equal(report.checksum,checksum);
assert(report.files.some(item=>item.name==='memory.sqlite'));
