from datetime import UTC, datetime, timedelta

from immich_icloud_sync.api.views import metrics_view, status_text, status_view
from immich_icloud_sync.state.records import RunRecord

T0 = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
LIBRARY = {
    "library": "personal:alice",
    "planned": 3,
    "imported": 2,
    "failed": 1,
    "skipped": 0,
    "unreadable": 0,
    "published": 0,
    "up_to_date": 5,
}


def run(number: int, *, bob_unavailable: bool, outcome: str = "ok", done: bool = True) -> RunRecord:
    started = T0 + timedelta(hours=number)
    return RunRecord(
        id=number,
        started_at=started,
        full=False,
        reason="schedule",
        finished_at=started + timedelta(minutes=1) if done else None,
        outcome=outcome if done else None,
        summary={
            "accounts": [
                {"account": "alice", "unavailable": None, "sign_in": False, "libraries": [LIBRARY]},
                {
                    "account": "bob",
                    "unavailable": "expired" if bob_unavailable else None,
                    "sign_in": bob_unavailable,
                    "libraries": [],
                },
            ]
        },
    )


RUNS = [
    run(3, bob_unavailable=True, done=False),
    run(2, bob_unavailable=True, outcome="failed"),
    run(1, bob_unavailable=False),
]


def test_the_status_shows_the_schedule_the_last_pass_and_each_account() -> None:
    status = status_view(RUNS, running=True, next_pass=T0, next_full=None)

    assert status["running"] is True
    assert (status["next_pass"], status["next_full_scan"]) == ("2026-12-06T03:00:00+00:00", None)
    assert status["last_run"]["id"] == 2
    assert status["last_run"]["outcome"] == "failed"
    assert status["accounts"] == [
        {
            "account": "alice",
            "readable": True,
            "sign_in": False,
            "signed_in": None,
            "problem": None,
            "last_read": "2026-12-06T05:01:00+00:00",
        },
        {
            "account": "bob",
            "readable": False,
            "sign_in": True,
            "signed_in": None,
            "problem": "expired",
            "last_read": "2026-12-06T04:01:00+00:00",
        },
    ]


def test_a_daemon_without_passes_yet_has_an_empty_status() -> None:
    status = status_view([], running=False, next_pass=None, next_full=T0)

    assert (status["last_run"], status["accounts"]) == (None, [])
    assert status["next_full_scan"] == "2026-12-06T03:00:00+00:00"


def test_metrics_follow_the_last_pass() -> None:
    text = metrics_view(RUNS, running=False, next_pass=T0)

    assert "immich_icloud_sync_running 0\n" in text
    assert f"immich_icloud_sync_next_pass_timestamp_seconds {T0.timestamp()}\n" in text
    assert "immich_icloud_sync_last_run_ok 0\n" in text
    assert 'immich_icloud_sync_account_readable{account="bob"} 0\n' in text
    assert (
        'immich_icloud_sync_last_run_photos{library="personal:alice",result="failed"} 1\n' in text
    )
    assert "# TYPE immich_icloud_sync_last_run_photos gauge\n" in text


def test_metrics_before_any_pass_say_only_whether_one_runs() -> None:
    assert metrics_view([], running=True, next_pass=None) == (
        "# HELP immich_icloud_sync_running 1 while a pass runs\n"
        "# TYPE immich_icloud_sync_running gauge\n"
        "immich_icloud_sync_running 1\n"
    )


ERROR = RunRecord(
    id=4,
    started_at=T0 + timedelta(hours=4),
    full=True,
    reason="weekly",
    finished_at=T0 + timedelta(hours=4, seconds=5),
    outcome="error",
    summary={"error": "cannot reach Immich at http://immich.test"},
)


def test_a_pass_that_could_not_run_keeps_the_accounts_of_the_one_before() -> None:
    status = status_view([ERROR, *RUNS], running=False, next_pass=None, next_full=None)

    assert status["last_run"]["outcome"] == "error"
    assert status["last_run"]["error"] == "cannot reach Immich at http://immich.test"
    assert [account["account"] for account in status["accounts"]] == ["alice", "bob"]


def test_status_prints_the_last_pass_each_account_and_the_passes_of_late() -> None:
    assert status_text([ERROR, *RUNS], UTC) == [
        "Last pass: 2026-12-06 07:00, weekly, error: cannot reach Immich at http://immich.test",
        "  alice: read",
        "  bob: not read since 2026-12-06 04:01: expired; sign in with "
        "`immich-icloud-sync auth bob`",
        "",
        "Recent passes:",
        "  #4    2026-12-06 07:00  weekly    error: cannot reach Immich at http://immich.test",
        "  #3    2026-12-06 06:00  schedule  running, or stopped",
        "  #2    2026-12-06 05:00  schedule  failed, 2 imported, 1 failed, 1 account not read",
        "  #1    2026-12-06 04:00  schedule  ok, 2 imported, 1 failed",
    ]


