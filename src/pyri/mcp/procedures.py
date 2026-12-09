"""Procedures checked out to files: the logic behind the procedure tools.

A checkout is a file `<checkout_dir>/<name>.py` and an entry in the index `<checkout_dir>/.pyri-mcp.json`, which keeps
the procedure's updated_on when it was read or last written, a hash of the text it had then, and the procedure's uid,
which tells a rename or a re-created procedure from the one checked out. The index survives a
restart of the server. The methods are blocking and not thread-safe: the server calls them one at a time.
"""

import ast
import hashlib
import json
import os
import re
from pathlib import Path
from typing import List, Optional

from .store import VariableNotFound, VariableStore

PROCEDURE_DEVICE = "procedure"
PYRI_TAG = "procedure:pyri"
BLOCKLY_TAG = "procedure:blockly"
NEW_PROCEDURE_DOC = "User defined procedure"
INDEX_FILE = ".pyri-mcp.json"

_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")


class ProcedureError(Exception):
    """A procedure tool can't do what was asked. The message says why, and what to do instead."""


class ConflictError(ProcedureError):
    pass


def check_name(name: str) -> None:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ProcedureError(
            f"Invalid procedure name {name!r}: it must start with a letter, followed by letters, digits and _"
        )


def procedure_kind(tags) -> str:
    if BLOCKLY_TAG in tags:
        return "blockly"
    if PYRI_TAG in tags:
        return "pyri"
    return "unknown"


def check_source(name: str, src: str, path: str = "<procedure>") -> None:
    """The source must parse and define the function the procedure is named after, at the top level."""
    try:
        tree = ast.parse(src, filename=path)
    except SyntaxError as e:
        raise ProcedureError(f"{path}, line {e.lineno}: {e.msg}") from e
    if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name for n in tree.body):
        raise ProcedureError(
            f"{path} must define the function {name}() at the top level: the sandbox runs the function named after "
            "the procedure"
        )


