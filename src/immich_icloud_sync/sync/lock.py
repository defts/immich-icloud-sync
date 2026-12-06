"""One pass at a time on a data directory (design D13)."""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class AlreadyRunning(Exception):
    """Another pass holds the data directory."""


@contextmanager
def one_at_a_time(data_dir: Path) -> Iterator[None]:
    """Hold the data directory's lock until the block ends, or raise AlreadyRunning.

    The lock goes with the process: a pass that is killed leaves nothing to clean up.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another pass is running on {data_dir}") from None
        yield
