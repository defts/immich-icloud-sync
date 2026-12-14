from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from textwrap import dedent

import pytest

from immich_icloud_sync.config.load import ConfigError, load_config
from immich_icloud_sync.config.model import Config, Target
from immich_icloud_sync.config.since import Age, Since
from immich_icloud_sync.daemon.schedule import Weekly

ENVIRON = {"HOME": "/home/user", "IMMICH_API_KEY_BOB": "bob-key"}

ACCOUNTS = """
    [immich]
    url = "http://immich.test:2283"

    [[account]]
    name = "alice"
    apple_id = "alice@example.com"
    immich_api_key_file = "alice.key"

    [[account]]
    name = "bob"
    apple_id = "bob@example.com"
    immich_api_key_env = "IMMICH_API_KEY_BOB"
"""


def load(tmp_path: Path, text: str, environ: Mapping[str, str] = ENVIRON) -> Config:
    (tmp_path / "alice.key").write_text("alice-key\n")
    path = tmp_path / "config.toml"
    path.write_text(dedent(text))
    return load_config(path, environ)


def problems(tmp_path: Path, text: str, environ: Mapping[str, str] = ENVIRON) -> list[str]:
    with pytest.raises(ConfigError) as error:
        load(tmp_path, text, environ)
    return list(error.value.problems)


def test_a_complete_configuration_loads(tmp_path: Path) -> None:
    config = load(tmp_path, 'data_dir = "/srv/sync"\n' + ACCOUNTS + '[hidden]\nmode = "skip"\n')

    assert config.data_dir == Path("/srv/sync")
    assert config.state_file == Path("/srv/sync/state.db")
    assert config.immich.url == "http://immich.test:2283"
    assert [a.name for a in config.accounts] == ["alice", "bob"]
    assert config.accounts[0].apple_id == "alice@example.com"
    assert config.accounts[0].immich_api_key.reveal() == "alice-key"
    assert config.accounts[1].immich_api_key.reveal() == "bob-key"
    assert config.hidden.mode == "skip"


def test_hidden_photos_go_to_the_locked_folder_by_default(tmp_path: Path) -> None:
    assert load(tmp_path, ACCOUNTS).hidden.mode == "lock"


def test_a_relative_data_dir_is_relative_to_the_configuration_file(tmp_path: Path) -> None:
    assert load(tmp_path, 'data_dir = "data"\n' + ACCOUNTS).data_dir == tmp_path / "data"


def test_data_dir_defaults_to_the_xdg_data_directory(tmp_path: Path) -> None:
    config = load(tmp_path, ACCOUNTS, ENVIRON | {"XDG_DATA_HOME": "/xdg"})

    assert config.data_dir == Path("/xdg/immich-icloud-sync")


def test_data_dir_defaults_to_local_share_without_xdg(tmp_path: Path) -> None:
    config = load(tmp_path, ACCOUNTS)

    assert config.data_dir == Path("/home/user/.local/share/immich-icloud-sync")


def test_data_dir_must_be_a_path(tmp_path: Path) -> None:
    assert problems(tmp_path, "data_dir = 3\n" + ACCOUNTS) == ["data_dir: must be a directory path"]


def test_an_account_must_be_a_table(tmp_path: Path) -> None:
    text = 'account = ["alice"]\n[immich]\nurl = "http://immich.test"\n'

    assert problems(tmp_path, text) == [
        "account #1: Input should be a valid dictionary or instance of Account"
    ]


def test_validation_needs_a_load_context() -> None:
    with pytest.raises(TypeError, match="LoadContext"):
        Config.model_validate({"account": [{"name": "alice"}]})


def test_a_trailing_slash_is_dropped_from_the_immich_url(tmp_path: Path) -> None:
    text = ACCOUNTS.replace("immich.test:2283", "immich.test:2283/")

    assert load(tmp_path, text).immich.url == "http://immich.test:2283"


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("immich.test:2283", "immich.url: must be an http:// or https:// URL"),
        ("ftp://immich.test", "immich.url: must be an http:// or https:// URL"),
        ("http://immich.test:2283/api", "immich.url: leave out /api, it is added to every request"),
        ("http://immich.test/?x=1", "immich.url: must not have a query or a fragment"),
    ],
)
def test_an_unusable_immich_url_is_refused(tmp_path: Path, url: str, problem: str) -> None:
    text = ACCOUNTS.replace("http://immich.test:2283", url)

    assert problems(tmp_path, text) == [problem]


