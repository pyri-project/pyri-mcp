"""Procedures and user modules checked out to files: the logic behind the tools.

A checkout is a file and an entry in the index `<checkout_dir>/.pyri-mcp.json`, which keeps the variable's updated_on
when it was read or last written, a hash of the text it had then, and the variable's uid, which tells a rename or a
re-created variable from the one checked out. The index survives a restart of the server. Procedures are checked out
to `<checkout_dir>/<name>.py` (index section "procedures"), user modules to `<checkout_dir>/user_modules/<name>.py`
(section "user_modules").

The methods are blocking and not thread-safe: the server calls them one at a time.
"""

import ast
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Callable, List, Optional

from .store import StoreError, VariableNotFound, VariableStore

PROCEDURE_DEVICE = "procedure"
PYRI_TAG = "procedure:pyri"
BLOCKLY_TAG = "procedure:blockly"
NEW_PROCEDURE_DOC = "User defined procedure"
USER_MODULE_DEVICE = "user_module"
USER_MODULE_TAG = "user_module:python"
NEW_USER_MODULE_DOC = "User module"
USER_MODULES_SUBDIR = "user_modules"
INDEX_FILE = ".pyri-mcp.json"

_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_MODULE_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
_MODULE_PROCEDURE_RE = re.compile(r"[a-z][a-z0-9_]*\.[a-zA-Z][a-zA-Z0-9_]*")


class ProcedureError(Exception):
    """A tool can't do what was asked. The message says why, and what to do instead."""


class ConflictError(ProcedureError):
    pass


def check_name(name: str) -> None:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ProcedureError(
            f"Invalid procedure name {name!r}: it must start with a letter, followed by letters, digits and _"
        )


def check_module_name(name: str) -> None:
    if not isinstance(name, str) or not _MODULE_NAME_RE.fullmatch(name) or name.endswith("_"):
        raise ProcedureError(
            f"Invalid user module name {name!r}: it must start with a lowercase letter, followed by lowercase "
            "letters, digits and _, and not end with _"
        )


def procedure_kind(tags) -> str:
    if BLOCKLY_TAG in tags:
        return "blockly"
    if PYRI_TAG in tags:
        return "pyri"
    return "unknown"


def _parse(src: str, path: str):
    try:
        return ast.parse(src, filename=path)
    except SyntaxError as e:
        raise ProcedureError(f"{path}, line {e.lineno}: {e.msg}") from e


def check_source(name: str, src: str, path: str = "<procedure>") -> None:
    """The source must parse and define the function the procedure is named after, at the top level."""
    tree = _parse(src, path)
    if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name for n in tree.body):
        raise ProcedureError(
            f"{path} must define the function {name}() at the top level: the sandbox runs the function named after "
            "the procedure"
        )


def check_module_source(name: str, src: str, path: str = "<user module>") -> None:
    """A user module must parse. Whether it loads is told by the sandbox's diagnostics, after it is written."""
    _parse(src, path)


def new_module_source(doc: str) -> str:
    doc = doc.replace('"""', "'''")
    return f'"""{doc}"""\n\nfrom pyri.user_module import procedure, sandbox_function\n'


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


class _Index:
    """The checkout index file: a section of entries for each kind of checkout"""

    def __init__(self, path: Path):
        self.path = path

    def _load_all(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                index = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as e:
            raise ProcedureError(f"Could not read the checkout index {self.path}: {e}") from e
        return index if isinstance(index, dict) else {}

    def load(self, section: str) -> dict:
        entries = self._load_all().get(section, {})
        return entries if isinstance(entries, dict) else {}

    def save(self, section: str, entries: dict) -> None:
        index = self._load_all()
        index[section] = entries
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self.path)


