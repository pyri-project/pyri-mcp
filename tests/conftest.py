import inspect

import pytest

from pyri.client.testing import FakeProgramMaster, FakeRun, FakeSandbox, FakeStore, FakeSystem, example_store
from pyri.mcp.output import OutputBuffer

__all__ = ["FakeProgramMaster", "FakeRun", "FakeSandbox", "FakeStore", "FakeSystem"]


class OutputFakeSandbox(FakeSandbox):
    """The fake sandbox, with the output that pyri-mcp collects for get_output (pyri.mcp.output.OutputSandbox)"""

    def __init__(self, store):
        super().__init__(store)
        self.output = OutputBuffer(lambda: None)

    def start_output(self):
        self._check()
        self.output_started = True

    def get_output(self, since_run, max_entries):
        self._check()
        self.output_started = True
        return self.output.read(since_run, max_entries)


def pytest_collection_modifyitems(items):
    """Run the async tests with anyio (installed with mcp), whether or not pytest-asyncio is installed"""
    for item in items:
        if inspect.iscoroutinefunction(getattr(item, "function", None)):
            item.add_marker(pytest.mark.anyio)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def store():
    return example_store()


@pytest.fixture
def sandbox(store):
    return OutputFakeSandbox(store)


@pytest.fixture
def program_master(store):
    return FakeProgramMaster(store)


@pytest.fixture
def system(store):
    return FakeSystem(store)
