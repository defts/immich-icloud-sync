"""Run `daemon` in a test: driven from another thread, stopped through its trigger."""

import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from immich_icloud_sync.api.sign_in import Begin
from immich_icloud_sync.daemon.runner import Trigger
from immich_icloud_sync.icloud.model import Library
from immich_icloud_sync.state.store import StateStore
from tests.fakes.command import CONFIG, Result, run_command
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import assets_server

BOB = Library("personal", "bob")
KEYS = {"secret-alice": "alice", "secret-bob": "bob"}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def finished(tmp_path: Path) -> int:
    state = tmp_path / "data" / "state.db"
    if not state.exists():
        return 0
    with StateStore.reader(state) as reader:
        return sum(1 for run in reader.runs() if run.finished_at is not None)


def wait_for(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline, "the daemon did not get there"
        time.sleep(0.02)


def icloud() -> dict[str, FakeICloud]:
    return {"alice": FakeICloud({ALICE: [photo(1)]}), "bob": FakeICloud({BOB: []})}


def daemon(
    tmp_path: Path,
    script: Callable[[Trigger], None],
    *,
    config: str = CONFIG,
    transport: httpx.BaseTransport | None = None,
    accounts: dict[str, Any] | None = None,
    begin: Begin | None = None,
) -> Result:
    """Run `daemon` while `script` drives it from another thread; the daemon stops after it."""

    def signals(trigger: Trigger, running: Callable[[], bool]) -> None:  # noqa: ARG001
        def drive() -> None:
            try:
                script(trigger)
            finally:
                trigger.stop()

        threading.Thread(target=drive, daemon=True).start()

    return run_command(
        tmp_path,
        ["daemon"],
        config=config,
        icloud=icloud() if accounts is None else accounts,
        transport=transport or assets_server(KEYS).transport,
        signals=signals,
        begin=begin,
    )
