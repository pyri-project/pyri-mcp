import json

import pytest
from mcp import Client

from pyri.mcp.procedures import ProcedureError, Procedures
from pyri.mcp.server import create_server

STORED = {
    "blocks": {
        "languageVersion": 0,
        "blocks": [
            {
                "type": "procedures_defnoreturn",
                "id": "proc",
                "x": 12,
                "y": 34,
                "fields": {"NAME": "blink"},
                "inputs": {
                    "STACK": {
                        "block": {
                            "type": "text_print",
                            "id": "p1",
                            "inputs": {"TEXT": {"block": {"type": "text", "id": "t1", "fields": {"TEXT": "on"}}}},
                        }
                    }
                },
            }
        ],
    }
}


def _result(r):
    assert not r.is_error, r.content
    if r.structured_content is not None:
        sc = r.structured_content
        return sc.get("result", sc)
    return json.loads(r.content[0].text)


def _error(r):
    assert r.is_error, r.content
    return r.content[0].text


@pytest.fixture
def stored(store):
    store.put("procedure", "blink", json.dumps(STORED), ["procedure:blockly"])
    return store


@pytest.fixture
def procs(stored, sandbox, tmp_path):
    return Procedures(stored, tmp_path / "checkout", sandbox)


def test_checkout_edit_write(procs, stored, sandbox):
    r = procs.read_procedure("blink")
    assert r["kind"] == "blockly" and r["path"].endswith("blink.blockly.yaml")
    with open(r["path"]) as f:
        text = f.read()
    assert "procedure: blink" in text and "{text: {TEXT: 'on'}}" in text
    assert procs.write_procedure("blink")["result"] == "unchanged"

    with open(r["path"], "w") as f:
        f.write(text.replace("'on'", "'off'") + "  - text_print: {TEXT: {text: {TEXT: again}}}\n")
    w = procs.write_procedure("blink")
    assert w["result"] == "written" and w["kind"] == "blockly"
    doc = json.loads(stored.vars[("procedure", "blink")][0])
    d = doc["blocks"]["blocks"][0]
    # The definition and the first print keep their ids and position
    assert (d["id"], d["x"], d["y"]) == ("proc", 12, 34)
    first = d["inputs"]["STACK"]["block"]
    assert first["id"] == "p1" and first["inputs"]["TEXT"]["block"]["fields"]["TEXT"] == "off"
    assert first["next"]["block"]["inputs"]["TEXT"]["block"]["fields"]["TEXT"] == "again"
    # Checked with Blockly (the sandbox) before writing
    assert sandbox.compiled["blocks"]["blocks"][0]["id"] == "proc"
    assert [p["checkout"]["local_changes"] for p in procs.list_procedures() if p["name"] == "blink"] == [False]
    assert procs.release_procedure("blink")["released"]


def test_problems_and_warnings(procs, stored):
    path = procs.read_procedure("blink")["path"]
    with open(path, "a") as f:
        f.write("  - bad_block: {}\n")
    with pytest.raises(ProcedureError, match=r"body\[1\].bad_block \(bad_block\): there is no block type"):
        procs.write_procedure("blink")
    with open(path, "w") as f:
        f.write("procedure: blink\nbody:\n  - text_print: {}\n")
    w = procs.write_procedure("blink")
    assert w["warnings"] == ["block body[0].text_print (text_print): its input TEXT is empty"]

    with open(path, "w") as f:
        f.write("procedure: other\nbody: []\n")
    with pytest.raises(ProcedureError, match="must be 'blink'"):
        procs.write_procedure("blink")
    with open(path, "w") as f:
        f.write("procedure: blink\nbody: [{a: 1, b: 2}]\n")
    with pytest.raises(ProcedureError, match=r"body\[0\]: a block is a mapping with one key"):
        procs.write_procedure("blink")


def test_new_blockly_procedure(procs, stored):
    r = procs.read_procedure("fresh", kind="blockly")
    assert r["new"] and r["path"].endswith("fresh.blockly.yaml")
    with open(r["path"], "a") as f:
        f.write("")
    with open(r["path"]) as f:
        text = f.read()
    with open(r["path"], "w") as f:
        f.write(text.replace("body: []", "body:\n  - text_print: {TEXT: {text: {TEXT: hi}}}"))
    assert procs.write_procedure("fresh")["result"] == "created"
    value, info = stored.vars[("procedure", "fresh")]
    assert info.tags == ["procedure:blockly"]
    assert json.loads(value)["blocks"]["blocks"][0]["fields"]["NAME"] == "fresh"

    with pytest.raises(ProcedureError, match="is a blockly procedure, not a pyri one"):
        procs.read_procedure("fresh", kind="pyri")
    # A name checked out as one kind can't be checked out as the other
    procs.read_procedure("newpy")
    with pytest.raises(ProcedureError, match="checked out as a PyRI procedure"):
        procs.read_procedure("newpy", kind="blockly")


def test_python_and_catalog(procs, stored):
    r = procs.blockly_python("blink")
    assert r["python"].startswith("def ") and r["problems"] == []
    with pytest.raises(ProcedureError, match="not a Blockly procedure"):
        procs.blockly_python("hello")
    cat = procs.blockly_block_catalog("move")
    assert [b["type"] for b in cat] == ["robot_movej"]
    assert cat[0]["doc"] == "Move the robot" and cat[0]["sandbox_function"] == "robot_movej"
    assert procs.blockly_block_catalog(category="text")[0]["type"] == "text_print"
    assert "\n" in procs.blockly_block_catalog("move", full=True)[0]["doc"]


async def test_tools(stored, sandbox, tmp_path):
    server = create_server(stored, tmp_path / "checkout", sandbox)
    async with Client(server) as client:
        r = _result(await client.call_tool("read_procedure", {"name": "made", "kind": "blockly"}))
        assert r["kind"] == "blockly"
        assert _result(await client.call_tool("blockly_python", {"name": "blink"}))["python"]
        assert _result(await client.call_tool("blockly_block_catalog", {"query": "print"}))[0]["type"] == "text_print"
        assert "kind" in _error(await client.call_tool("read_procedure", {"name": "x", "kind": "java"}))
