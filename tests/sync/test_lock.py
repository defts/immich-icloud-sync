from pathlib import Path

import pytest

from immich_icloud_sync.sync.lock import AlreadyRunning, one_at_a_time


def test_a_second_pass_on_the_same_data_is_refused(tmp_path: Path) -> None:
    with one_at_a_time(tmp_path / "data"), pytest.raises(AlreadyRunning, match="another pass"):  # noqa: SIM117
        with one_at_a_time(tmp_path / "data"):
            pass  # pragma: no cover


def test_the_lock_is_free_once_the_pass_is_over(tmp_path: Path) -> None:
    with one_at_a_time(tmp_path):
        pass
    with one_at_a_time(tmp_path):
        pass


def test_passes_on_other_data_run_side_by_side(tmp_path: Path) -> None:
    with one_at_a_time(tmp_path / "a"), one_at_a_time(tmp_path / "b"):
        assert (tmp_path / "a" / "lock").exists()
