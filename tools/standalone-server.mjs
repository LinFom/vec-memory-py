// Compatibility entry for the installed Agent's standaloneStartArgs contract.
import {spawn} from 'node:child_process';
import {existsSync, readdirSync} from 'node:fs';
import {isAbsolute, join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {parseArgs} from 'node:util';

const {values, positionals} = parseArgs({
  allowPositionals:true,
  options:{root:{type:'string'}, host:{type:'string'}, port:{type:'string'},
    'agent-managed':{type:'boolean'}, 'embed-origin':{type:'string',multiple:true}}
});
const {root,host,port}=values;
if (positionals.join(' ') !== 'serve' || !values['agent-managed'] ||
    !root || !isAbsolute(root) || !['127.0.0.1','::1'].includes(host) ||
    !/^[0-9]+$/.test(port) || Number(port)<1 || Number(port)>65535 ||
    !existsSync(join(root,'service.json'))) throw Error('Expected a local managed Python service');
const origins = (values['embed-origin'] || []).map(value => new URL(value))
  .filter(url => ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname) && ['http:', 'https:'].includes(url.protocol))
  .map(url => url.origin);

function active() {
  const owners=join(root,'.agent-owners');
  if (!existsSync(owners)) return false;
  return readdirSync(owners).some(id=>{
    if(!/^[1-9][0-9]{0,8}$/.test(id)) return false;
    try { process.kill(Number(id),0); return true; }
    catch(e) { return e.code==='EPERM'; }
  });
}
if (!active()) throw Error('No active Agent owner');
const python=fileURLToPath(new URL(process.platform==='win32'?'../.venv/Scripts/python.exe':'../.venv/bin/python',import.meta.url));
const script=fileURLToPath(new URL('./managed_service.py',import.meta.url));
const child=spawn(python,[script,root,host,port,...origins],{stdio:['pipe','inherit','inherit'],windowsHide:true});
const timer=setInterval(()=>{
  if(!active()) {clearInterval(timer); child.stdin.end();}
},1000);
child.on('error',()=>{clearInterval(timer); process.exitCode=1;});
child.on('exit',code=>{clearInterval(timer); process.exitCode=code??1;});
