"""Global values, tags, bundles, configurations and devices: the parts of PyRI the tools read and change besides
procedures and the main program.

`System` is the interface the tools use. `RRSystem` implements it as a Robot Raconteur client of the variable storage
and devices states services, found through the device manager. The methods are blocking. Tests use a fake.
"""

import json
from typing import List, Optional, Protocol, Tuple

from .store import DeviceManagerConnection, StoreError, VariableInfo, call_rr, datetime_utc_to_iso

GLOBALS_DEVICE = "globals"


class System(Protocol):
    def get_value(self, device: str, name: str, configuration: Optional[str]) -> Tuple[object, VariableInfo]:
        """A variable's value as JSON-compatible data, and its info. With a configuration, that configuration's value
        of a per-configuration variable. Raises VariableNotFound, or StoreError naming the configurations that have a
        value"""
        ...

    def set_simple_value(self, device: str, name: str, value, configuration: Optional[str]) -> None:
        """Set a variable of a simple type (string, bool, numbers and their arrays) from JSON-compatible data"""
        ...

    def variable_configurations(self, device: str, name: str) -> List[str]: ...

    def tag_values(self, filter: dict, category: str) -> dict:
        """{tag name: number of variables} of a category, among the variables the filter selects"""
        ...

    def bundle_members(self, device: str, bundle: str) -> List[dict]:
        """[{name, key}], sorted by key"""
        ...

    def tag_categories(self) -> List[dict]: ...

    def tag_definitions(self, category: str) -> List[dict]: ...

    def update_tags(self, device: str, name: str, remove: List[str], add: List[str]) -> None: ...

    def add_tag_definition(self, category: str, name: str, doc: str, param_type: str) -> None: ...

    def configurations(self) -> List[dict]:
        """[{name, doc, is_current}]"""
        ...

    def set_current_configuration(self, name: str) -> None: ...

    def devices(self) -> List[dict]:
        """[{nickname, device, status, display_flags, tags}] of the active devices"""
        ...

    def device_info(self, nickname: str) -> dict: ...


def plain(v):
    """A Robot Raconteur value as JSON-compatible data"""
    import numpy as np
    from pyri.util.robotraconteur import robotraconteur_data_to_plain

    def safe(x):
        if isinstance(x, dict):
            return {str(k): safe(y) for k, y in x.items()}
        if isinstance(x, (list, tuple)):
            return [safe(y) for y in x]
        if isinstance(x, np.ndarray):
            return safe(x.tolist())
        if isinstance(x, np.generic):
            return safe(x.item())
        if isinstance(x, (bytes, bytearray, memoryview)):
            return list(bytes(x))
        if isinstance(x, float) and x != x:
            return None
        if x is None or isinstance(x, (str, int, float, bool)):
            return x
        return repr(x)

    try:
        return safe(robotraconteur_data_to_plain(v))
    except Exception:
        return safe(v)


def device_status(state) -> str:
    """The status the WebUI shows: the first of ready, error and connected, else disconnected"""
    if state is None:
        return "disconnected"
    if state.ready:
        return "ready"
    if state.error:
        return "error"
    if state.connected:
        return "connected"
    return "disconnected"


