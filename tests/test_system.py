import json

import pytest
from mcp import Client

from pyri.mcp.procedures import ProcedureError, Procedures
from pyri.client.program import file_to_program
from pyri.mcp.server import create_server
from pyri.client.errors import PyriError
from pyri.client.system import SystemTools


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
def tools(store, system, program_master):
    return SystemTools(store, system, program_master.state)


@pytest.fixture
def server(store, sandbox, program_master, system, tmp_path):
    return create_server(store, tmp_path / "checkout", sandbox, program_master, system)


@pytest.fixture
def bundles(store):
    store.put("globals", "cap_image", [1], ["kind:image", "bundle:cap", "image_sequence:cap"], datatype="Image")
    store.put("globals", "cap_state", [2], ["display:quiet", "bundle:cap"], datatype="State")
    return store


def test_list_globals_and_filter(tools, store):
    gs = tools.list_globals(None, False)
    assert [(g["kind"], g["name"]) for g in gs] == [("variable", "count"), ("variable", "pose1")]
    gs = tools.list_globals({"tags": "kind:joint_pose"}, False)
    assert [g["name"] for g in gs] == ["pose1"]
    assert gs[0]["datatype"] == "double[]" and len(gs[0]["uid"]) == 16
    assert "value" not in gs[0]
    assert store.calls[-1] == ("query", {"$and": [{"device": "globals"}, {"tags": "kind:joint_pose"}]})


def test_list_globals_bundles(tools, bundles):
    gs = {g["name"]: g for g in tools.list_globals(None, False)}
    assert set(gs) == {"cap", "cap_image", "count", "pose1"}
    assert gs["cap"]["kind"] == "bundle"
    assert [m["name"] for m in gs["cap"]["members"]] == ["cap_image", "cap_state"]
    assert gs["cap"]["attributes"] == ["image_sequence:cap"]
    gs = {g["name"]: g for g in tools.list_globals(None, True)}
    assert gs["cap_state"]["quiet"] is True


def test_get_and_set_global(tools, store, system):
    g = tools.get_global("pose1")
    assert g["value"] == [0.0, 1.0] and g["datatype"] == "double[]"
    r = tools.set_global("pose1", [1, 2], expected_updated_on=g["updated_on"])
    assert r["set"] and r["updated_on"] != g["updated_on"]
    assert store.vars[("globals", "pose1")][0] == [1, 2]
    with pytest.raises(PyriError, match="changed since"):
        tools.set_global("pose1", [3, 4], expected_updated_on=g["updated_on"])
    with pytest.raises(PyriError, match="no global variable"):
        tools.set_global("missing", 1)

    store.put("globals", "big", list(range(20000)), [], datatype="double[]")
    assert "value_omitted" in tools.get_global("big", max_value_chars=50000)
    assert "value_omitted" not in tools.get_global("big")

    with pytest.raises(PyriError, match="VariableConfigurationValueNotFound"):
        tools.get_global("pose1", "real")
    tools.set_global("pose1", [5, 6], configuration="real")
    assert tools.get_global("pose1", "real")["value"] == [5, 6]


def test_bundles_and_tags(tools, bundles):
    assert tools.list_bundles() == [{"name": "cap", "count": 2}]
    assert tools.list_bundles(category="image_sequence") == [{"name": "cap", "count": 1}]
    b = tools.get_bundle("cap")
    assert [(m["name"], m["datatype"]) for m in b["members"]] == [("cap_image", "Image"), ("cap_state", "State")]

    assert "kind" in [c["category"] for c in tools.list_tags()["categories"]]
    assert tools.list_tags("kind")["definitions"][0]["name"] == "joint_pose"
    with pytest.raises(PyriError, match="no tag category"):
        tools.list_tags("nope")

    with pytest.raises(PyriError, match="define a new tag"):
        tools.update_tags("globals", "count", ["kind:counter"], [])
    tools.define_tag("kind", "counter", "A counter")
    assert tools.update_tags("globals", "count", ["kind:counter"], [])["tags"] == ["kind:counter"]
    assert tools.update_tags("globals", "count", [], ["kind:counter"])["tags"] == []


def test_configurations(tools, system, program_master):
    assert [c["name"] for c in tools.list_configurations() if c["is_current"]] == ["sim"]
    program_master.flags = ["ready", "running"]
    with pytest.raises(PyriError, match="running"):
        tools.set_current_configuration("real")
    program_master.flags = ["ready", "stopped"]
    assert tools.set_current_configuration("real") == {"current_configuration": "real"}
    assert system.current == "real"
    program_master.available = False
    assert "warning" in tools.set_current_configuration("sim")


def test_devices(tools):
    ds = tools.list_devices()
    assert [d["nickname"] for d in ds] == ["robot", "raw"]
    assert ds[1]["raw_service"] is True
    assert [d["nickname"] for d in tools.list_devices(True)] == ["robot", "variable_storage", "raw"]
    assert tools.get_device_info("robot")["nickname"] == "robot"


