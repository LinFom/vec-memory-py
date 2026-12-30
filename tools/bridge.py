"""Start an isolated loopback service and exercise the installed Agent adapter."""

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import uvicorn

from vec_memory import registry
from vec_memory.api import create_app
from vec_memory.service import create_service
from vec_memory.storage import connect


def main(plugin, ui=False, managed=False):
    with tempfile.TemporaryDirectory() as folder, socket.socket() as sock:
        db = Path(folder) / "test.sqlite"
        if managed:
            root = Path(folder) / "service"
            registry.initialize(root, secrets.token_hex())
            access, token = registry.add_project(root, registry.load(root), "plugin")
            access = registry.prepare_space(root, access, "test", "plugin")
            access, second = registry.add_project(root, access, "plugin-two")
            access = registry.prepare_space(root, access, "test-two", "plugin-two")
            registry.settings.save(root / "access.json", access)
            db = registry.locate(root, "test") / "memory.sqlite"
            app = create_service(root)
        else:
            with connect(db, "test", init=True):
                pass
            token = secrets.token_hex()
            app = create_app(db, "test", token)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            clients = {"test": token}
            if managed:
                clients["test-two"] = second
            for sid, credential in clients.items():
                data = Path(folder) / ("agent-" + sid)
                data.mkdir()
                subprocess.run(
                    [
                        "node",
                        Path(__file__).with_suffix(".mjs"),
                        plugin,
                        data,
                        f"http://127.0.0.1:{port}",
                        sid,
                    ],
                    env={
                        **os.environ,
                        "QQ_AGENT_DATA_DIR": str(data),
                        "VEC_TOKEN": credential,
                    },
                    timeout=65,
                    check=True,
                )
            if managed:
                for sid in clients:
                    with connect(
                        registry.locate(root, sid) / "memory.sqlite", sid, readonly=True
                    ) as con:
                        assert (
                            con.execute("SELECT body FROM messages WHERE id='m1'")
                            .fetchone()[0]
                            .endswith("[" + sid + "]")
                        )
                print(
                    "PASS: two Agent data directories, same message ID, separate content"
                )
            if ui:
                from playwright.sync_api import sync_playwright

                with connect(db, "test", readonly=True) as con:
                    before = con.execute("SELECT count(*) FROM receipts").fetchone()
                    with sync_playwright() as browser:
                        chrome = browser.chromium.launch(
                            channel="chrome", headless=True
                        )
                        for width in (1200, 390):
                            page = chrome.new_page(
                                viewport={"width": width, "height": 890}
                            )
                            page.set_default_timeout(5000)
                            page.goto(f"http://127.0.0.1:{port}/")
                            page.fill("#space", "test")
                            page.fill("#token", token)
                            page.click("#check button")
                            page.wait_for_selector("#metrics article")
                            page.fill("#sid", "123")
                            page.fill("#q", "茉莉花茶")
                            page.click("#trace button")
                            page.wait_for_selector("#items article")
                            assert "偏好茉莉花茶" in page.inner_text("#items")
                            assert page.evaluate(
                                "document.documentElement.scrollWidth<=innerWidth"
                            )
                            page.wait_for_selector("#findings article")
                            page.select_option("#gkind", "private")
                            page.fill("#gid", "123")
                            page.click("#graph button")
                            page.wait_for_selector("#graph-view article")
                            page.click("#graph-view summary")
                            page.wait_for_selector("#graph-view details p")
                            assert "茉莉花茶" in page.inner_text("#graph-view details")
                            assert page.evaluate(
                                "document.documentElement.scrollWidth<=innerWidth"
                            )
                            page.fill("#token", "")
                            assert not page.inner_text("#graph-view")
                            assert not page.inner_text("#items")
                            page.close()
                        chrome.close()
                    assert (
                        before
                        == con.execute("SELECT count(*) FROM receipts").fetchone()
                    )
                    print("PASS: desktop and mobile console, preview has no receipt")
        finally:
            server.should_exit = True
            thread.join()


if __name__ == "__main__":
    main(sys.argv[1], "--ui" in sys.argv, "--managed" in sys.argv)