def test_an_unknown_setting_is_refused(tmp_path: Path) -> None:
    text = ACCOUNTS.replace("apple_id", "apple_ld", 1) + "[timetable]\ninterval = '15m'\n"

    assert problems(tmp_path, text) == [
        'account "alice": apple_id is missing',
        'account "alice": apple_ld is an unknown setting',
        "timetable is an unknown setting",
    ]


def test_the_shared_library_is_imported_and_published_nowhere_by_default(tmp_path: Path) -> None:
    shared = load(tmp_path, ACCOUNTS).shared_library

    assert (shared.target, shared.fallback_owner) == (Target("none"), None)
    assert load(tmp_path, ACCOUNTS).owner_rules == ()


def test_the_shared_library_settings_load(tmp_path: Path) -> None:
    text = ACCOUNTS + dedent("""
        [shared_library]
        target = "space:Our family"
        fallback_owner = "bob"

        [[owner_rule]]
        make = "Canon"
        model = "EOS R6"
        owner = "alice"

        [[owner_rule]]
        make = "GoPro"
        owner = "bob"
        """)

    config = load(tmp_path, text)

    assert config.shared_library.target == Target("space", "Our family")
    assert config.shared_library.fallback_owner == "bob"
    assert [(r.make, r.model, r.owner) for r in config.owner_rules] == [
        ("Canon", "EOS R6", "alice"),
        ("GoPro", None, "bob"),
    ]


@pytest.mark.parametrize(
    ("target", "expected"),
    [("none", Target("none")), ("album:Family", Target("album", "Family"))],
)
def test_a_target_is_a_space_an_album_or_none(
    tmp_path: Path, target: str, expected: Target
) -> None:
    text = ACCOUNTS + f'[shared_library]\ntarget = "{target}"\n'

    assert load(tmp_path, text).shared_library.target == expected


@pytest.mark.parametrize("target", ["space:", "folder:Family", "Family", "album: "])
def test_an_unclear_target_is_refused(tmp_path: Path, target: str) -> None:
    text = ACCOUNTS + f'[shared_library]\ntarget = "{target}"\n'

    assert problems(tmp_path, text) == [
        'shared_library.target: write "space:<name>", "album:<name>" or "none"'
    ]


def test_owners_are_accounts_of_the_configuration(tmp_path: Path) -> None:
    text = ACCOUNTS + dedent("""
        [shared_library]
        fallback_owner = "carol"

        [[owner_rule]]
        make = "Canon"
        owner = "dave"
        """)

    assert problems(tmp_path, text) == [
        "shared_library: fallback_owner carol is not an account of this configuration",
        "owner_rule: the owner of rule 1, dave, is not an account of this configuration",
    ]


def test_owners_are_not_checked_against_invalid_accounts(tmp_path: Path) -> None:
    text = 'account = []\n[immich]\nurl = "http://immich.test"\n'
    text += '[shared_library]\nfallback_owner = "x"\n'

    assert problems(tmp_path, text) == ["account: add at least one [[account]]"]


def test_every_file_is_imported_by_default(tmp_path: Path) -> None:
    imports = load(tmp_path, ACCOUNTS).imports

    assert (imports.videos, imports.live_photo_videos, imports.edited_versions) == (True,) * 3


def test_kinds_of_files_can_be_left_out(tmp_path: Path) -> None:
    text = (
        ACCOUNTS + "[import]\nvideos = false\nlive_photo_videos = false\nedited_versions = false\n"
    )

    imports = load(tmp_path, text).imports

    assert (imports.videos, imports.live_photo_videos, imports.edited_versions) == (False,) * 3


def test_every_photo_is_imported_by_default(tmp_path: Path) -> None:
    assert load(tmp_path, ACCOUNTS).imports.since is None


