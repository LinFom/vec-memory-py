"""Exercise offline image and text retrieval on an isolated database."""

import base64
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

from vec_memory import incremental, local_vl
from vec_memory.api import create_app
from vec_memory.cognition import process
from vec_memory.storage import connect


def smoke(folder, source, description):
    raw = source.read_bytes()
    image = base64.b64encode(raw).decode()
    worker = local_vl.worker
    worker.idle = 5
    scope = {"kind": "private", "id": "demo"}
    info = {"conversationId": "private:demo", "actorId": "u", "messageId": "photo"}
    msg = {
        **info,
        "role": "user",
        "timestamp": 123456,
        "scope": scope,
        "text": "[图片]",
    }
    encoder = local_vl.LocalEncoder({})
    dbfile = folder / "test.sqlite"
    with connect(dbfile, "demo", init=True):
        pass
    api = create_app(dbfile, "demo", "test", encoder, background=False)
    url = "/api/v1/spaces/demo/"
    with TestClient(api, headers={"Authorization": "Bearer test"}) as c:

        def post(route, body):
            response = c.post(url + route, json=body)
            response.raise_for_status()
            return response

        assert (
            post(
                "messages",
                {
                    "messages": [
                        msg,
                        {**msg, "messageId": "dinner", "text": "今天想吃红烧鱼"},
                    ]
                },
            ).json()["accepted"]
            == 2
        )
        post("messages/image", {**info, "image": image})
        assert worker.process is None
        with connect(dbfile, "demo") as db:
            process(db, encoder=encoder)
            for _ in range(2):
                start = time.monotonic()
                assert incremental.tick(db, encoder)
                assert not encoder.last_request["error"], encoder.last_request
                print("index seconds", round(time.monotonic() - start, 3), flush=True)
        pid = worker.process.pid
        for query, expected in [
            ({"query": description}, "photo"),
            ({"queryImage": image}, "photo"),
            ({"query": "晚饭吃什么"}, "dinner"),
            (
                {"query": description, "purpose": "automatic", "agentView": True},
                "photo",
            ),
        ]:
            start = time.monotonic()
            result = post("recall", {"scope": scope, **query}).json()
            hits = result["items"]
            print(
                "query seconds",
                round(time.monotonic() - start, 3),
                [(i["localId"], i.get("score")) for i in hits],
                flush=True,
            )
            assert hits and hits[0]["localId"] == "message:" + expected
            if expected == "photo":
                ref = hits[0]["sourceRefs"][0]
                assert (
                    post(
                        "messages/image/read",
                        {**info, "imageSha256": ref["imageSha256"]},
                    ).content
                    == raw
                )
        other = local_vl.LocalEncoder({})
        assert (
            len(other.encode(None, "另一个空间")) == 2048 and worker.process.pid == pid
        )
        time.sleep(6)
        assert worker.process is None
        print("shared worker and idle exit OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        smoke(Path(tmp), Path(sys.argv[1]), sys.argv[2])