class _Checkouts:
    """Checkouts of one kind of string variable (procedures or user modules) to files"""

    noun = ""
    device = ""
    tag = ""
    section = ""
    new_doc = ""
    read_tool = write_tool = release_tool = ""

    def __init__(self, store: VariableStore, checkout_dir: Path, index: _Index):
        self.store = store
        self.checkout_dir = checkout_dir
        self.index = index

    # --- Kind-specific

    def check_name(self, name: str) -> None:
        raise NotImplementedError

    def check_source(self, name: str, src: str, path: str) -> None:
        raise NotImplementedError

    def check_editable(self, name: str, value, info) -> None:
        """Raise if the variable in PyRI isn't one these tools edit"""
        if self.tag not in info.tags or not isinstance(value, str):
            raise ConflictError(f"{name} in PyRI is not a {self.noun} pyri-mcp can edit (tags {info.tags})")

    # --- The stored value. Procedures and user modules are strings; other kinds (the main program) override these

    suffix = ".py"

    def get_value(self, name: str):
        """(value, info) of the variable. Raises VariableNotFound"""
        return self.store.get_variable(self.device, name)

    def same_value(self, value, src: str) -> bool:
        """True if the stored value is what the file's text gives"""
        return value == src

    def add_value(self, name: str, src: str) -> None:
        self.store.add_string_variable(self.device, name, src, [self.tag], self.new_doc)

    def set_value(self, name: str, src: str, current) -> None:
        self.store.set_string_variable(self.device, name, src)

    # --- Files

    def path(self, name: str) -> Path:
        return self.checkout_dir / f"{name}{self.suffix}"

    def read_file(self, name: str) -> Optional[str]:
        """The file's text, with its line endings as \n (an editor on Windows may save \r\n): sources are stored
        with \n"""
        try:
            with open(self.path(name), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def write_file(self, name: str, src: str) -> None:
        self.checkout_dir.mkdir(parents=True, exist_ok=True)
        with open(self.path(name), "w", encoding="utf-8", newline="") as f:
            f.write(src)

    def local_state(self, name: str, entry: dict) -> dict:
        src = self.read_file(name)
        return {
            "path": str(self.path(name)),
            "file_exists": src is not None,
            "local_changes": src is None or _hash(src) != entry.get("sha256") or bool(entry.get("new")),
        }

    def has_unsaved_changes(self, name: str, entry: Optional[dict]) -> bool:
        src = self.read_file(name)
        if src is None:
            return False
        return entry is None or bool(entry.get("new")) or _hash(src) != entry.get("sha256")

    # --- Operations

    def check_out(self, name: str, value: str, info, index: dict) -> dict:
        self.write_file(name, value)
        index[name] = {"new": False, "updated_on": info.updated_on, "sha256": _hash(value), "uid": info.uid}
        self.index.save(self.section, index)
        return {
            "name": name,
            "uid": info.uid,
            "path": str(self.path(name)),
            "new": False,
            "doc": info.doc,
            "updated_on": info.updated_on,
            "message": f"Edit the file, then call {self.write_tool} to save it to PyRI.",
        }

    def refuse_local_changes(self, name: str, index: dict, overwrite_local: bool) -> None:
        if name in index and not overwrite_local:
            state = self.local_state(name, index[name])
            if state["file_exists"] and state["local_changes"]:
                raise ProcedureError(
                    f"{state['path']} has changes that were not written to PyRI. Call {self.write_tool} to save them, "
                    f"or {self.read_tool} with overwrite_local=true to discard them"
                )

    def write(self, name: str, force: bool = False) -> dict:
        self.check_name(name)
        index = self.index.load(self.section)
        entry = index.get(name)
        if entry is None:
            raise ProcedureError(f"{name} is not checked out. Call {self.read_tool} first")
        src = self.read_file(name)
        if src is None:
            raise ProcedureError(
                f"{self.path(name)} is missing. Call {self.read_tool} to check {name} out again, or "
                f"{self.release_tool} to forget the checkout"
            )
        self.check_source(name, src, str(self.path(name)))

        try:
            current, info = self.get_value(name)
        except VariableNotFound:
            current, info = None, None

        n = self.noun
        if info is None:
            renamed_to = self._renamed_to(entry)
            if renamed_to is not None and not force:
                raise ConflictError(
                    f"{name} was renamed in PyRI to {renamed_to} since it was checked out. To edit it under its new "
                    f"name, call {self.read_tool} for {renamed_to} (copy your local changes over first) and "
                    f"{self.release_tool} for {name}. Or call {self.write_tool} with force=true to create {name} "
                    f"again, as a new {n}"
                )
            if not entry.get("new") and not force:
                raise ConflictError(
                    f"{name} was deleted in PyRI since it was checked out. Call {self.write_tool} with force=true to "
                    "create it again"
                )
            self.add_value(name, src)
            action = "created"
        else:
            self.check_editable(name, current, info)
            if self.same_value(current, src):
                action = "unchanged"
            elif not entry.get("new") and entry.get("uid") and info.uid and info.uid != entry["uid"] and not force:
                raise ConflictError(
                    f"{name} was deleted and created again in PyRI since it was checked out: it is not the {n} "
                    f"that was checked out. Call {self.read_tool} with overwrite_local=true to see it, or "
                    f"{self.write_tool} with force=true to replace it"
                )
            else:
                if entry.get("new") and not force:
                    raise ConflictError(
                        f"{name} was created in PyRI by someone else (updated on {info.updated_on}) since it was "
                        f"checked out. Call {self.read_tool} with overwrite_local=true to see it, or "
                        f"{self.write_tool} with force=true to replace it"
                    )
                if not entry.get("new") and info.updated_on != entry.get("updated_on") and not force:
                    raise ConflictError(
                        f"{name} changed in PyRI since it was checked out: it was updated on {info.updated_on}, the "
                        f"checkout is from {entry.get('updated_on')}. To keep both edits, copy the local file, call "
                        f"{self.read_tool} with overwrite_local=true, and merge. Or call {self.write_tool} with "
                        "force=true to replace the other edit"
                    )
                self.set_value(name, src, current)
                action = "written"

        # Record what is in PyRI now. If someone else wrote in between, keep the old updated_on, so that the next
        # write sees the conflict.
        ret = {"name": name, "path": str(self.path(name)), "result": action}
        self._record(name, src, entry, index, ret)
        self.index.save(self.section, index)
        return ret

    def _record(self, name: str, src: str, entry: dict, index: dict, ret: Optional[dict] = None) -> None:
        """Make the checkout's entry follow what is in PyRI, if it is the file's text"""
        try:
            after, info = self.get_value(name)
        except VariableNotFound:
            after, info = None, None
        if info is not None and self.same_value(after, src):
            index[name] = {"new": False, "updated_on": info.updated_on, "sha256": _hash(src), "uid": info.uid}
            if ret is not None:
                ret["updated_on"] = info.updated_on
        else:
            index[name] = dict(entry, sha256=_hash(src), new=False)
            if ret is not None:
                ret["warning"] = f"{name} changed again in PyRI right after the write"

    def _renamed_to(self, entry: dict) -> Optional[str]:
        """The variable's name now, if the checked-out one is still in PyRI under another name"""
        uid = entry.get("uid")
        if not uid:
            return None
        try:
            info = self.store.get_variable_info_by_uid(uid)
        except VariableNotFound:
            return None
        return info.name if info.device == self.device else None

    def release(self, name: str, discard: bool = False) -> dict:
        self.check_name(name)
        index = self.index.load(self.section)
        entry = index.get(name)
        src = self.read_file(name)
        if entry is None and src is None:
            raise ProcedureError(f"{name} is not checked out")
        if src is not None and not discard:
            if entry is None:
                raise ProcedureError(
                    f"{self.path(name)} isn't in the checkout index, so pyri-mcp can't tell whether it has unsaved "
                    f"changes. Call {self.release_tool} with discard=true to delete it"
                )
            if entry.get("new"):
                raise ProcedureError(
                    f"{name} is a new {self.noun} that was never written to PyRI. Call {self.write_tool} to create "
                    f"it, or {self.release_tool} with discard=true to drop it"
                )
            if _hash(src) != entry.get("sha256"):
                raise ProcedureError(
                    f"{self.path(name)} has changes that were not written to PyRI. Call {self.write_tool} to save "
                    f"them, or {self.release_tool} with discard=true to drop them"
                )
        self._forget(name, index)
        return {"name": name, "released": True}

    def _forget(self, name: str, index: dict) -> None:
        if self.read_file(name) is not None:
            os.remove(self.path(name))
        if name in index:
            del index[name]
            self.index.save(self.section, index)


class ProcedureCheckouts(_Checkouts):
    noun = "procedure"
    device = PROCEDURE_DEVICE
    tag = PYRI_TAG
    section = "procedures"
    new_doc = NEW_PROCEDURE_DOC
    read_tool, write_tool, release_tool = "read_procedure", "write_procedure", "release_procedure"

    def check_name(self, name):
        check_name(name)

    def check_source(self, name, src, path):
        check_source(name, src, path)

    def check_editable(self, name, value, info):
        kind = procedure_kind(info.tags)
        if kind != "pyri":
            raise ConflictError(f"{name} in PyRI is now a {kind} procedure, not a PyRI one: it can't be replaced")

    def read(self, name: str, overwrite_local: bool = False) -> dict:
        check_name(name)
        index = self.index.load(self.section)
        self.refuse_local_changes(name, index, overwrite_local)

        try:
            value, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        except VariableNotFound:
            src = f"def {name}():\n    pass\n"
            self.write_file(name, src)
            index[name] = {"new": True, "updated_on": None, "sha256": _hash(src)}
            self.index.save(self.section, index)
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
        return self.check_out(name, value, info, index)


class ModuleCheckouts(_Checkouts):
    noun = "user module"
    device = USER_MODULE_DEVICE
    tag = USER_MODULE_TAG
    section = "user_modules"
    new_doc = NEW_USER_MODULE_DOC
    read_tool, write_tool, release_tool = "read_user_module", "write_user_module", "release_user_module"

    def check_name(self, name):
        check_module_name(name)

    def check_source(self, name, src, path):
        check_module_source(name, src, path)

    def check_editable(self, name, value, info):
        if USER_MODULE_TAG not in info.tags or not isinstance(value, str):
            raise ConflictError(f"{name} in PyRI is not a Python user module (tags {info.tags}): it can't be replaced")

    def read(self, name: str, overwrite_local: bool = False) -> dict:
        check_module_name(name)
        index = self.index.load(self.section)
        self.refuse_local_changes(name, index, overwrite_local)
        try:
            value, info = self.store.get_variable(USER_MODULE_DEVICE, name)
        except VariableNotFound:
            raise ProcedureError(
                f"User module {name} doesn't exist. Call create_user_module to create it, or list_user_modules to "
                "see the modules"
            ) from None
        self.check_editable(name, value, info)
        return self.check_out(name, value, info, index)

    def create(self, name: str, doc: Optional[str] = None) -> dict:
        check_module_name(name)
        index = self.index.load(self.section)
        if self.has_unsaved_changes(name, index.get(name)):
            raise ProcedureError(
                f"{self.path(name)} exists and has changes that were not written to PyRI. Release it first "
                "(release_user_module with discard=true)"
            )
        try:
            self.store.get_variable(USER_MODULE_DEVICE, name)
        except VariableNotFound:
            pass
        else:
            raise ProcedureError(f"User module {name} already exists. Call read_user_module to edit it")
        doc = doc or NEW_USER_MODULE_DOC
        self.store.add_string_variable(USER_MODULE_DEVICE, name, new_module_source(doc), [USER_MODULE_TAG], doc)
        value, info = self.store.get_variable(USER_MODULE_DEVICE, name)
        ret = self.check_out(name, value, info, index)
        ret["message"] = (
            f"User module {name} was created in PyRI and checked out. Edit the file, then call write_user_module to "
            "save it."
        )
        return ret

    def rename(self, name: str, new_name: str) -> dict:
        check_module_name(name)
        check_module_name(new_name)
        if name == new_name:
            raise ProcedureError("The new name is the same as the old one")
        index = self.index.load(self.section)
        if new_name in index or self.read_file(new_name) is not None:
            raise ProcedureError(
                f"{new_name} is checked out ({self.path(new_name)}). Release it first (release_user_module)"
            )
        try:
            self.store.get_variable(USER_MODULE_DEVICE, new_name)
        except VariableNotFound:
            pass
        else:
            raise ProcedureError(f"User module {new_name} already exists")
        self.store.get_variable(USER_MODULE_DEVICE, name)  # VariableNotFound if it doesn't exist
        self.store.rename_variable(USER_MODULE_DEVICE, name, new_name)

        ret = {"name": new_name, "old_name": name, "renamed": True}
        entry = index.pop(name, None)
        src = self.read_file(name)
        if src is not None:
            os.replace(self.path(name), self.path(new_name))
            ret["path"] = str(self.path(new_name))
        if entry is not None:
            unsaved = src is not None and (_hash(src) != entry.get("sha256") or entry.get("new"))
            if src is not None and not unsaved:
                # The rename changed updated_on: follow it, if PyRI still has what was checked out
                self._record(new_name, src, entry, index)
            else:
                index[new_name] = entry
            self.index.save(self.section, index)
        return ret

    def delete(self, name: str, discard: bool = False) -> dict:
        check_module_name(name)
        index = self.index.load(self.section)
        entry = index.get(name)
        if self.has_unsaved_changes(name, entry) and not discard:
            raise ProcedureError(
                f"{self.path(name)} has changes that were not written to PyRI. Call delete_user_module with "
                "discard=true to delete the module and drop them"
            )
        self.store.delete_variable(USER_MODULE_DEVICE, name)
        self._forget(name, index)
        return {"name": name, "deleted": True}


class Procedures:
    """The tools' logic: procedures, user modules and globals. sandbox (optional) gives the module procedures and the
    user modules' diagnostics."""

    def __init__(self, store: VariableStore, checkout_dir, sandbox=None):
        self.store = store
        self.sandbox = sandbox
        self.checkout_dir = Path(checkout_dir).absolute()
        index = _Index(self.checkout_dir / INDEX_FILE)
        self.procedures = ProcedureCheckouts(store, self.checkout_dir, index)
        self.modules = ModuleCheckouts(store, self.checkout_dir / USER_MODULES_SUBDIR, index)
        from .blockly import BlocklyCheckouts

        self.blockly = BlocklyCheckouts(store, self.checkout_dir, index)

    def _checkouts_of(self, name: str):
        """The checkouts (PyRI or Blockly) that have a procedure checked out, or None"""
        for c in (self.procedures, self.blockly):
            if name in c.index.load(c.section) or c.read_file(name) is not None:
                return c
        return None

    def path(self, name: str) -> Path:
        return self.procedures.path(name)

    # --- The sandbox

    def _sandbox_procedures(self) -> Optional[List[dict]]:
        if self.sandbox is None:
            return None
        try:
            return self.sandbox.procedures()
        except (StoreError, ValueError):
            return None

    def diagnostics(self, keep: Callable[[dict], bool] = lambda d: True) -> dict:
        """{"diagnostics": [...]} from the sandbox, or {"diagnostics_unavailable": why}"""
        if self.sandbox is None:
            return {"diagnostics_unavailable": "pyri-mcp has no connection to the PyRI sandbox"}
        try:
            return {"diagnostics": [d for d in self.sandbox.user_module_diagnostics() if keep(d)]}
        except (StoreError, ValueError) as e:
            return {"diagnostics_unavailable": f"Could not get the diagnostics from the PyRI sandbox: {e}"}

    # --- Procedures

    def list_procedures(self, filter: Optional[dict] = None) -> List[dict]:
        base = {"device": PROCEDURE_DEVICE, "tags": {"$in": [PYRI_TAG, BLOCKLY_TAG]}}
        infos = self.store.query_variables_info(and_filter(base, filter))
        index = self.procedures.index.load(self.procedures.section)
        blockly_index = self.blockly.index.load(self.blockly.section)
        sandbox_procs = self._sandbox_procedures()
        by_name = {p.get("name"): p for p in sandbox_procs or []}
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
            sp = by_name.get(info.name)
            if sp is not None and sp.get("kind") != "module":
                p["parameters"] = sp.get("parameters", [])
                if sp.get("error"):
                    p["error"] = sp["error"]
            if info.name in index:
                p["checkout"] = self.procedures.local_state(info.name, index[info.name])
            elif info.name in blockly_index:
                p["checkout"] = self.blockly.local_state(info.name, blockly_index[info.name])
            ret.append(p)
        if filter is None or filter == {}:
            # New procedures that are checked out but not written yet
            listed = {p["name"] for p in ret}
            for c, idx, kind in ((self.procedures, index, "pyri"), (self.blockly, blockly_index, "blockly")):
                for name, entry in sorted(idx.items()):
                    if entry.get("new") and name not in listed:
                        ret.append({"name": name, "kind": kind, "new": True, "checkout": c.local_state(name, entry)})
            # The user modules' procedures: edited as their module
            for sp in sandbox_procs or []:
                if sp.get("kind") == "module":
                    ret.append(
                        {
                            "name": sp["name"],
                            "kind": "module",
                            "module": sp.get("module"),
                            "doc": sp.get("doc", ""),
                            "parameters": sp.get("parameters", []),
                            "read_only": True,
                        }
                    )
        return ret

    def known_procedure_names(self) -> Optional[set]:
        """The names a program step can run: the stored procedures, and the user module procedures when the sandbox is
        reachable"""
        infos = self.store.query_variables_info({"device": PROCEDURE_DEVICE})
        names = {i.name for i in infos}
        for sp in self._sandbox_procedures() or []:
            names.add(sp.get("name"))
        return names

    def read_procedure(self, name: str, overwrite_local: bool = False, kind: Optional[str] = None) -> dict:
        if isinstance(name, str) and _MODULE_PROCEDURE_RE.fullmatch(name):
            raise ProcedureError(
                f"{name} is a user module procedure: edit its module with read_user_module({name.split('.')[0]!r})"
            )
        check_name(name)
        if kind not in (None, "pyri", "blockly"):
            raise ProcedureError(f'kind is "pyri" or "blockly", not {kind!r}')
        try:
            value, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        except VariableNotFound:
            value, info = None, None
        if info is not None:
            stored_kind = procedure_kind(info.tags)
            if kind is not None and kind != stored_kind:
                raise ProcedureError(f"{name} is a {stored_kind} procedure, not a {kind} one")
            kind = stored_kind
        kind = kind or "pyri"
        c = self.blockly if kind == "blockly" else self.procedures
        other = self.procedures if c is self.blockly else self.blockly
        if other.read_file(name) is not None or name in other.index.load(other.section):
            raise ProcedureError(
                f"{name} is checked out as a {'Blockly' if other is self.blockly else 'PyRI'} procedure "
                f"({other.path(name)}). Release it first (release_procedure)"
            )
        if c is self.blockly:
            return self.blockly.read(name, overwrite_local, value, info)
        return self.procedures.read(name, overwrite_local)

    def write_procedure(self, name: str, force: bool = False) -> dict:
        check_name(name)
        warnings = []
        if self._checkouts_of(name) is self.blockly:
            from .blockly import check_with_sandbox, parse_file

            src = self.blockly.read_file(name)
            if src is not None and name in self.blockly.index.load(self.blockly.section):
                path = str(self.blockly.path(name))
                parse_file(name, src, path)
                try:
                    stored, _ = self.store.get_variable(PROCEDURE_DEVICE, name)
                except VariableNotFound:
                    stored = None
                warnings = check_with_sandbox(
                    self.sandbox, name, src, stored if isinstance(stored, str) else None, path
                )
            ret = self.blockly.write(name, force)
            ret["kind"] = "blockly"
        else:
            ret = self.procedures.write(name, force)
        if warnings:
            ret["warnings"] = warnings
        ret.update(self.diagnostics(lambda d: f'"{name}"' in d["text"]))
        return ret

    def release_procedure(self, name: str, discard: bool = False) -> dict:
        c = self._checkouts_of(name)
        if c is self.blockly:
            return self.blockly.release(name, discard)
        return self.procedures.release(name, discard)

    def blockly_python(self, name: str, from_checkout: bool = False) -> dict:
        from .blockly import compile_python

        if self.sandbox is None:
            raise ProcedureError("pyri-mcp has no connection to the PyRI sandbox, which compiles Blockly")
        check_name(name)
        if from_checkout:
            from pyri.util.blockly_tree import BlocklyTreeError, from_tree, load_tree

            src = self.blockly.read_file(name)
            if src is None:
                raise ProcedureError(f"{name} is not checked out as a Blockly procedure")
            try:
                doc = json.dumps(from_tree(load_tree(src, str(self.blockly.path(name)))))
            except BlocklyTreeError as e:
                raise ProcedureError(str(e)) from e
        else:
            value, info = self.store.get_variable(PROCEDURE_DEVICE, name)
            if procedure_kind(info.tags) != "blockly":
                raise ProcedureError(f"{name} is not a Blockly procedure")
            doc = value
        ret = compile_python(self.sandbox, doc)
        ret["name"] = name
        return ret

    def blockly_block_catalog(self, query=None, category=None, full=False) -> List[dict]:
        from .blockly import catalog_entries

        if self.sandbox is None:
            raise ProcedureError("pyri-mcp has no connection to the PyRI sandbox, which has the Blockly blocks")
        return catalog_entries(self.sandbox.blockly_block_catalog(), query, category, full)

    def delete_procedure(self, name: str, discard: bool = False) -> dict:
        check_name(name)
        c = self._checkouts_of(name) or self.procedures
        index = c.index.load(c.section)
        if c.has_unsaved_changes(name, index.get(name)) and not discard:
            raise ProcedureError(
                f"{c.path(name)} has changes that were not written to PyRI. Call delete_procedure with discard=true "
                "to delete the procedure and drop them"
            )
        _, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        if procedure_kind(info.tags) == "unknown":
            raise ProcedureError(f"{name} is not a procedure (tags {info.tags})")
        self.store.delete_variable(PROCEDURE_DEVICE, name)
        if name in index or c.read_file(name) is not None:
            c._forget(name, index)
        return {"name": name, "deleted": True}

    def copy_procedure(self, name: str, new_name: str) -> dict:
        from pyri.util.procedures import rename_procedure_function

        check_name(name)
        check_name(new_name)
        value, info = self.store.get_variable(PROCEDURE_DEVICE, name)
        if procedure_kind(info.tags) == "unknown" or not isinstance(value, str):
            raise ProcedureError(f"{name} is not a procedure (tags {info.tags})")
        try:
            self.store.get_variable(PROCEDURE_DEVICE, new_name)
        except VariableNotFound:
            pass
        else:
            raise ProcedureError(f"Procedure {new_name} already exists")
        c = self._checkouts_of(new_name)
        if c is not None:
            raise ProcedureError(f"{c.path(new_name)} is checked out. Release it first (release_procedure)")
        src = rename_procedure_function(value, list(info.tags), name, new_name)
        self.store.add_string_variable(PROCEDURE_DEVICE, new_name, src, list(info.tags), info.doc)
        return {"name": new_name, "copied_from": name, "kind": procedure_kind(info.tags)}

    # --- User modules

    def list_user_modules(self, filter: Optional[dict] = None) -> List[dict]:
        base = {"device": USER_MODULE_DEVICE, "tags": USER_MODULE_TAG}
        infos = self.store.query_variables_info(and_filter(base, filter))
        index = self.modules.index.load(self.modules.section)
        sandbox_procs = self._sandbox_procedures()
        diagnostics = self.diagnostics().get("diagnostics")
        ret = []
        for info in sorted(infos, key=lambda i: i.name):
            m = {
                "name": info.name,
                "uid": info.uid,
                "doc": info.doc,
                "tags": list(info.tags),
                "updated_on": info.updated_on,
            }
            if sandbox_procs is not None:
                m["procedures"] = [
                    p["name"] for p in sandbox_procs if p.get("kind") == "module" and p.get("module") == info.name
                ]
            if diagnostics is not None:
                m["diagnostics"] = [d for d in diagnostics if d["text"].startswith(f'User module "{info.name}"')]
            if info.name in index:
                m["checkout"] = self.modules.local_state(info.name, index[info.name])
            ret.append(m)
        return ret

    def read_user_module(self, name: str, overwrite_local: bool = False) -> dict:
        return self.modules.read(name, overwrite_local)

    def create_user_module(self, name: str, doc: Optional[str] = None) -> dict:
        ret = self.modules.create(name, doc)
        ret.update(self.diagnostics())
        return ret

    def write_user_module(self, name: str, force: bool = False) -> dict:
        ret = self.modules.write(name, force)
        ret.update(self.diagnostics())
        return ret

    def release_user_module(self, name: str, discard: bool = False) -> dict:
        return self.modules.release(name, discard)

    def rename_user_module(self, name: str, new_name: str) -> dict:
        ret = self.modules.rename(name, new_name)
        ret["message"] = (
            f"Modules that import {name} and procedures that call {name}.<procedure> must be changed to use "
            f"{new_name}: see the diagnostics"
        )
        ret.update(self.diagnostics())
        return ret

    def delete_user_module(self, name: str, discard: bool = False) -> dict:
        ret = self.modules.delete(name, discard)
        ret.update(self.diagnostics())
        return ret
