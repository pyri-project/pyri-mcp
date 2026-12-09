"""The PyRI variable storage, as pyri-mcp uses it.

`VariableStore` is the interface the tools use. `RRVariableStore` implements it as a Robot Raconteur client of the
variable storage service, found through the device manager. The methods are blocking: the server calls them in a
thread. Tests use a fake with the same methods.
"""

import datetime
import threading
from dataclasses import dataclass, field
from typing import List, Optional, Protocol, Tuple


class StoreError(Exception):
    """A variable storage call failed. The message is meant for the user."""


class VariableNotFound(StoreError):
    pass


class ServiceUnavailable(StoreError):
    pass


@dataclass
class VariableInfo:
    device: str
    name: str
    datatype: str
    tags: List[str] = field(default_factory=list)
    doc: str = ""
    updated_on: str = ""
    per_configuration: bool = False
    configuration: str = ""
    # The variable's uid: it stays the same when the variable is renamed or overwritten
    uid: str = ""
    # Where the value came from (such as the camera of an image), and the node that last changed the variable: each
    # {"name", "uuid"}, or None when unknown
    source: Optional[dict] = None
    updated_by: Optional[dict] = None

    def to_dict(self) -> dict:
        d = {
            "name": self.name,
            "uid": self.uid,
            "datatype": self.datatype,
            "doc": self.doc,
            "tags": list(self.tags),
            "per_configuration": self.per_configuration,
            "configuration": self.configuration,
            "updated_on": self.updated_on,
        }
        if self.source:
            d["source"] = dict(self.source)
        if self.updated_by:
            d["updated_by"] = dict(self.updated_by)
        return d


class VariableStore(Protocol):
    def query_variables_info(self, filter: dict) -> List[VariableInfo]: ...

    def get_variable(self, device: str, name: str) -> Tuple[object, VariableInfo]:
        """The value and info, read together. Raises VariableNotFound."""
        ...

    def get_variable_info_by_uid(self, uid: str) -> VariableInfo:
        """The info of the variable with a uid, whatever its name now. Raises VariableNotFound."""
        ...

    def add_procedure(self, name: str, src: str, tags: List[str], doc: str) -> None: ...

    def set_procedure(self, name: str, src: str) -> None: ...


def datetime_utc_to_iso(t) -> str:
    """A com.robotraconteur.datetime.DateTimeUTC (a numpy structured array) as ISO 8601 with nanoseconds, so that two
    different updated_on values never give the same text"""
    if t is None:
        return ""
    if getattr(t, "shape", None):
        t = t[0]
    seconds = int(t["seconds"])
    nanoseconds = int(t["nanoseconds"])
    d = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S") + f".{nanoseconds:09d}Z"


def identifier_to_dict(ident) -> Optional[dict]:
    """A com.robotraconteur.identifier.Identifier as {"name", "uuid"}, or None if it is empty or missing"""
    if ident is None:
        return None
    import uuid

    name = getattr(ident, "name", "") or ""
    u = getattr(ident, "uuid", None)
    uuid_str = ""
    if u is not None:
        b = bytes(bytearray(u[0]["uuid_bytes"] if getattr(u, "shape", None) else u["uuid_bytes"]))
        if any(b):
            uuid_str = str(uuid.UUID(bytes=b))
    if not name and not uuid_str:
        return None
    return {"name": name, "uuid": uuid_str}


def _error_message(e: Exception) -> str:
    return getattr(e, "message", None) or str(e)


class RRVariableStore:
    """The variable storage service, through the PyRI device manager. It connects on first use, so that the MCP server
    starts even while PyRI isn't running, and the subscription reconnects when the services restart."""

    def __init__(
        self,
        device_manager_url: Optional[str] = None,
        device_manager_identifier: Optional[str] = None,
        timeout: float = 10.0,
    ):
        self._device_manager_url = device_manager_url
        self._device_manager_identifier = device_manager_identifier
        self._timeout = timeout
        self._lock = threading.Lock()
        self._device_manager = None

    def _where(self):
        if self._device_manager_url:
            return f"the device manager at {self._device_manager_url}"
        return f"the device manager found by discovery ({self._device_manager_identifier or 'pyri_device_manager'})"

    def _client(self):
        from RobotRaconteur.Client import RRN  # noqa: F401 (sets up the client node and its transports)
        from pyri.device_manager_client import DeviceManagerClient

        with self._lock:
            if self._device_manager is None:
                self._device_manager = DeviceManagerClient(
                    device_manager_url=self._device_manager_url,
                    device_manager_identifier=self._device_manager_identifier,
                    autoconnect=False,
                )
            dm = self._device_manager
        try:
            dm.refresh_devices(self._timeout)
            dm.connect_device("variable_storage")
            return dm.get_device_client("variable_storage", self._timeout)
        except Exception as e:
            raise ServiceUnavailable(
                f"Could not connect to the PyRI variable storage through {self._where()}. Is PyRI running? "
                f"({_error_message(e)})"
            ) from e

    def _call(self, fn):
        import RobotRaconteur as RR

        try:
            return fn()
        except RR.RobotRaconteurException as e:
            errorname = getattr(e, "errorname", "") or ""
            if errorname.endswith("VariableNotFound"):
                raise VariableNotFound(_error_message(e)) from e
            raise StoreError(f"{errorname}: {_error_message(e)}" if errorname else _error_message(e)) from e

    @staticmethod
    def _info(info) -> VariableInfo:
        return VariableInfo(
            device=info.device,
            name=info.name,
            datatype=info.datatype,
            tags=list(info.tags or []),
            doc=info.doc or "",
            updated_on=datetime_utc_to_iso(info.updated_on),
            per_configuration=bool(info.per_configuration),
            configuration=info.configuration or "",
            uid=getattr(info, "uid", "") or "",
            source=identifier_to_dict(getattr(getattr(info, "source_info", None), "source", None)),
            updated_by=identifier_to_dict(getattr(info, "updated_by", None)),
        )

    def query_variables_info(self, filter: dict) -> List[VariableInfo]:
        import json

        c = self._client()
        infos = self._call(lambda: c.query_variables_info(json.dumps(filter)))
        return [self._info(i) for i in (infos or [])]

    def get_variable(self, device: str, name: str):
        c = self._client()
        v = self._call(lambda: c.getf_variable(device, name))
        return v.value.data, self._info(v.info)

    def get_variable_info_by_uid(self, uid: str) -> VariableInfo:
        c = self._client()
        return self._info(self._call(lambda: c.getf_variable_info_by_uid(uid)))

    def add_procedure(self, name: str, src: str, tags: List[str], doc: str) -> None:
        import RobotRaconteur as RR
        from RobotRaconteur.Client import RRN
        from pyri.util.variable_storage import new_variable_definition

        c = self._client()
        d = new_variable_definition(
            RRN, c, "procedure", name, "string", RR.VarValue(src, "string"), tags, persistence="const", doc=doc
        )
        self._call(lambda: c.add_variable3(d, False))

    def set_procedure(self, name: str, src: str) -> None:
        import RobotRaconteur as RR

        c = self._client()
        self._call(lambda: c.setf_variable_value("procedure", name, RR.VarValue(src, "string")))
