from test_protocol import MSG, SCOPE, URL, client

from vec_memory.storage import connect


def test_discoveries_and_revisions(tmp_path):
    file = tmp_path / "test.sqlite"
    with connect(file, "demo", init=True):
        pass
    c = client(file)
    msg = {**MSG, "text": "冰箱战术也叫冷处理，就是把难题放一边"}
    c.post(
        URL + "messages",
        json={"messages": [msg, {**msg, "messageId": "bot", "role": "assistant"}]},
    ).raise_for_status()
    base = {
        "operationId": "a",
        "name": "冰箱战术",
        "scope": SCOPE,
        "evidenceIds": ["m1"],
    }

    def add(status=200, **kwargs):
        r = c.post(URL + "discoveries", json={**base, **kwargs})
        assert r.status_code == status, r.text
        return r.json()

    a = add()["discoveries"][0]
    assert a["knowledgeStatus"] == "candidate"
    assert add()["replayed"]
    add(409, name="另一个")
    add(400, operationId="b", evidenceIds=["bot"])
    add(400, operationId="b", aliases=["没提到"])
    add(400, operationId="b", scope={"kind": "group", "id": "room"})
    definition = add(operationId="b", statement="暂时搁置", aliases=["冷处理"])[
        "discoveries"
    ][0]
    assert definition["subjectId"] == a["subjectId"]
    route = URL + "subjects/" + a["subjectId"]
    q = "?scopeKind=private&scopeId=room"
    assert c.get(route + "?scopeKind=group&scopeId=room").status_code == 404
    assert len(c.get(URL + "subjects" + q + "&q=冷处理").json()["subjects"]) == 1
    assert c.get(route + q).json()["observations"][0]["status"] == "retracted"
    revise = {
        "operationId": "fix",
        "scope": SCOPE,
        "action": "correct",
        "reason": "补充",
        "expectedRev": 1,
        "statement": "推迟再讨论",
        "observationId": definition["observationId"],
    }
    result = c.post(route + "/revisions", json=revise).json()
    assert result["observation"]["originalProvenance"][0]["id"] == "m1"
    c = client(file)
    assert c.post(route + "/revisions", json=revise).json()["replayed"]
    assert (
        c.post(route + "/revisions", json={**revise, "operationId": "fix2"}).status_code
        == 409
    )
    add(operationId="c", statement="暂时搁置")
    for purpose in ("query", "automatic"):
        body = {"scope": SCOPE, "purpose": purpose, "query": "冷处理", "preview": True}
        items = c.post(URL + "recall", json=body).json()["items"]
        assert items[0]["authority"] == "manual" and items[0]["possibleConflict"]
        assert any(i.get("knowledgeStatus") == "candidate" for i in items) == (
            purpose == "query"
        )
    assert (
        c.post(
            route + "/revisions",
            json={
                **revise,
                "operationId": "remove",
                "action": "retract",
                "observationId": result["observation"]["id"],
            },
        ).json()["retracted"]["status"]
        == "retracted"
    )
