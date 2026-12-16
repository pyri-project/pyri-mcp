import json
import os

import pytest

from pyri.client.errors import PyriError
from pyri.mcp.procedures import ConflictError, ProcedureError, Procedures, new_module_source

CELL_SRC = '"""Cell"""\nfrom pyri.user_module import procedure\n\n@procedure\ndef go(n: int):\n    pass\n'


@pytest.fixture
def procs(store, sandbox, tmp_path):
    return Procedures(store, tmp_path / "checkout", sandbox)


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


def test_list_user_modules(procs, store):
    [m] = procs.list_user_modules()
    assert m["name"] == "cell"
    assert m["uid"] == store.vars[("user_module", "cell")][1].uid
    assert m["procedures"] == ["cell.go"]
    assert m["diagnostics"] == []
    assert "checkout" not in m
    assert store.calls[-1] == ("query", {"device": "user_module", "tags": "user_module:python"})


def test_module_checkout_round_trip(procs, store):
    r = procs.read_user_module("cell")
    path = r["path"]
    assert path.endswith("user_modules/cell.py") or path.endswith("user_modules\\cell.py")
    with open(path) as f:
        assert f.read() == CELL_SRC
    [m] = procs.list_user_modules()
    assert m["checkout"] == {"path": path, "file_exists": True, "local_changes": False}

    new_src = CELL_SRC + "\n@procedure\ndef back(n: int):\n    pass\n"
    _write(path, new_src)
    with pytest.raises(ProcedureError, match="not written"):
        procs.release_user_module("cell")
    w = procs.write_user_module("cell")
    assert w["result"] == "written"
    assert w["diagnostics"] == []
    assert store.vars[("user_module", "cell")][0] == new_src
    assert procs.write_user_module("cell")["result"] == "unchanged"
    assert procs.release_user_module("cell") == {"name": "cell", "released": True}

    # The procedures' and the modules' checkouts are separate sections of the one index
    procs.read_procedure("hello")
    procs.read_user_module("cell")
    with open(procs.checkout_dir / ".pyri-mcp.json") as f:
        index = json.load(f)
    assert set(index["procedures"]) == {"hello"}
    assert set(index["user_modules"]) == {"cell"}


def test_module_conflict(procs, store):
    path = procs.read_user_module("cell")["path"]
    _write(path, CELL_SRC + "# mine\n")
    store.put("user_module", "cell", CELL_SRC + "# theirs\n", ["user_module:python"])
    with pytest.raises(ConflictError, match="changed in PyRI since it was checked out.*read_user_module"):
        procs.write_user_module("cell")
    assert procs.write_user_module("cell", force=True)["result"] == "written"


def test_broken_module_diagnostics(procs, store):
    path = procs.read_user_module("cell")["path"]
    _write(path, CELL_SRC + "BROKEN = 1\n")
    w = procs.write_user_module("cell")
    assert w["result"] == "written"
    [d] = w["diagnostics"]
    assert d["text"] == 'User module "cell" failed to load:\nBROKEN'
    assert (d["source_type"], d["source_name"], d["line"]) == ("user_module", "cell", len(CELL_SRC.splitlines()) + 1)
    [m] = procs.list_user_modules()
    assert m["diagnostics"] == w["diagnostics"]
    assert m["procedures"] == []


def test_syntax_error_refused(procs, store):
    path = procs.read_user_module("cell")["path"]
    _write(path, "def broken(:\n")
    with pytest.raises(ProcedureError, match="line 1"):
        procs.write_user_module("cell")
    assert ("set", "user_module", "cell") not in store.calls


def test_create_user_module(procs, store):
    r = procs.create_user_module("tools", "Helpers for the cell")
    assert r["new"] is False
    assert ("add", "user_module", "tools", ("user_module:python",), "Helpers for the cell") in store.calls
    with open(r["path"]) as f:
        assert f.read() == new_module_source("Helpers for the cell")
    assert r["diagnostics"] == []
    with pytest.raises(ProcedureError, match="already exists"):
        procs.create_user_module("tools")
    with pytest.raises(ProcedureError, match="already exists"):
        procs.create_user_module("cell")