def test_find_devices(tools):
    r = tools.find_devices()
    assert [d["device"] for d in r["found"]] == ["sim_robot|aa", "sim_camera|bb"]
    assert r["quiet_hidden"] == 1 and "quiet" not in r["found"][0]
    assert r["found"][0]["added_as"] == ["robot"]
    assert [d["device"] for d in tools.find_devices(show_quiet=True)["found"]][-1] == "pyri_sandbox|cc"
    assert [d["service_name"] for d in tools.find_devices(services=True)["found"]][-1] == "raw_counter"
    assert [d["service_name"] for d in tools.find_devices(query="acme CAM")["found"]] == ["camera"]
    assert tools.check_service_url("rr+tcp://h:1?service=s")["is_device"] is False
    with pytest.raises(PyriError, match="Could not connect"):
        tools.check_service_url("rr+tcp://bad")


def test_add_and_remove_device(tools, system, program_master):
    r = tools.add_device("camera", device="sim_camera|bb")
    assert r["nickname"] == "camera" and r["added"] and "list the devices" in r["note"]
    tools.add_device("counter", node="node1", service_name="raw_counter")
    tools.add_device("other", url="rr+tcp://h:2?service=o")
    assert [c[0] for c in system.add_calls] == ["camera", "counter", "other"]
    assert system.add_calls[1] == ("counter", None, "node1", "raw_counter", None, False)

    for kwargs, msg in (
        ({"nickname": " "}, "nickname is empty"),
        ({"nickname": "x"}, "exactly one of"),
        ({"nickname": "x", "device": "a", "url": "u"}, "exactly one of"),
        ({"nickname": "x", "node": "n"}, "needs both node and service_name"),
        ({"nickname": "x", "url": "u", "replace": True}, "replace isn't available with url"),
        ({"nickname": "robot", "device": "sim_robot|aa"}, "already a device named robot"),
        ({"nickname": "nothing", "device": "a", "replace": True}, "no device named nothing to replace"),
    ):
        with pytest.raises(PyriError, match=msg):
            tools.add_device(**kwargs)
    tools.add_device("robot", device="sim_robot|aa", replace=True)
    assert system.add_calls[-1][-1] is True

    program_master.flags = ["ready", "running"]
    with pytest.raises(PyriError, match="main program is running"):
        tools.add_device("cam2", device="sim_camera|bb")
    with pytest.raises(PyriError, match="main program is running"):
        tools.remove_device("camera")
    program_master.flags = ["ready", "stopped"]

    assert tools.remove_device("camera") == {"nickname": "camera", "removed": True}
    with pytest.raises(PyriError, match="no device named nope"):
        tools.remove_device("nope")
    with pytest.raises(PyriError, match="quiet: one of PyRI's own services"):
        tools.remove_device("variable_storage")
    tools.remove_device("variable_storage", force=True)
    assert system.removed == ["camera", "variable_storage"]


def test_copy_and_delete_procedure(store, tmp_path):
    procs = Procedures(store, tmp_path / "checkout")
    r = procs.copy_procedure("hello", "hello2")
    assert r["kind"] == "pyri"
    value, info = store.vars[("procedure", "hello2")]
    assert value == "def hello2():\n    print('hello')\n" and info.tags == ["procedure:pyri"]
    with pytest.raises(ProcedureError, match="already exists"):
        procs.copy_procedure("hello", "hello2")

    path = procs.read_procedure("hello2")["path"]
    with open(path, "a") as f:
        f.write("# changed\n")
    with pytest.raises(ProcedureError, match="not written"):
        procs.delete_procedure("hello2")
    assert procs.delete_procedure("hello2", discard=True)["deleted"]
    assert ("procedure", "hello2") not in store.vars
    assert not (tmp_path / "checkout" / "hello2.py").exists()


async def test_tools(server, store, program_master):
    program_master.write_program("main", file_to_program("steps:\n  - name: a\n    procedure: hello\n", None), True)
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {
            "get_global",
            "set_global",
            "list_bundles",
            "get_bundle",
            "list_tags",
            "update_tags",
            "define_tag",
            "list_configurations",
            "set_current_configuration",
            "list_devices",
            "get_device_info",
            "delete_procedure",
            "copy_procedure",
        } <= names
        assert _result(await client.call_tool("get_global", {"name": "count"}))["value"] == [3.0]
        assert _result(await client.call_tool("set_global", {"name": "count", "value": 4}))["set"]
        store.put("globals", "pose", {"x": 1}, [], datatype="com.robotraconteur.geometry.Pose")
        assert "only strings" in _error(await client.call_tool("set_global", {"name": "pose", "value": 1}))
        assert _result(await client.call_tool("copy_procedure", {"name": "hello", "new_name": "hello3"}))
        d = _result(await client.call_tool("delete_procedure", {"name": "hello"}))
        assert d["deleted"] and "main program" in d["warning"]
        assert [d["nickname"] for d in _result(await client.call_tool("list_devices", {}))] == ["robot", "raw"]
