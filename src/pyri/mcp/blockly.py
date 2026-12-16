"""Blockly procedures checked out as `<checkout_dir>/<name>.blockly.yaml`, in the hierarchical form of
pyri.util.blockly_tree. The stored form stays Blockly JSON, so the WebUI's editor is unchanged."""

import json
from typing import List, Optional

from .procedures import (
    BLOCKLY_TAG,
    NEW_PROCEDURE_DOC,
    PROCEDURE_DEVICE,
    ConflictError,
    ProcedureError,
    _Checkouts,
    _hash,
    check_name,
    procedure_kind,
)
from pyri.client.errors import PyriError as StoreError, VariableNotFound

HEADER = """\
# A PyRI Blockly procedure, as a tree (pyri-mcp). A block is {type: {FIELD: value, INPUT: block, STATEMENTS: [blocks]}}:
# a field is a scalar, a value input is a block, a statement input is a list of blocks; a variable field is the
# variable's name. comment: is a block's comment. controls_if has branches: [{if: block, do: [blocks]}] and else:
# [blocks]; lists_create_with has items: [blocks]. blockly_block_catalog lists the blocks, their fields and inputs.
"""


def _tree_module():
    from pyri.util import blockly_tree

    return blockly_tree


def tree_text(doc) -> str:
    bt = _tree_module()
    return HEADER + bt.dump_tree(bt.to_tree(doc))


def parse_file(name: str, src: str, path: str) -> dict:
    """The tree of a checkout file, checked for structure and for the procedure's name"""
    bt = _tree_module()
    try:
        tree = bt.load_tree(src, path)
        bt.from_tree(tree)
    except bt.BlocklyTreeError as e:
        msg = str(e)
        raise ProcedureError(msg if msg.startswith(path) else f"{path}: {msg}") from e
    if tree.get("procedure") != name:
        raise ProcedureError(
            f"{path}: procedure is {tree.get('procedure')!r}: it must be {name!r}, the procedure's name (the sandbox "
            "runs the function named after the procedure)"
        )
    return tree


class BlocklyCheckouts(_Checkouts):
    noun = "Blockly procedure"
    device = PROCEDURE_DEVICE
    tag = BLOCKLY_TAG
    section = "blockly"
    new_doc = NEW_PROCEDURE_DOC
    suffix = ".blockly.yaml"
    read_tool, write_tool, release_tool = "read_procedure", "write_procedure", "release_procedure"

    def check_name(self, name):
        check_name(name)

    def check_source(self, name, src, path):
        parse_file(name, src, path)

    def check_editable(self, name, value, info):
        kind = procedure_kind(info.tags)
        if kind != "blockly":
            raise ConflictError(f"{name} in PyRI is now a {kind} procedure, not a Blockly one: it can't be replaced")

    def to_json(self, src: str, stored: Optional[str]) -> str:
        bt = _tree_module()
        tree = bt.load_tree(src)
        stored_doc = None
        if stored is not None:
            try:
                stored_doc = json.loads(stored)
            except ValueError:
                stored_doc = None
        return json.dumps(bt.from_tree(tree, stored_doc))

    def same_value(self, value, src):
        bt = _tree_module()
        try:
            return bt.to_tree(value) == bt.to_tree(bt.from_tree(bt.load_tree(src)))
        except bt.BlocklyTreeError:
            return False

    def add_value(self, name, src):
        self.store.add_string_variable(self.device, name, self.to_json(src, None), [self.tag], self.new_doc)

    def set_value(self, name, src, current):
        self.store.set_string_variable(self.device, name, self.to_json(src, current))

    def read(self, name: str, overwrite_local: bool = False, value=None, info=None) -> dict:
        check_name(name)
        index = self.index.load(self.section)
        self.refuse_local_changes(name, index, overwrite_local)
        if value is None:
            src = HEADER + _tree_module().dump_tree(_tree_module().new_procedure_tree(name))
            self.write_file(name, src)
            index[name] = {"new": True, "updated_on": None, "sha256": _hash(src)}
            self.index.save(self.section, index)
            return {
                "name": name,
                "kind": "blockly",
                "path": str(self.path(name)),
                "new": True,
                "message": f"Blockly procedure {name} doesn't exist yet. A new one was started in the file. Edit it, "
                "then call write_procedure to create it in PyRI.",
            }
        try:
            text = tree_text(value)
        except _tree_module().BlocklyTreeError as e:
            raise ProcedureError(f"{name} can't be shown as a tree: {e}") from e
        ret = self.check_out(name, text, info, index)
        ret["kind"] = "blockly"
        return ret


