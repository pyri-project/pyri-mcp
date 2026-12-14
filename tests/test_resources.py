import json
import queue
import threading

import anyio
import pytest
from mcp import Client
from mcp.types import ResourceUpdatedNotification

from pyri.mcp.resources import ResourceWatcher
from pyri.mcp.server import create_server

BLOCKLY = {
    "blocks": {
        "languageVersion": 0,
        "blocks": [
            {
                "type": "procedures_defnoreturn",
                "id": "p",
                "fields": {"NAME": "bly"},
                "inputs": {"STACK": {"block": {"type": "text_print", "id": "a"}}},
            }
        ],
    }
}


class FakeStream:
    def __init__(self, source):
        self.source = source

    def next(self):
        try:
            return self.source.queue.get(timeout=0.2)
        except queue.Empty:
            return True, []

    def close(self):
        pass


class FakeChanges:
    """Changes are put with push(complete, changes)"""

    def __init__(self):
        self.queue = queue.Queue()
        self.filters = []
        self.opened = threading.Event()

    def open(self, filter):
        self.filters.append(filter)
        self.opened.set()
        return FakeStream(self)

    def push(self, *changes, complete=True):
        self.queue.put((complete, [dict({"old_name": ""}, **c) for c in changes]))


def _change(change_type, device, name, old_name=""):
    return {"change_type": change_type, "device": device, "name": name, "old_name": old_name}


@pytest.fixture
def stored(store):
    store.put("procedure", "bly", json.dumps(BLOCKLY), ["procedure:blockly"])
    store.put("globals", "speed", 2.5, [], datatype="double")
    return store


@pytest.fixture
def changes():
    return FakeChanges()


async def test_read_resources(stored, system, tmp_path):
    server = create_server(stored, tmp_path / "c", system=system)
    async with Client(server) as client:
        templates = {t.uri_template for t in (await client.list_resource_templates()).resource_templates}
        assert {
            "pyri://procedures/{name}.py",
            "pyri://procedures/{name}.blockly.yaml",
            "pyri://globals/{name}.json",
        } <= templates

        r = await client.read_resource("pyri://procedures/hello.py")
        assert r.contents[0].text == stored.vars[("procedure", "hello")][0]
        r = await client.read_resource("pyri://procedures/bly.blockly.yaml")
        assert "procedure: bly" in r.contents[0].text and "text_print" in r.contents[0].text
        r = await client.read_resource("pyri://globals/speed.json")
        g = json.loads(r.contents[0].text)
        assert g["value"] == 2.5 and g["name"] == "speed"

        for uri, msg in (
            ("pyri://procedures/bly.py", "is a Blockly procedure: read pyri://procedures/bly.blockly.yaml"),
            ("pyri://procedures/hello.blockly.yaml", "is a PyRI procedure: read pyri://procedures/hello.py"),
            ("pyri://procedures/nothing.py", "There is no procedure named nothing"),
        ):
            with pytest.raises(Exception, match=msg):
                await client.read_resource(uri)


def test_uris_for(stored):
    w = ResourceWatcher(FakeChanges(), lambda: ["pyri://globals/a.json"])
    assert w.uris_for(True, [_change("value", "globals", "speed")]) == ["pyri://globals/speed.json"]
    assert w.uris_for(True, [_change("renamed", "procedure", "new", "old")]) == [
        "pyri://procedures/old.py",
        "pyri://procedures/old.blockly.yaml",
        "pyri://procedures/new.py",
        "pyri://procedures/new.blockly.yaml",
    ]
    # Missed changes, or a configuration change: everything
    assert w.uris_for(False, []) == ["pyri://globals/a.json"]
    assert w.uris_for(True, [_change("configuration", "", "")]) == ["pyri://globals/a.json"]


async def _wait_for(pred, timeout=5.0):
    with anyio.fail_after(timeout):
        while not pred():
            await anyio.sleep(0.02)


@pytest.mark.filterwarnings("ignore:resources/.*subscribe is removed")
async def test_subscribe_legacy(stored, system, changes, tmp_path):
    """resources/subscribe (before 2026-07-28): only the subscribed URIs are notified"""
    server = create_server(stored, tmp_path / "c", system=system, changes=changes)
    got = []

    async def handler(msg):
        if isinstance(msg, ResourceUpdatedNotification):
            got.append(str(msg.params.uri))

    async with Client(server, mode="legacy", message_handler=handler) as client:
        caps = client.session.get_server_capabilities() if hasattr(client.session, "get_server_capabilities") else None
        if caps is not None:
            assert caps.resources.subscribe
        await client.subscribe_resource("pyri://globals/speed.json")
        await anyio.to_thread.run_sync(changes.opened.wait, 5)
        assert changes.filters == [{"device": {"$in": ["procedure", "globals"]}}]

        changes.push(_change("value", "globals", "other"), _change("value", "globals", "speed"))
        await _wait_for(lambda: got)
        assert got == ["pyri://globals/speed.json"]

        await client.unsubscribe_resource("pyri://globals/speed.json")
        changes.push(_change("value", "globals", "speed"))
        await client.subscribe_resource("pyri://procedures/hello.py")
        changes.push(_change("value", "procedure", "hello"))
        await _wait_for(lambda: len(got) > 1)
        assert got == ["pyri://globals/speed.json", "pyri://procedures/hello.py"]
    server.resource_watcher.close()


async def test_listen(stored, system, changes, tmp_path):
    """subscriptions/listen (2026-07-28)"""
    server = create_server(stored, tmp_path / "c", system=system, changes=changes)
    async with Client(server) as client:
        async with client.listen(resource_subscriptions=["pyri://procedures/bly.blockly.yaml"]) as sub:
            await anyio.to_thread.run_sync(changes.opened.wait, 5)
            changes.push(_change("value", "procedure", "hello"))
            changes.push(_change("info", "procedure", "bly"))
            with anyio.fail_after(5):
                event = await sub.__anext__()
            assert str(event.uri) == "pyri://procedures/bly.blockly.yaml"
            # A configuration change updates every resource
            changes.push(_change("configuration", "", ""))
            with anyio.fail_after(5):
                event = await sub.__anext__()
            assert str(event.uri) == "pyri://procedures/bly.blockly.yaml"
    server.resource_watcher.close()
