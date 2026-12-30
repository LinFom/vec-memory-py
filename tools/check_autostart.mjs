import {pathToFileURL} from 'node:url';
import {setTimeout as sleep} from 'node:timers/promises';
const [file,serviceDataRoot,serviceBaseURL,spaceId]=process.argv.slice(2);
const plugin=await import(pathToFileURL(file));
const cfg={serviceDataRoot,serviceBaseURL,spaceId,protocolV1:true,serviceToken:process.env.VEC_TOKEN,
  serviceRoot:process.cwd(),autoStartService:true,injectEnabled:false,rememberGuideEnabled:false,rememberCheckpointEnabled:false};
plugin.setup({registerTool(){},config:()=>cfg});
plugin.activate({dataDir:process.env.QQ_AGENT_DATA_DIR,store:{listChats:()=>[]}});
try {
  for(let i=0;i<120;i++){
    const r=await fetch(serviceBaseURL+'/api/v1/spaces/'+spaceId+'/readiness',{
      headers:{Authorization:'Bearer '+cfg.serviceToken},signal:AbortSignal.timeout(1500)
    }).catch(()=>null);
    if(r?.ok && (await r.json()).ready){
      console.log('READY');
      await new Promise(resolve=>process.stdin.once('data',resolve));
      break;
    }
    await sleep(200);
  }
} finally {
  plugin.deactivate();
  process.exit(0);
}