def and_filter(base: dict, user: Optional[dict]) -> dict:
    if user is None or user == {}:
        return base
    if isinstance(user, str):
        try:
            user = json.loads(user)
        except json.JSONDecodeError as e:
            raise ProcedureError(f"filter is not valid JSON: {e}") from e
    if not isinstance(user, dict):
        raise ProcedureError("filter must be a JSON object (a MongoDB-style query)")
    return {"$and": [base, user]}


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Procedures:
    def __init__(self, store: VariableStore, checkout_dir):
        self.store = store
        self.checkout_dir = Path(checkout_dir).absolute()

    # --- The index

    def _index_path(self) -> Path:
        return self.checkout_dir / INDEX_FILE

    def _load_index(self) -> dict:
        try:
            with open(self._index_path(), encoding="utf-8") as f:
                index = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as e:
            raise ProcedureError(f"Could not read the checkout index {self._index_path()}: {e}") from e
        return index.get("procedures", {}) if isinstance(index, dict) else {}

    def _save_index(self, procedures: dict) -> None:
        self.checkout_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._index_path().with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"procedures": procedures}, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self._index_path())

    def path(self, name: str) -> Path:
        return self.checkout_dir / f"{name}.py"

    def _read_file(self, name: str) -> Optional[str]:
        """The file's text, with its line endings as \n (an editor on Windows may save \r\n): procedures are
        stored with \n"""
        try:
            with open(self.path(name), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def _write_file(self, name: str, src: str) -> None:
        self.checkout_dir.mkdir(parents=True, exist_ok=True)
        with open(self.path(name), "w", encoding="utf-8", newline="") as f:
            f.write(src)

    def _local_state(self, name: str, entry: dict) -> dict:
        src = self._read_file(name)
        return {
            "path": str(self.path(name)),
            "file_exists": src is not None,
            "local_changes": src is None or _hash(src) != entry.get("sha256") or bool(entry.get("new")),
        }

    # --- Tools

    def list_procedures(self, filter: Optional[dict] = None) -> List[dict]:
        base = {"device": PROCEDURE_DEVICE, "tags": {"$in": [PYRI_TAG, BLOCKLY_TAG]}}
        infos = self.store.query_variables_info(and_filter(base, filter))
        index = self._load_index()
        ret = []
        for info in sorted(infos, key=lambda i: i.name):
            p = {
                "name": info.name,
                "uid": info.uid,
                "kind": procedure_kind(info.tags),
                "doc": info.doc,
                "tags": list(info.tags),
                "updated_on": info.updated_on,
            }
            if info.name in index:
                p["checkout"] = self._local_state(info.name, index[info.name])
            ret.append(p)
        # New procedures that are checked out but not written yet
        if filter is None or filter == {}:
            listed = {p["name"] for p in ret}
            for name, entry in sorted(index.items()):
                if entry.get("new") and name not in listed:
                    ret.append({"name": name, "kind": "pyri", "new": True, "checkout": self._local_state(name, entry)})
        return ret

    def list_globals(self, filter: Optional[dict] = None) -> List[dict]:
        infos = self.store.query_variables_info(and_filter({"device": "globals"}, filter))
        return [i.to_dict() for i in sorted(infos, key=lambda i: i.name)]

    def read_procedure(self, name: str, overwrite_local: bool = False) -> dict:
        check_name(name)
        index = self._load_index()
        if name in index and not overwrite_local:
            state = self._local_state(name, index[name])
            if state["file_exists"] and state["local_changes"]:
                raise ProcedureError(
                    f"{state['path']} has changes that were not written to PyRI. Call write_procedure to save them, "
                    "or read_procedure with overwrite_local=true to discard them"
                )

        try:
            value, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        except VariableNotFound:
            src = f"def {name}():\n    pass\n"
            self._write_file(name, src)
            index[name] = {"new": True, "updated_on": None, "sha256": _hash(src)}
            self._save_index(index)
            return {
                "name": name,
                "path": str(self.path(name)),
                "new": True,
                "message": f"Procedure {name} doesn't exist yet. A new one was started in the file. Edit it, then "
                "call write_procedure to create it in PyRI.",
            }

        kind = procedure_kind(info.tags)
        if kind == "blockly":
            raise ProcedureError(f"{name} is a Blockly procedure. This version of pyri-mcp can only edit PyRI ones")
        if kind != "pyri" or not isinstance(value, str):
            raise ProcedureError(f"{name} is not a PyRI procedure (tags {info.tags}, datatype {info.datatype})")

        self._write_file(name, value)
        index[name] = {"new": False, "updated_on": info.updated_on, "sha256": _hash(value), "uid": info.uid}
        self._save_index(index)
        return {
            "name": name,
            "uid": info.uid,
            "path": str(self.path(name)),
            "new": False,
            "doc": info.doc,
            "updated_on": info.updated_on,
            "message": "Edit the file, then call write_procedure to save it to PyRI.",
        }

    def write_procedure(self, name: str, force: bool = False) -> dict:
        check_name(name)
        index = self._load_index()
        entry = index.get(name)
        if entry is None:
            raise ProcedureError(f"{name} is not checked out. Call read_procedure first")
        src = self._read_file(name)
        if src is None:
            raise ProcedureError(
                f"{self.path(name)} is missing. Call read_procedure to check {name} out again, or "
                "release_procedure to forget the checkout"
            )
        check_source(name, src, str(self.path(name)))

        try:
            current, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        except VariableNotFound:
            current, info = None, None

        if info is None:
            renamed_to = self._renamed_to(entry)
            if renamed_to is not None and not force:
                raise ConflictError(
                    f"{name} was renamed in PyRI to {renamed_to} since it was checked out. To edit it under its new "
                    f"name, call read_procedure for {renamed_to} (copy your local changes over first) and "
                    f"release_procedure for {name}. Or call write_procedure with force=true to create {name} again, "
                    "as a new procedure"
                )
            if not entry.get("new") and not force:
                raise ConflictError(
                    f"{name} was deleted in PyRI since it was checked out. Call write_procedure with force=true to "
                    "create it again"
                )
            self.store.add_procedure(name, src, [PYRI_TAG], NEW_PROCEDURE_DOC)
            action = "created"
        else:
            kind = procedure_kind(info.tags)
            if kind != "pyri":
                raise ConflictError(f"{name} in PyRI is now a {kind} procedure, not a PyRI one: it can't be replaced")
            if current == src:
                action = "unchanged"
            elif not entry.get("new") and entry.get("uid") and info.uid and info.uid != entry["uid"] and not force:
                raise ConflictError(
                    f"{name} was deleted and created again in PyRI since it was checked out: it is not the procedure "
                    "that was checked out. Call read_procedure with overwrite_local=true to see it, or "
                    "write_procedure with force=true to replace it"
                )
            else:
                if entry.get("new") and not force:
                    raise ConflictError(
                        f"{name} was created in PyRI by someone else (updated on {info.updated_on}) since it was "
                        "checked out. Call read_procedure with overwrite_local=true to see it, or write_procedure "
                        "with force=true to replace it"
                    )
                if not entry.get("new") and info.updated_on != entry.get("updated_on") and not force:
                    raise ConflictError(
                        f"{name} changed in PyRI since it was checked out: it was updated on {info.updated_on}, the "
                        f"checkout is from {entry.get('updated_on')}. To keep both edits, copy the local file, call "
                        "read_procedure with overwrite_local=true, and merge. Or call write_procedure with force=true "
                        "to replace the other edit"
                    )
                self.store.set_procedure(name, src)
                action = "written"

        # Record what is in PyRI now. If someone else wrote in between, keep the old updated_on, so that the next
        # write sees the conflict.
        ret = {"name": name, "path": str(self.path(name)), "result": action}
        try:
            after, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        except VariableNotFound:
            after, info = None, None
        if after == src and info is not None:
            index[name] = {"new": False, "updated_on": info.updated_on, "sha256": _hash(src), "uid": info.uid}
            ret["updated_on"] = info.updated_on
        else:
            index[name] = dict(entry, sha256=_hash(src), new=False)
            ret["warning"] = f"{name} changed again in PyRI right after the write"
        self._save_index(index)
        return ret

    def _renamed_to(self, entry: dict) -> Optional[str]:
        """The procedure's name now, if the checked-out procedure is still in PyRI under another name"""
        uid = entry.get("uid")
        if not uid:
            return None
        try:
            info = self.store.get_variable_info_by_uid(uid)
        except VariableNotFound:
            return None
        return info.name if info.device == PROCEDURE_DEVICE else None

    def release_procedure(self, name: str, discard: bool = False) -> dict:
        check_name(name)
        index = self._load_index()
        entry = index.get(name)
        src = self._read_file(name)
        if entry is None and src is None:
            raise ProcedureError(f"{name} is not checked out")
        if src is not None and not discard:
            if entry is None:
                raise ProcedureError(
                    f"{self.path(name)} isn't in the checkout index, so pyri-mcp can't tell whether it has unsaved "
                    "changes. Call release_procedure with discard=true to delete it"
                )
            if entry.get("new"):
                raise ProcedureError(
                    f"{name} is a new procedure that was never written to PyRI. Call write_procedure to create it, or "
                    "release_procedure with discard=true to drop it"
                )
            if _hash(src) != entry.get("sha256"):
                raise ProcedureError(
                    f"{self.path(name)} has changes that were not written to PyRI. Call write_procedure to save "
                    "them, or release_procedure with discard=true to drop them"
                )
        if src is not None:
            os.remove(self.path(name))
        if entry is not None:
            del index[name]
            self._save_index(index)
        return {"name": name, "released": True}