class RRSystem:
    def __init__(self, connection: DeviceManagerConnection):
        self.connection = connection

    def _vs(self):
        return self.connection.client("variable_storage", "the PyRI variable storage")

    def _ds(self):
        return self.connection.client("devices_states", "the PyRI devices states service")

    def get_value(self, device, name, configuration):
        from .store import RRVariableStore

        c = self._vs()
        if configuration:
            info = RRVariableStore._info(call_rr(lambda: c.getf_variable_info(device, name)))
            v = call_rr(lambda: c.getf_variable_value_for_configuration(device, name, configuration))
            return plain(v.data), info
        v = call_rr(lambda: c.getf_variable(device, name))
        return plain(v.value.data), RRVariableStore._info(v.info)

    def set_simple_value(self, device, name, value, configuration):
        import RobotRaconteur as RR
        from pyri.util.simple_values import is_simple_datatype, parse_simple_value

        c = self._vs()
        datatype = call_rr(lambda: c.getf_variable_info(device, name)).datatype
        if not is_simple_datatype(datatype):
            raise StoreError(
                f"{name} is a {datatype}: only strings, bools, numbers and their arrays can be set here. Use the "
                "PyRI WebUI, or a procedure, for other types"
            )
        try:
            rr_value = RR.VarValue(parse_simple_value(datatype, value), datatype)
        except ValueError as e:
            raise StoreError(f"Not a valid {datatype}: {e}") from e
        if configuration:
            call_rr(lambda: c.setf_variable_value_for_configuration(device, name, configuration, rr_value))
        else:
            call_rr(lambda: c.setf_variable_value(device, name, rr_value))

    def variable_configurations(self, device, name):
        c = self._vs()
        return list(call_rr(lambda: c.getf_variable_configurations(device, name)) or [])

    def tag_values(self, filter, category):
        c = self._vs()
        return dict(call_rr(lambda: c.query_tag_values(json.dumps(filter), category)) or {})

    def bundle_members(self, device, bundle):
        c = self._vs()
        return [
            {"name": m.name, "key": m.key} for m in (call_rr(lambda: c.getf_bundle_variables(device, bundle)) or [])
        ]

    def tag_categories(self):
        c = self._vs()
        return [
            {
                "category": t.category,
                "doc": t.doc,
                "cardinality": t.cardinality,
                "open_names": bool(t.open_names),
                "bundle_attribute": bool(t.bundle_attribute),
                "param_type": t.param_type,
                "source": t.source,
            }
            for t in (call_rr(c.getf_tag_categories) or [])
        ]

    def tag_definitions(self, category):
        c = self._vs()
        return [
            {"category": t.category, "name": t.name, "doc": t.doc, "param_type": t.param_type, "source": t.source}
            for t in (call_rr(lambda: c.getf_tag_definitions(category)) or [])
        ]

    def update_tags(self, device, name, remove, add):
        c = self._vs()
        call_rr(lambda: c.update_variable_tags(device, name, list(remove), list(add)))

    def add_tag_definition(self, category, name, doc, param_type):
        from RobotRaconteur.Client import RRN

        c = self._vs()
        d = RRN.NewStructure("tech.pyri.variable_storage.TagDefinition", c)
        d.category = category
        d.name = name
        d.doc = doc
        d.color = ""
        d.param_type = param_type
        d.source = "user"
        d.extended = {}
        call_rr(lambda: c.add_tag_definition(d))

    def configurations(self):
        c = self._vs()
        return [
            {
                "name": x.name,
                "doc": x.doc,
                "is_current": bool(x.is_current),
                "created_on": datetime_utc_to_iso(x.created_on),
            }
            for x in (call_rr(c.getf_configurations) or [])
        ]

    def set_current_configuration(self, name):
        c = self._vs()
        call_rr(lambda: c.setf_current_configuration(name))

    def devices(self):
        ds = self._ds()
        states, _ = call_rr(ds.devices_states.PeekInValue)
        vs = self._vs()
        tags = {
            i.name: list(i.tags or [])
            for i in (call_rr(lambda: vs.query_variables_info(json.dumps({"device": "device_manager"}))) or [])
        }
        ret = []
        names = set((states.devices_states or {}).keys()) | set(tags)
        for nickname in sorted(names):
            s = (states.devices_states or {}).get(nickname)
            device = getattr(getattr(s, "device", None), "name", "") or ""
            flags = []
            for t in (getattr(s, "state", None) or []) if s is not None else []:
                flags.extend(t.display_flags or [])
            ret.append(
                {
                    "nickname": nickname,
                    "device": device,
                    "status": device_status(s),
                    "display_flags": flags,
                    "tags": tags.get(nickname, []),
                }
            )
        return ret

    def device_info(self, nickname):
        ds = self._ds()
        ret = {"nickname": nickname}
        info = call_rr(lambda: ds.getf_device_info(nickname))
        ret["device_info"] = plain(info)
        try:
            ret["standard_device_info"] = plain(call_rr(lambda: ds.getf_standard_device_info(nickname)))
        except StoreError as e:
            ret["standard_device_info_error"] = str(e)
        try:
            ret["extended_device_info"] = plain(call_rr(lambda: ds.getf_extended_device_info(nickname)))
        except StoreError as e:
            ret["extended_device_info_error"] = str(e)
        return ret


