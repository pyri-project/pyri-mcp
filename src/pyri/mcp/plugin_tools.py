"""Plugin subtools (the pyri.plugins.mcp_tools plugin type): listing them, checking their arguments and running them.

Plugins such as pyri-robotics give subtools, named "<prefix>.<name>". The server lists them with list_plugin_tools and
runs them with plugin_read and plugin_action, instead of adding each one to its tool list."""

import inspect
import re
from typing import Any, Callable, Dict, Iterable, List, Optional

import pydantic

from pyri.plugins.mcp_tools import McpTool, McpToolContext


class SubtoolError(Exception):
    """A subtool that doesn't exist, isn't allowed, or was given bad arguments"""


def json_value(value: Any) -> Any:
    """value as data that can be written as JSON: numpy arrays and numbers become lists and numbers"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        # numpy arrays and numpy scalars
        return json_value(tolist())
    raise TypeError(f"The subtool returned a {type(value).__name__}, which can't be written as JSON")


def _summary(doc: str) -> str:
    return doc.split("\n\n", 1)[0].replace("\n", " ").strip()


class Subtool:
    """A plugin's subtool, with the schema of its arguments"""

    def __init__(self, name: str, tool: McpTool):
        self.name = name
        self.tool = tool
        self.description = inspect.getdoc(tool.function) or ""
        params = list(inspect.signature(tool.function).parameters.values())
        if tool.runs_in == "client":
            # The first argument is the McpToolContext
            if not params:
                raise ValueError(f"Subtool {name} runs in the client, so its first argument must be the context")
            params = params[1:]
        fields = {}
        for p in params:
            if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                raise ValueError(f"Subtool {name}: *args and **kwargs are not allowed ({p.name})")
            annotation = Any if p.annotation is inspect.Parameter.empty else p.annotation
            default = ... if p.default is inspect.Parameter.empty else p.default
            fields[p.name] = (annotation, default)
        self.parameter_names = list(fields)
        self.model = pydantic.create_model(
            re.sub(r"\W", "_", name), __config__=pydantic.ConfigDict(extra="forbid"), **fields
        )
        schema = self.model.model_json_schema()
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            prop.pop("title", None)
        self.input_schema = schema

    @property
    def plugin(self) -> str:
        return self.name.split(".", 1)[0]

    def bind(self, arguments: Optional[dict]) -> Dict[str, Any]:
        """The arguments, checked and converted to the function's types. Raises SubtoolError."""
        try:
            m = self.model.model_validate(arguments or {})
        except pydantic.ValidationError as e:
            errors = "; ".join(
                f"{'.'.join(str(x) for x in err['loc']) or '(arguments)'}: {err['msg']}" for err in e.errors()
            )
            raise SubtoolError(f"Bad arguments for {self.name}: {errors}") from e
        return {k: getattr(m, k) for k in self.parameter_names}

    def entry(self, full: bool = True) -> dict:
        ret = {"name": self.name, "kind": self.tool.kind, "runs_in": self.tool.runs_in}
        if full:
            ret["description"] = self.description
            ret["input_schema"] = self.input_schema
        else:
            ret["summary"] = _summary(self.description)
        return ret


class PluginTools:
    """The installed plugins' subtools, as the server's flags allow them.

    tools: by full name, from get_all_mcp_tools(). context: the McpToolContext given to client subtools.
    allowed_kinds: the kinds the server's flags allow. check_program_stopped(what): raises if the main program is
    running, else returns an optional warning (for run and write subtools)."""

    def __init__(
        self,
        tools: Dict[str, McpTool],
        context: Optional[McpToolContext],
        allowed_kinds: Iterable[str],
        check_program_stopped: Optional[Callable[[str], Optional[str]]] = None,
    ):
        self._context = context
        self._allowed = frozenset(allowed_kinds)
        self._check_program_stopped = check_program_stopped
        self.subtools: Dict[str, Subtool] = {}
        # Subtools that couldn't be loaded, by name: why
        self.errors: Dict[str, str] = {}
        for name, tool in sorted(tools.items()):
            try:
                self.subtools[name] = Subtool(name, tool)
            except Exception as e:
                self.errors[name] = str(e)

    def list(self, plugin: Optional[str] = None, query: Optional[str] = None, full: bool = True) -> List[dict]:
        """The allowed subtools, of one plugin (its prefix) or all, whose name or description has every word of query"""
        words = (query or "").lower().split()
        ret = []
        for s in self.subtools.values():
            if s.tool.kind not in self._allowed:
                continue
            if plugin and s.plugin != plugin:
                continue
            text = f"{s.name} {s.description}".lower()
            if not all(w in text for w in words):
                continue
            ret.append(s.entry(full))
        return ret

    def get(self, name: str, kinds: Iterable[str]) -> Subtool:
        s = self.subtools.get(name)
        if s is None:
            if name in self.errors:
                raise SubtoolError(f"Subtool {name} could not be loaded: {self.errors[name]}")
            known = ", ".join(self.list_names()) or "none are installed"
            raise SubtoolError(f"There is no subtool {name}. Subtools: {known}. See list_plugin_tools.")
        kinds = frozenset(kinds)
        if s.tool.kind not in kinds:
            if kinds == {"read"}:
                raise SubtoolError(f"{name} is a {s.tool.kind} subtool: call it with plugin_action, not plugin_read")
            raise SubtoolError(f"{name} is a read subtool: call it with plugin_read, not plugin_action")
        if s.tool.kind not in self._allowed:
            raise SubtoolError(f"{name} is a {s.tool.kind} subtool, which this server's flags don't allow")
        return s

    def list_names(self) -> List[str]:
        return [s.name for s in self.subtools.values() if s.tool.kind in self._allowed]

    def run_client(self, s: Subtool, arguments: Dict[str, Any]) -> Any:
        """Run a client subtool (in this thread) and return its result as JSON data"""
        if self._context is None:
            raise SubtoolError("pyri-mcp has no connection to PyRI for plugin subtools")
        return json_value(s.tool.function(self._context, **arguments))

    def prepare(self, name: str, arguments: Optional[dict], kinds: Iterable[str]):
        """The subtool, its checked arguments, and a warning (or None), before running it. Raises SubtoolError, or the
        main program's error for run and write subtools."""
        s = self.get(name, kinds)
        args = s.bind(arguments)
        warning = None
        if s.tool.kind in ("run", "write") and self._check_program_stopped is not None:
            warning = self._check_program_stopped(f"{name} is a {s.tool.kind} subtool")
        return s, args, warning


class ConnectionContext(McpToolContext):
    """The McpToolContext of client subtools: the devices through pyri-mcp's device manager connection"""

    def __init__(self, connection):
        self._connection = connection

    @property
    def node(self):
        from RobotRaconteur.Client import RRN

        return RRN

    def device(self, nickname: str, timeout: float = 5) -> Any:
        return self._connection.client(nickname, f'the device "{nickname}"')

    def variable_storage(self) -> Any:
        return self._connection.client("variable_storage", "the PyRI variable storage")