def check_with_sandbox(sandbox, name: str, src: str, stored: Optional[str], path: str) -> List[str]:
    """Check a checked-out Blockly procedure with the sandbox (Blockly itself). Raises ProcedureError with the
    problems, each naming its block by its place in the tree; returns the warnings. Without a sandbox, returns a
    warning that it wasn't checked."""
    bt = _tree_module()
    if sandbox is None:
        return ["Not checked with Blockly: pyri-mcp has no connection to the PyRI sandbox"]
    tree = bt.load_tree(src, path)
    stored_doc = None
    if stored is not None:
        try:
            stored_doc = json.loads(stored)
        except ValueError:
            pass
    doc, paths = bt.from_tree_with_paths(tree, stored_doc)
    try:
        res = sandbox.compile_blockly(json.dumps(doc))
    except (StoreError, ValueError) as e:
        return [f"Not checked with Blockly: {e}"]

    def name_blocks(text):
        for bid, p in paths.items():
            text = text.replace(json.dumps(bid), p).replace(bid, p)
        return text

    problems = [name_blocks(p) for p in res.get("problems", [])]
    if problems:
        raise ProcedureError(f"{path} is not a valid Blockly procedure:\n" + "\n".join(f"- {p}" for p in problems))
    return [name_blocks(w) for w in res.get("warnings", [])]


def compile_python(sandbox, doc_json: str) -> dict:
    res = sandbox.compile_blockly(doc_json)
    return {"python": res.get("python"), "problems": res.get("problems", []), "warnings": res.get("warnings", [])}


def catalog_entries(catalog: List[dict], query: Optional[str], category: Optional[str], full: bool) -> List[dict]:
    words = [w.lower() for w in (query or "").split()]
    ret = []
    for b in catalog:
        if category and (b.get("category") or "").lower() != category.lower():
            continue
        text = " ".join(
            [b["type"], b.get("text") or "", b.get("tooltip") or "", b.get("doc") or "", b.get("category") or ""]
        ).lower()
        if any(w not in text for w in words):
            continue
        e = {
            "type": b["type"],
            "category": b.get("category"),
            "kind": "value" if b.get("output") else "statement",
            "text": b.get("text") or "",
        }
        doc = (b.get("doc") or b.get("tooltip") or "").strip()
        if doc:
            e["doc"] = doc if full else doc.splitlines()[0]
        fields = []
        for f in b.get("fields", []):
            if f.get("kind") == "label":
                continue
            fd = {"name": f["name"], "kind": f.get("kind")}
            if f.get("options") is not None:
                fd["options"] = f["options"]
            if "default" in f and full:
                fd["default"] = f["default"]
            fields.append(fd)
        if fields:
            e["fields"] = fields
        inputs = [{k: v for k, v in i.items() if k in ("name", "kind", "check")} for i in b.get("inputs", [])]
        if inputs:
            e["inputs"] = inputs
        if b.get("output_check") and full:
            e["output_check"] = b["output_check"]
        if b.get("sandbox_function"):
            e["sandbox_function"] = b["sandbox_function"]
        ret.append(e)
    return ret


def find_stored(store, name):
    """(value, info) of a stored procedure, or (None, None)"""
    try:
        return store.get_variable(PROCEDURE_DEVICE, name)
    except VariableNotFound:
        return None, None
