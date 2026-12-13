"""The sandbox functions that procedures can call: from the PyRI sandbox (the plugins and the user modules), or from
the PyRI plugins installed here when the sandbox can't be reached."""

import inspect
import threading
from typing import Dict, Iterable, List, Optional

_lock = threading.Lock()
_functions: Optional[Dict[str, dict]] = None


def _entry(name: str, signature: str, doc: str, physical: bool = False) -> dict:
    ret = {
        "name": name,
        "signature": signature,
        "summary": doc.strip().split("\n\n")[0].replace("\n", " "),
        "doc": doc,
    }
    if physical:
        # Marked @physical_action: it moves hardware
        ret["physical"] = True
    return ret


def _describe(name, fn) -> dict:
    try:
        sig = str(inspect.signature(fn))
    except (TypeError, ValueError):
        sig = "(...)"
    from pyri.sandbox_context import is_physical_action

    return _entry(name, f"{name}{sig}", inspect.getdoc(fn) or "", is_physical_action(fn))


def local_functions() -> Dict[str, dict]:
    """The functions of the PyRI plugins installed where pyri-mcp runs"""
    global _functions
    with _lock:
        if _functions is None:
            from pyri.plugins.sandbox_functions import get_all_plugin_sandbox_functions

            _functions = {n: _describe(n, f) for n, f in sorted(get_all_plugin_sandbox_functions().items())}
        return _functions


def from_sandbox(functions: Iterable[dict]) -> Dict[str, dict]:
    """The sandbox's getf_sandbox_functions() entries ({name, full_signature, docstring, physical})"""
    ret = {}
    for f in functions:
        name = f.get("name", "")
        ret[name] = _entry(
            name, f.get("full_signature") or f"{name}(...)", f.get("docstring") or "", bool(f.get("physical"))
        )
    return dict(sorted(ret.items()))


def list_sandbox_functions(
    query: Optional[str] = None, full: bool = False, functions: Optional[Dict[str, dict]] = None
) -> List[dict]:
    words = (query or "").lower().split()
    ret = []
    for d in (local_functions() if functions is None else functions).values():
        text = (d["name"] + " " + d["doc"]).lower()
        if all(w in text for w in words):
            ret.append(d if full else {k: d[k] for k in ("name", "signature", "summary", "physical") if k in d})
    return ret
