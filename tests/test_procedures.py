import json

import pytest

from pyri.mcp.procedures import ConflictError, ProcedureError, Procedures, and_filter


@pytest.fixture
def procs(store, tmp_path):
    return Procedures(store, tmp_path / "checkout")


def test_list_procedures(procs):
    ps = procs.list_procedures()
    assert [(p["name"], p["kind"]) for p in ps] == [("blocks", "blockly"), ("hello", "pyri")]
    assert all("checkout" not in p for p in ps)


def test_list_globals_and_filter(procs, store):
    assert [g["name"] for g in procs.list_globals()] == ["count", "pose1"]
    gs = procs.list_globals({"tags": "kind:joint_pose"})
    assert [g["name"] for g in gs] == ["pose1"]
    assert gs[0]["datatype"] == "double[]"
    assert "value" not in gs[0]
    assert store.calls[-1] == ("query", {"$and": [{"device": "globals"}, {"tags": "kind:joint_pose"}]})


def test_and_filter():
    assert and_filter({"a": 1}, None) == {"a": 1}
    assert and_filter({"a": 1}, {}) == {"a": 1}
    assert and_filter({"a": 1}, '{"b": 2}') == {"$and": [{"a": 1}, {"b": 2}]}
    with pytest.raises(ProcedureError):
        and_filter({"a": 1}, "[1]")


def test_checkout_edit_write_release(procs, store):
    r = procs.read_procedure("hello")
    path = r["path"]
    assert r["new"] is False
    with open(path) as f:
        assert f.read() == "def hello():\n    print('hello')\n"
    [p] = [p for p in procs.list_procedures() if p["name"] == "hello"]
    assert p["checkout"] == {"path": path, "file_exists": True, "local_changes": False}

    with open(path, "w") as f:
        f.write("def hello():\n    print('hello world')\n")
    [p] = [p for p in procs.list_procedures() if p["name"] == "hello"]
    assert p["checkout"]["local_changes"] is True

    # Release refuses unsaved changes
    with pytest.raises(ProcedureError, match="not written"):
        procs.release_procedure("hello")

    w = procs.write_procedure("hello")
    assert w["result"] == "written"
    assert store.vars[("procedure", "hello")][0] == "def hello():\n    print('hello world')\n"
    assert w["updated_on"] == store.vars[("procedure", "hello")][1].updated_on

    # A second edit and write works without reading again
    with open(path, "w") as f:
        f.write("def hello():\n    print('again')\n")
    assert procs.write_procedure("hello")["result"] == "written"
    assert procs.write_procedure("hello")["result"] == "unchanged"

    assert procs.release_procedure("hello") == {"name": "hello", "released": True}
    assert not (procs.checkout_dir / "hello.py").exists()
    assert "checkout" not in [p for p in procs.list_procedures() if p["name"] == "hello"][0]


def test_new_procedure(procs, store):
    r = procs.read_procedure("move_it")
    assert r["new"] is True
    with open(r["path"]) as f:
        assert f.read() == "def move_it():\n    pass\n"
    assert [p for p in procs.list_procedures() if p["name"] == "move_it"][0]["new"] is True
    with pytest.raises(ProcedureError, match="never written"):
        procs.release_procedure("move_it")

    w = procs.write_procedure("move_it")
    assert w["result"] == "created"
    assert ("add", "procedure", "move_it", ("procedure:pyri",), "User defined procedure") in store.calls
    assert procs.release_procedure("move_it")["released"]


def test_new_procedure_created_elsewhere(procs, store):
    procs.read_procedure("p2")
    store.put("procedure", "p2", "def p2():\n    return 1\n", ["procedure:pyri"])
    with pytest.raises(ConflictError, match="created in PyRI by someone else"):
        procs.write_procedure("p2")
    assert procs.write_procedure("p2", force=True)["result"] == "written"


def test_conflict(procs, store):
    path = procs.read_procedure("hello")["path"]
    with open(path, "w") as f:
        f.write("def hello():\n    print('mine')\n")
    store.put("procedure", "hello", "def hello():\n    print('theirs')\n", ["procedure:pyri"])
    with pytest.raises(ConflictError, match="changed in PyRI since it was checked out"):
        procs.write_procedure("hello")
    assert store.vars[("procedure", "hello")][0] == "def hello():\n    print('theirs')\n"

    # read_procedure refuses to overwrite the local change, unless asked
    with pytest.raises(ProcedureError, match="not written"):
        procs.read_procedure("hello")

    assert procs.write_procedure("hello", force=True)["result"] == "written"
    assert store.vars[("procedure", "hello")][0] == "def hello():\n    print('mine')\n"


def test_deleted_elsewhere(procs, store):
    procs.read_procedure("hello")
    del store.vars[("procedure", "hello")]
    with pytest.raises(ConflictError, match="deleted"):
        procs.write_procedure("hello")
    assert procs.write_procedure("hello", force=True)["result"] == "created"