@pytest.mark.parametrize(
    ("setting", "since"),
    [
        ("2026-01-01", date(2026, 1, 1)),
        ('"2026-01-01"', date(2026, 1, 1)),
        ('"1 year"', Age(1, "year")),
    ],
)
def test_import_since_takes_a_date_or_an_age(tmp_path: Path, setting: str, since: Since) -> None:
    assert load(tmp_path, ACCOUNTS + f"[import]\nsince = {setting}\n").imports.since == since


def test_an_unclear_import_since_is_refused(tmp_path: Path) -> None:
    assert problems(tmp_path, ACCOUNTS + '[import]\nsince = "1y"\n') == [
        'import.since: write a date such as 2026-01-01, or an age such as "1 year", '
        '"6 months" or "90 days"'
    ]


def test_an_unknown_hidden_mode_is_refused(tmp_path: Path) -> None:
    assert problems(tmp_path, ACCOUNTS + '[hidden]\nmode = "show"\n') == [
        "hidden.mode: Input should be 'lock' or 'skip'"
    ]


def test_at_least_one_account_is_needed(tmp_path: Path) -> None:
    immich = '[immich]\nurl = "http://immich.test"\n'

    assert problems(tmp_path, immich) == ["account is missing"]
    assert problems(tmp_path, "account = []\n" + immich) == [
        "account: add at least one [[account]]"
    ]


@pytest.mark.parametrize("name", ["Alice", "al ice", "-alice", "a" * 33, ""])
def test_an_account_name_is_short_lowercase_and_plain(tmp_path: Path, name: str) -> None:
    text = ACCOUNTS.replace('"alice"', f'"{name}"', 1)

    assert problems(tmp_path, text) == [
        f'account "{name}": name: use 1 to 32 lowercase letters, digits, - or _, '
        "starting with a letter or a digit"
    ]


def test_account_names_are_unique(tmp_path: Path) -> None:
    text = ACCOUNTS.replace('"bob"', '"alice"', 1)

    assert problems(tmp_path, text) == ["account: alice is used by two accounts"]


def test_the_toml_syntax_is_checked(tmp_path: Path) -> None:
    [problem] = problems(tmp_path, "[immich\n")

    assert problem.startswith("not valid TOML: ")


def test_a_missing_configuration_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as error:
        load_config(tmp_path / "missing.toml", ENVIRON)

    assert error.value.problems == ("cannot read it: No such file or directory",)
    assert str(error.value) == (
        f"{tmp_path / 'missing.toml'}: invalid configuration\n"
        "  cannot read it: No such file or directory"
    )


def test_every_problem_is_reported_at_once(tmp_path: Path) -> None:
    text = ACCOUNTS.replace("http://immich.test:2283", "immich") + '[hidden]\nmode = "show"\n'

    assert len(problems(tmp_path, text)) == 2


def test_a_daemon_runs_every_quarter_and_reads_everything_on_sunday_night(tmp_path: Path) -> None:
    config = load(tmp_path, ACCOUNTS)

    assert config.schedule.interval == timedelta(minutes=15)
    assert config.schedule.full_scan == Weekly(6, 3, 30)
    assert (config.api.listen, config.api.token, config.notify) == (("127.0.0.1", 8787), None, ())


def test_the_schedule_and_the_api_can_be_set(tmp_path: Path) -> None:
    (tmp_path / "api.token").write_text("api-secret\n")
    text = ACCOUNTS + dedent("""
        [schedule]
        interval = "1h"
        full_scan = "off"

        [api]
        listen = "0.0.0.0:9000"
        token_file = "api.token"

        [[notify]]
        url = "https://hooks.example.com/secret-id?key=k"
        events = ["run_failed"]
        """)

    config = load(tmp_path, text)

    assert (config.schedule.interval, config.schedule.full_scan) == (timedelta(hours=1), None)
    assert config.api.listen == ("0.0.0.0", 9000)  # noqa: S104 — what the setting says
    assert config.api.token is not None
    assert config.api.token.reveal() == "api-secret"
    [notify] = config.notify
    assert notify.events == ("run_failed",)
    assert str(notify) == "https://hooks.example.com/… for run_failed"