def test_status_of_an_account_never_read_says_so() -> None:
    never = run(1, bob_unavailable=True, outcome="failed")

    assert status_text([never], UTC)[2] == (
        "  bob: never read: expired; sign in with `immich-icloud-sync auth bob`"
    )


def test_status_counts_accounts_not_read_and_quiet_passes() -> None:
    def ended(outcome: str, *unavailable: str) -> RunRecord:
        accounts = [
            {"account": f"a{n}", "unavailable": why, "sign_in": False, "libraries": []}
            for n, why in enumerate(unavailable)
        ]
        return RunRecord(
            id=1,
            started_at=T0,
            full=False,
            reason="schedule",
            finished_at=T0,
            outcome=outcome,
            summary={"accounts": accounts},
        )

    assert status_text([ended("ok")], UTC)[-1].endswith("ok, nothing to do")
    assert status_text([ended("failed", "x", "y")], UTC)[-1].endswith("failed, 2 accounts not read")


def test_status_before_any_pass() -> None:
    assert status_text([]) == ["No pass has run yet."]
    running = run(1, bob_unavailable=False, done=False)
    assert status_text([running], UTC) == [
        "Recent passes:",
        "  #1    2026-12-06 04:00  schedule  running, or stopped",
    ]


def test_a_brake_holding_deletions_shows_in_the_status_and_metrics() -> None:
    braked = run(1, bob_unavailable=False)
    library = dict(LIBRARY, held=4, brake=True)
    summary = {"accounts": [dict(braked.summary["accounts"][0], libraries=[library])]}
    held = RunRecord(**{**braked.__dict__, "summary": summary})

    assert status_view([held], running=False, next_pass=None, next_full=None)["deletions"] == {
        "held": 4,
        "brake": True,
    }
    assert status_text([held], UTC)[1] == (
        "  4 deletions held by the brake: accept them with `immich-icloud-sync accept-deletions`"
    )
    assert "immich_icloud_sync_brake_engaged 1\n" in metrics_view(
        [held], running=False, next_pass=None
    )


def test_an_account_read_before_the_journal_began_is_dated_by_its_cursor() -> None:
    unreadable = run(3, bob_unavailable=True, outcome="failed")
    long_ago = T0 - timedelta(days=3)

    status = status_view(
        [unreadable],
        running=False,
        next_pass=None,
        next_full=None,
        read_at={
            "personal:bob": long_ago,
            "personal:alice": long_ago,
        },
    )

    by_name = {account["account"]: account["last_read"] for account in status["accounts"]}
    assert by_name == {"alice": "2026-12-06T06:01:00+00:00", "bob": long_ago.isoformat()}
    text = status_text([unreadable], UTC, read_at={"personal:bob": long_ago})
    assert text[2].startswith("  bob: not read since 2026-12-03 03:00: expired")


def test_an_account_signed_in_since_the_last_pass_waits_for_the_next() -> None:
    signed = {"bob": T0 + timedelta(hours=2, minutes=30)}  # after pass 2 started

    status = status_view(RUNS, running=False, next_pass=T0, next_full=None, signed_in=signed)
    text = status_text(RUNS, UTC, signed_in=signed)

    bob = status["accounts"][1]
    assert (bob["readable"], bob["sign_in"]) == (False, False)
    assert bob["signed_in"] == "2026-12-06T05:30:00+00:00"
    assert "  bob: signed in at 2026-12-06 05:30, read at the next pass" in text


def test_a_sign_in_older_than_the_last_pass_still_asks_for_another() -> None:
    signed = {"bob": T0 + timedelta(hours=1, minutes=30)}  # before pass 2 started

    bob = status_view(RUNS, running=False, next_pass=T0, next_full=None, signed_in=signed)[
        "accounts"
    ][1]

    assert (bob["sign_in"], bob["signed_in"]) == (True, None)


def test_an_account_read_by_the_pass_running_now_counts_as_read() -> None:
    read_at = {"personal:bob": T0 + timedelta(hours=3, minutes=30)}  # read by pass 3, running

    bob = status_view(RUNS, running=True, next_pass=None, next_full=None, read_at=read_at)[
        "accounts"
    ][1]
    text = status_text(RUNS, UTC, read_at=read_at)

    assert (bob["readable"], bob["problem"], bob["sign_in"]) == (True, None, False)
    assert bob["last_read"] == "2026-12-06T06:30:00+00:00"
    assert "  bob: read" in text