def test_overwrite_local(procs, store):
    path = procs.read_procedure("hello")["path"]
    with open(path, "w") as f:
        f.write("def hello():\n    pass\n")
    r = procs.read_procedure("hello", overwrite_local=True)
    with open(r["path"]) as f:
        assert "print('hello')" in f.read()


@pytest.mark.parametrize(
    "src,match",
    [
        ("def hello(:\n", "line 1"),
        ("def other():\n    pass\n", "must define the function hello"),
        ("if True:\n    def hello():\n        pass\n", "must define the function hello"),
    ],
)
def test_bad_source(procs, store, src, match):
    path = procs.read_procedure("hello")["path"]
    with open(path, "w") as f:
        f.write(src)
    with pytest.raises(ProcedureError, match=match):
        procs.write_procedure("hello")
    assert ("set", "procedure", "hello") not in store.calls


def test_blockly_refused(procs):
    with pytest.raises(ProcedureError, match="Blockly"):
        procs.read_procedure("blocks")


@pytest.mark.parametrize("name", ["../evil", "1abc", "a-b", "", "a/b", "a.b"])
def test_bad_names(procs, name):
    for fn in (procs.read_procedure, procs.write_procedure, procs.release_procedure):
        # read_procedure tells that a.b is a user module procedure, edited as its module
        with pytest.raises(ProcedureError, match="Invalid procedure name|read_user_module"):
            fn(name)


def test_write_not_checked_out(procs):
    with pytest.raises(ProcedureError, match="not checked out"):
        procs.write_procedure("hello")
    with pytest.raises(ProcedureError, match="not checked out"):
        procs.release_procedure("hello")


def test_index_survives_restart(procs, store):
    procs.read_procedure("hello")
    procs2 = Procedures(store, procs.checkout_dir)
    with open(procs2.path("hello"), "w") as f:
        f.write("def hello():\n    print(2)\n")
    assert procs2.write_procedure("hello")["result"] == "written"
    with open(procs.checkout_dir / ".pyri-mcp.json") as f:
        assert "hello" in json.load(f)["procedures"]


def test_crlf_is_stored_as_lf(procs, store):
    path = procs.read_procedure("hello")["path"]
    with open(path, "rb") as f:
        assert b"\r" not in f.read()
    [p] = [p for p in procs.list_procedures() if p["name"] == "hello"]
    assert p["checkout"]["local_changes"] is False

    # An editor that saves with Windows line endings
    with open(path, "wb") as f:
        f.write(b"def hello():\r\n    print('crlf')\r\n")
    assert procs.write_procedure("hello")["result"] == "written"
    assert store.vars[("procedure", "hello")][0] == "def hello():\n    print('crlf')\n"
    assert procs.release_procedure("hello")["released"]


def test_uids_listed(procs, store):
    uid = store.vars[("procedure", "hello")][1].uid
    assert {p["name"]: p["uid"] for p in procs.list_procedures()}["hello"] == uid
    assert procs.read_procedure("hello")["uid"] == uid
    assert all(len(g["uid"]) == 16 for g in procs.list_globals())


def test_renamed_elsewhere(procs, store):
    path = procs.read_procedure("hello")["path"]
    with open(path, "w") as f:
        f.write("def hello():\n    print('mine')\n")
    store.rename("procedure", "hello", "hi")
    with pytest.raises(ConflictError, match="renamed in PyRI to hi"):
        procs.write_procedure("hello")
    assert ("procedure", "hello") not in store.vars
    # force creates hello again, as a new procedure
    assert procs.write_procedure("hello", force=True)["result"] == "created"
    assert store.vars[("procedure", "hello")][1].uid != store.vars[("procedure", "hi")][1].uid


def test_deleted_and_created_again_elsewhere(procs, store):
    procs.read_procedure("hello")
    old_uid = store.vars[("procedure", "hello")][1].uid
    del store.vars[("procedure", "hello")]
    store.put("procedure", "hello", "def hello():\n    print('new')\n", ["procedure:pyri"])
    assert store.vars[("procedure", "hello")][1].uid != old_uid
    with open(procs.path("hello"), "w") as f:
        f.write("def hello():\n    print('mine')\n")
    with pytest.raises(ConflictError, match="deleted and created again"):
        procs.write_procedure("hello")
    assert procs.write_procedure("hello", force=True)["result"] == "written"
    # The checkout now follows the new procedure
    with open(procs.path("hello"), "w") as f:
        f.write("def hello():\n    print('mine again')\n")
    assert procs.write_procedure("hello")["result"] == "written"


def test_checkout_without_uid_still_writes(procs, store):
    # An index written by an older pyri-mcp has no uid
    procs.read_procedure("hello")
    index = json.loads((procs.checkout_dir / ".pyri-mcp.json").read_text())
    del index["procedures"]["hello"]["uid"]
    (procs.checkout_dir / ".pyri-mcp.json").write_text(json.dumps(index))
    with open(procs.path("hello"), "w") as f:
        f.write("def hello():\n    print('mine')\n")
    assert procs.write_procedure("hello")["result"] == "written"