def test_the_api_can_be_turned_off(tmp_path: Path) -> None:
    assert load(tmp_path, ACCOUNTS + '[api]\nlisten = "off"\n').api.listen is None


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (
            '[schedule]\ninterval = "15"\n',
            'schedule.interval: write a number and a unit, such as "30s", "15m", "2h" or "1d"',
        ),
        (
            '[schedule]\nfull_scan = "Sunday"\n',
            'schedule.full_scan: write a day and a time, such as "Sun 03:30", or "off"',
        ),
        (
            '[api]\nlisten = "8787"\n',
            'api.listen: write a host and a port, such as "127.0.0.1:8787", or "off"',
        ),
        (
            '[api]\nlisten = "0.0.0.0:8787"\n',
            "api: listening beyond this machine needs a token: set token_file or token_env",
        ),
        (
            '[[notify]]\nurl = "hooks.example.com"\n',
            "notify.0.url: must be an http:// or https:// URL",
        ),
        (
            '[[notify]]\nurl = "https://h.example.com"\nevents = ["daily"]\n',
            "notify.0.events.0: Input should be 'session_expired', 'run_failed' or 'brake_engaged'",
        ),
    ],
)
def test_unclear_daemon_settings_are_refused(tmp_path: Path, text: str, problem: str) -> None:
    assert problems(tmp_path, ACCOUNTS + text) == [problem]


def test_signing_in_from_the_status_page_is_off_by_default(tmp_path: Path) -> None:
    api = load(tmp_path, ACCOUNTS).api

    assert api.sign_in_token is None


@pytest.mark.parametrize(
    "source", ['sign_in_token_file = "sign-in.token"', 'sign_in_token_env = "SIGN_IN_TOKEN"']
)
def test_a_sign_in_token_turns_signing_in_on(tmp_path: Path, source: str) -> None:
    (tmp_path / "api.token").write_text("api-secret\n")
    (tmp_path / "sign-in.token").write_text("sign-in-secret\n")
    text = ACCOUNTS + f'[api]\nlisten = "0.0.0.0:8787"\ntoken_file = "api.token"\n{source}\n'

    api = load(tmp_path, text, {**ENVIRON, "SIGN_IN_TOKEN": "sign-in-secret"}).api

    assert api.sign_in_token is not None
    assert api.sign_in_token.reveal() == "sign-in-secret"


def test_the_sign_in_token_has_to_differ_from_the_token(tmp_path: Path) -> None:
    (tmp_path / "api.token").write_text("same\n")
    text = ACCOUNTS + '[api]\ntoken_file = "api.token"\nsign_in_token_file = "api.token"\n'

    assert problems(tmp_path, text) == ["api: the sign-in token has to differ from the token"]


def test_deletions_are_off_by_default(tmp_path: Path) -> None:
    deletions = load(tmp_path, ACCOUNTS).deletions

    assert (deletions.mode, deletions.window_days, deletions.brake) == ("off", 30, 200)
    assert deletions.personal_delay == timedelta(minutes=15)


def test_deletions_can_be_turned_on(tmp_path: Path) -> None:
    text = (
        ACCOUNTS
        + '[deletions]\nmode = "trash"\nwindow_days = 7\nbrake = 50\npersonal_delay = "2h"\n'
    )

    deletions = load(tmp_path, text).deletions

    assert (deletions.mode, deletions.window_days, deletions.brake) == ("trash", 7, 50)
    assert deletions.personal_delay == timedelta(hours=2)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('mode = "delete"', "deletions.mode: Input should be 'off' or 'trash'"),
        ("brake = 0", "deletions.brake: Input should be greater than or equal to 1"),
        (
            'personal_delay = "1 day"',
            "deletions.personal_delay: write a number and a unit, "
            'such as "30s", "15m", "2h" or "1d"',
        ),
    ],
)
def test_unclear_deletion_settings_are_refused(tmp_path: Path, text: str, problem: str) -> None:
    assert problems(tmp_path, ACCOUNTS + f"[deletions]\n{text}\n") == [problem]


def test_an_immich_url_with_a_password_is_refused(tmp_path: Path) -> None:
    text = ACCOUNTS.replace("http://immich.test", "http://admin:hunter2@immich.test")

    assert problems(tmp_path, text) == [
        "immich.url: must not hold a user or a password: it is printed in messages"
    ]
    assert "hunter2" not in " ".join(problems(tmp_path, text))