# A get_global value longer than this, as JSON, is left out: an image would fill the conversation
MAX_VALUE_CHARS = 50000


def _tag_key(tags, bundle):
    from pyri.util import variable_tags as vt

    for t in tags:
        try:
            p = vt.parse_tag(t)
        except vt.TagError:
            continue
        if p.category == "bundle" and p.name == bundle:
            return p.param or ""
    return ""


def _tag_error_hint(e: StoreError) -> str:
    msg = str(e)
    if "VariableTagNotDefined" in msg:
        msg += (
            ". Use list_tags to see the categories and their tags; define_tag defines a new tag in an existing category"
        )
    return msg


class SystemTools:
    """The tools' logic for globals, bundles, tags, configurations and devices. system may be None (only the store's
    listing works then). program_state() returns the program master's state or raises StoreError."""

    def __init__(self, store, system: Optional[System], program_state=None):
        self.store = store
        self.system = system
        self.program_state = program_state

    def _need(self) -> System:
        if self.system is None:
            raise StoreError("pyri-mcp has no connection to the PyRI services for this")
        return self.system

    # --- Globals

    def list_globals(self, filter: Optional[dict], show_quiet: bool) -> List[dict]:
        from pyri.util.device_tags import is_quiet_variable_tags as is_quiet
        from pyri.util.variable_rows import BundleEntry, build_entries

        from .procedures import and_filter

        infos = self.store.query_variables_info(and_filter({"device": GLOBALS_DEVICE}, filter))
        bundle_attributes = set()
        if self.system is not None:
            try:
                bundle_attributes = {c["category"] for c in self.system.tag_categories() if c["bundle_attribute"]}
            except StoreError:
                pass
        ret = []
        for e in build_entries(infos, show_quiet, None, lambda c: c in bundle_attributes):
            if isinstance(e, BundleEntry):
                d = {
                    "kind": "bundle",
                    "name": e.name,
                    "members": [
                        {"name": i.name, "key": _tag_key(i.tags, e.name), "datatype": i.datatype} for i in e.members
                    ],
                    "attributes": e.attribute_tags,
                }
                if e.quiet:
                    d["quiet"] = True
            else:
                d = dict(kind="variable", **e.info.to_dict())
                if is_quiet(e.info.tags):
                    d["quiet"] = True
            ret.append(d)
        return ret

    def _info(self, name: str) -> VariableInfo:
        from .store import VariableNotFound

        infos = self.store.query_variables_info({"device": GLOBALS_DEVICE, "name": name})
        if not infos:
            raise VariableNotFound(f"There is no global variable {name}. list_globals lists them")
        return infos[0]

    def get_global(self, name: str, configuration: Optional[str] = None) -> dict:
        system = self._need()
        value, info = system.get_value(GLOBALS_DEVICE, name, configuration)
        ret = {"name": name, **{k: v for k, v in info.to_dict().items() if k != "name"}}
        if configuration:
            ret["configuration"] = configuration
        text = json.dumps(value)
        if len(text) > MAX_VALUE_CHARS:
            ret["value_omitted"] = f"The value is {len(text)} characters as JSON: too large to return"
        else:
            ret["value"] = value
        if info.per_configuration:
            try:
                ret["configurations_with_value"] = system.variable_configurations(GLOBALS_DEVICE, name)
            except StoreError:
                pass
        return ret

    def set_global(
        self, name: str, value, configuration: Optional[str] = None, expected_updated_on: Optional[str] = None
    ) -> dict:
        system = self._need()
        info = self._info(name)
        if expected_updated_on is not None and info.updated_on != expected_updated_on:
            raise StoreError(
                f"{name} changed since {expected_updated_on}: it was updated on {info.updated_on}. Read it again "
                "with get_global"
            )
        system.set_simple_value(GLOBALS_DEVICE, name, value, configuration)
        after = self._info(name)
        return {"name": name, "datatype": after.datatype, "updated_on": after.updated_on, "set": True}

    # --- Bundles and tags

    def list_bundles(self, device: str = GLOBALS_DEVICE, category: Optional[str] = None) -> List[dict]:
        counts = self._need().tag_values({"device": device}, category or "bundle")
        return [{"name": n, "count": int(c)} for n, c in sorted(counts.items())]

    def get_bundle(self, name: str, device: str = GLOBALS_DEVICE) -> dict:
        members = self._need().bundle_members(device, name)
        infos = {
            i.name: i
            for i in self.store.query_variables_info({"device": device, "name": {"$in": [m["name"] for m in members]}})
        }
        return {
            "name": name,
            "device": device,
            "members": [
                {
                    "name": m["name"],
                    "key": m["key"],
                    "datatype": infos[m["name"]].datatype if m["name"] in infos else None,
                    "tags": list(infos[m["name"]].tags) if m["name"] in infos else [],
                }
                for m in members
            ],
        }

    def list_tags(self, category: Optional[str] = None) -> dict:
        system = self._need()
        categories = system.tag_categories()
        if category is None:
            return {"categories": categories}
        [cat] = [c for c in categories if c["category"] == category] or [None]
        if cat is None:
            raise StoreError(f"There is no tag category {category}. list_tags lists them")
        return {"category": cat, "definitions": system.tag_definitions(category)}

    def update_tags(self, device: str, name: str, add: List[str], remove: List[str]) -> dict:
        try:
            self._need().update_tags(device, name, remove, add)
        except StoreError as e:
            raise StoreError(_tag_error_hint(e)) from e
        info = self.store.query_variables_info({"device": device, "name": name})
        return {"name": name, "device": device, "tags": list(info[0].tags) if info else None}

    def define_tag(self, category: str, name: str, doc: str, param_type: str = "none") -> dict:
        self._need().add_tag_definition(category, name, doc, param_type)
        return {"defined": f"{category}:{name}"}

    # --- Configurations

    def list_configurations(self) -> List[dict]:
        return self._need().configurations()

    def set_current_configuration(self, name: str) -> dict:
        system = self._need()
        warning = None
        if self.program_state is not None:
            try:
                state = self.program_state()
            except StoreError as e:
                warning = f"The program master wasn't reached, so pyri-mcp couldn't check that no program runs: {e}"
            else:
                if state["running"] or state["stepping"]:
                    raise StoreError(
                        "The main program is running: stop it first (stop_program). Switching the configuration "
                        "switches the active devices"
                    )
        system.set_current_configuration(name)
        ret = {"current_configuration": name}
        if warning:
            ret["warning"] = warning
        return ret

    # --- Devices

    def list_devices(self, show_quiet: bool = False) -> List[dict]:
        from pyri.util.device_tags import device_visible, is_quiet_variable_tags

        ret = []
        for d in self._need().devices():
            if not device_visible(d["tags"], d["status"], show_quiet):
                continue
            if is_quiet_variable_tags(d["tags"]):
                d["quiet"] = True
            if not d["device"]:
                # A raw service, added by URL: it has no device identifier
                d["raw_service"] = True
            ret.append(d)
        return ret

    def get_device_info(self, nickname: str) -> dict:
        return self._need().device_info(nickname)
