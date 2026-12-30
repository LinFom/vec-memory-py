"""Compare offline contract issues and scene visibility with the Node implementation."""

import json
import subprocess
from pathlib import Path

from vec_memory.historical import RULES, validate
from vec_memory.storage import connect, digest
from vec_memory.workspace import load_state, workspace

ROOT = Path("../vec-memory").resolve()


def node(code, data):
    return json.loads(
        subprocess.run(
            ["node", "--input-type=module", "-e", code],
            cwd=ROOT,
            input=json.dumps(data).encode(),
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    )


def contracts():
    assert RULES == json.loads(
        (ROOT / "interop/import-contract.schema.json").read_bytes()
    )
    files = sorted((ROOT / "interop/examples").glob("*.json"))
    docs = [json.loads(f.read_bytes()) for f in files]
    old = node(
        """
        import {validateImportDocument} from './interop/validate-import.mjs';
        import fs from 'node:fs';
        console.log(JSON.stringify(JSON.parse(fs.readFileSync(0,'utf8')).map(d=>validateImportDocument(d))));
    """,
        docs,
    )
    for doc, b in zip(docs, old, strict=True):
        a = validate(doc)
        assert a["summary"] == b["summary"] and a["ok"] == b["ok"]
        for kind in ("errors", "warnings"):
            assert sorted((i["path"], i["code"]) for i in a[kind]) == sorted(
                (i["path"], i["code"]) for i in b[kind]
            )
    print("import@1 fixtures:", len(files))


def scenes(file):
    with connect(file, file.stem, readonly=True) as db:
        state = load_state(db)
        requests = [
            {"scope": s, "action": action, "includeCandidates": flag}
            for scene in state["scenes"].values()
            for s in scene["bindings"]
            for action in ("query", "scenes")
            for flag in (False, True)
        ]
        old = node(
            """
            import {SceneMemory,sceneNameSource} from './src/core/scene-memory.mjs';
            import {canonicalChatKey} from './src/core/input-source.mjs';
            import {digest} from './src/core/durable-log.mjs';
            import fs from 'node:fs';
            const {state,requests}=JSON.parse(fs.readFileSync(0,'utf8'));
            const w=Object.create(SceneMemory.prototype);
            w.state=()=>state;
            console.log(JSON.stringify(requests.map(p=>{
                const chat=canonicalChatKey(p.scope),items=w.query(p);
                if(p.action==='scenes'){
                    const visible=new Set(items.map(e=>e.sceneId));
                    return digest({scenes:Object.values(state.scenes).filter(s=>s.bindings.some(b=>canonicalChatKey(b)===chat)||visible.has(s.sceneId)).map(s=>({sceneId:s.sceneId,name:s.name,type:s.type,nameSource:sceneNameSource(s)}))});
                }
                const entries=items.map(e=>({...e,evidence:e.evidence.filter(r=>r.chatKey===chat),sourceScope:e.sourceScope===chat?chat:undefined,sourceVisibility:e.sourceScope===chat?'visible':'restricted',legacyRecord:undefined,history:undefined}));
                return digest(JSON.parse(JSON.stringify({entries})));
            })));
        """,
            {"requests": requests, "state": state},
        )
        for p, expected in zip(requests, old, strict=True):
            assert digest(workspace(db, p, False)) == expected
        print(
            file.stem,
            len(state["scenes"]),
            "scenes",
            len(state["entries"]),
            "entries",
            len(requests),
            "checks",
        )


if __name__ == "__main__":
    contracts()
    for sid in ("qq-main", "qq-secondary"):
        scenes(Path("private") / (sid + ".sqlite"))