def test_read_missing_module(procs):
    with pytest.raises(ProcedureError, match="create_user_module"):
        procs.read_user_module("nope")


def test_rename_user_module(procs, store):
    path = procs.read_user_module("cell")["path"]
    uid = store.vars[("user_module", "cell")][1].uid
    r = procs.rename_user_module("cell", "cell2")
    assert r["renamed"] is True
    assert r["path"].endswith("cell2.py")
    assert store.vars[("user_module", "cell2")][1].uid == uid
    assert ("user_module", "cell") not in store.vars
    assert not os.path.exists(path)
    # The checkout follows the rename: an edit writes without a conflict
    _write(r["path"], CELL_SRC + "# edited\n")
    assert procs.write_user_module("cell2")["result"] == "written"
    # A checked-out name can't be renamed to
    procs.create_user_module("tools")
    with pytest.raises(ProcedureError, match="checked out"):
        procs.rename_user_module("cell2", "tools")


def test_rename_refuses_existing_name(procs, store):
    store.put("user_module", "other", "", ["user_module:python"])
    with pytest.raises(ProcedureError, match="already exists"):
        procs.rename_user_module("cell", "other")
    with pytest.raises(ProcedureError, match="same"):
        procs.rename_user_module("cell", "cell")


def test_renamed_elsewhere(procs, store):
    path = procs.read_user_module("cell")["path"]
    _write(path, CELL_SRC + "# mine\n")
    store.rename("user_module", "cell", "cell_b")
    with pytest.raises(ConflictError, match="renamed in PyRI to cell_b"):
        procs.write_user_module("cell")


def test_delete_user_module(procs, store):
    path = procs.read_user_module("cell")["path"]
    _write(path, CELL_SRC + "# unsaved\n")
    with pytest.raises(ProcedureError, match="discard=true"):
        procs.delete_user_module("cell")
    assert ("user_module", "cell") in store.vars
    r = procs.delete_user_module("cell", discard=True)
    assert r["deleted"] is True
    assert ("user_module", "cell") not in store.vars
    assert procs.list_user_modules() == []
    with pytest.raises(ProcedureError, match="not checked out"):
        procs.release_user_module("cell")


@pytest.mark.parametrize("name", ["Cell", "1a", "a-b", "", "a/b", "../x", "cell_", "a.b"])
def test_bad_module_names(procs, name):
    for fn in (procs.read_user_module, procs.write_user_module, procs.release_user_module, procs.create_user_module):
        with pytest.raises(PyriError, match="Invalid user module name"):
            fn(name)
    with pytest.raises(PyriError, match="Invalid user module name"):
        procs.rename_user_module("cell", name)


def test_module_procedures_listed(procs):
    ps = {p["name"]: p for p in procs.list_procedures()}
    assert ps["cell.go"] == {
        "name": "cell.go",
        "kind": "module",
        "module": "cell",
        "doc": "",
        "parameters": [{"name": "n", "type": "int"}],
        "read_only": True,
    }
    assert ps["hello"]["parameters"] == []
    # A filter is a variable query: the module procedures aren't variables
    assert "cell.go" not in {p["name"] for p in procs.list_procedures({"tags": "procedure:pyri"})}
    with pytest.raises(ProcedureError, match="read_user_module"):
        procs.read_procedure("cell.go")


def test_without_sandbox(store, sandbox, tmp_path):
    sandbox.available = False
    procs = Procedures(store, tmp_path / "checkout", sandbox)
    assert "cell.go" not in {p["name"] for p in procs.list_procedures()}
    [m] = procs.list_user_modules()
    assert "procedures" not in m and "diagnostics" not in m
    path = procs.read_user_module("cell")["path"]
    _write(path, CELL_SRC + "# x\n")
    w = procs.write_user_module("cell")
    assert w["result"] == "written"
    assert "sandbox" in w["diagnostics_unavailable"]


def test_write_procedure_diagnostics(procs, store, sandbox):
    path = procs.read_procedure("hello")["path"]
    _write(path, "def hello():\n    print(1)\n")
    store.put("user_module", "bad", "BROKEN", ["user_module:python"])
    # Only the diagnostics about this procedure
    assert procs.write_procedure("hello")["diagnostics"] == []
