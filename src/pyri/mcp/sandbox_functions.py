"""The sandbox functions that procedures can call, from the PyRI plugins installed here."""

import inspect
import threading
from typing import Dict, List, Optional

_lock = threading.Lock()
_functions: Optional[Dict[str, dict]] = None


def _describe(name, fn) -> dict:
    try:
        sig = str(inspect.signature(fn))
    except (TypeError, ValueError):
        sig = "(...)"
    doc = inspect.getdoc(fn) or ""
    return {
        "name": name,
        "signature": f"{name}{sig}",
        "summary": doc.strip().split("\n\n")[0].replace("\n", " "),
        "doc": doc,
    }


def all_functions() -> Dict[str, dict]:
    global _functions
    with _lock:
        if _functions is None:
            from pyri.plugins.sandbox_functions import get_all_plugin_sandbox_functions

            _functions = {n: _describe(n, f) for n, f in sorted(get_all_plugin_sandbox_functions().items())}
        return _functions


def list_sandbox_functions(query: Optional[str] = None, full: bool = False) -> List[dict]:
    words = (query or "").lower().split()
    ret = []
    for d in all_functions().values():
        text = (d["name"] + " " + d["doc"]).lower()
        if all(w in text for w in words):
            ret.append(d if full else {k: d[k] for k in ("name", "signature", "summary")})
    return ret
