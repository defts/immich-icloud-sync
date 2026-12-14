"""What the API and `status` show, from the journal of passes and the daemon's own schedule."""

from collections.abc import Mapping, Sequence
from datetime import datetime, tzinfo
from typing import Any

from immich_icloud_sync import PROGRAM
from immich_icloud_sync.state.records import RunRecord

PREFIX = "immich_icloud_sync"
RESULTS = (
    "planned",
    "imported",
    "changed",
    "failed",
    "given_up",
    "skipped",
    "unreadable",
    "published",
    "unpublished",
    "up_to_date",
    "restored",
    "trashed",
    "held",
)


def run_view(run: RunRecord) -> dict[str, Any]:
    return {
        "id": run.id,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "full": run.full,
        "reason": run.reason,
        "outcome": run.outcome,
        "summary": dict(run.summary),
    }


def status_view(
    runs: Sequence[RunRecord],
    *,
    running: bool,
    next_pass: datetime | None,
    next_full: datetime | None,
    read_at: Mapping[str, datetime] | None = None,
    signed_in: Mapping[str, datetime] | None = None,
) -> dict[str, Any]:
    """`runs` the latest first; `read_at` when each library was last read to the end;
    `signed_in` when each account last signed in."""
    finished = [run for run in runs if run.finished_at is not None]
    return {
        "running": running,
        "next_pass": next_pass.isoformat() if next_pass else None,
        "next_full_scan": next_full.isoformat() if next_full else None,
        "last_run": _last(finished[0]) if finished else None,
        "accounts": _accounts(finished, read_at or {}, signed_in or {}),
        "deletions": _deletions(finished),
    }


def status_text(
    runs: Sequence[RunRecord],
    zone: tzinfo | None = None,
    read_at: Mapping[str, datetime] | None = None,
    signed_in: Mapping[str, datetime] | None = None,
) -> list[str]:
    """What `status` prints: the last pass, each account, the passes of late; `runs` the latest
    first, times in `zone`, the local one by default."""
    finished = [run for run in runs if run.finished_at is not None]
    if not runs:
        return ["No pass has run yet."]
    lines = []
    if finished:
        last = finished[0]
        lines.append(f"Last pass: {_when(last.started_at, zone)}, {last.reason}, {_result(last)}")
    held = _deletions(finished)
    if held["brake"]:
        lines.append(
            f"  {held['held']} deletions held by the brake: "
            f"accept them with `{PROGRAM} accept-deletions`"
        )
    for account in _accounts(finished, read_at or {}, signed_in or {}):
        if account["readable"]:
            lines.append(f"  {account['account']}: read")
            continue
        if account["signed_in"]:
            at = _when(datetime.fromisoformat(account["signed_in"]), zone)
            lines.append(f"  {account['account']}: signed in at {at}, read at the next pass")
            continue
        since = account["last_read"]
        read = (
            f"not read since {_when(datetime.fromisoformat(since), zone)}"
            if since
            else "never read"
        )
        hint = f"; sign in with `{PROGRAM} auth {account['account']}`" if account["sign_in"] else ""
        lines.append(f"  {account['account']}: {read}: {account['problem']}{hint}")
    lines += [*([""] if lines else []), "Recent passes:"]
    lines += (
        f"  #{run.id:<4} {_when(run.started_at, zone)}  {run.reason:<8}  {_result(run)}"
        for run in runs
    )
    return lines


def metrics_view(runs: Sequence[RunRecord], *, running: bool, next_pass: datetime | None) -> str:
    """The Prometheus text format; `runs` the latest first."""
    lines = _gauge("running", "1 while a pass runs", [("", int(running))])
    finished = [run for run in runs if run.finished_at is not None]
    if next_pass is not None:
        lines += _gauge(
            "next_pass_timestamp_seconds",
            "When the next pass starts",
            [("", next_pass.timestamp())],
        )
    if not finished:
        return "".join(lines)
    last = finished[0]
    assert last.finished_at is not None  # noqa: S101 — filtered above
    lines += _gauge(
        "last_run_timestamp_seconds",
        "When the last pass ended",
        [("", last.finished_at.timestamp())],
    )
    lines += _gauge(
        "last_run_ok", "1 when the last pass went well", [("", int(last.outcome == "ok"))]
    )
    lines += _gauge(
        "brake_engaged",
        "1 while the brake holds deletions",
        [("", int(_deletions(finished)["brake"]))],
    )
    accounts = _accounts(finished, {}, {})
    lines += _gauge(
        "account_readable",
        "1 when the account's iCloud was read by the last pass",
        [(f'account="{a["account"]}"', int(a["readable"])) for a in accounts],
    )
    photos = [
        (f'library="{library["library"]}",result="{result}"', library.get(result, 0))
        for account in last.summary.get("accounts", [])
        for library in account.get("libraries", [])
        for result in RESULTS
    ]
    lines += _gauge("last_run_photos", "Photos of each library in the last pass", photos)
    return "".join(lines)


def _deletions(finished: Sequence[RunRecord]) -> dict[str, Any]:
    """The deletions the last pass that read iCloud held, and whether the brake holds them."""
    reads = [run for run in finished if "accounts" in run.summary]
    libraries = [
        library
        for account in (reads[0].summary["accounts"] if reads else [])
        for library in account["libraries"]
    ]
    return {
        "held": sum(library.get("held", 0) for library in libraries),
        "brake": any(library.get("brake", False) for library in libraries),
    }


def _last(run: RunRecord) -> dict[str, Any]:
    shown = {key: value for key, value in run_view(run).items() if key != "summary"}
    return shown | {"error": run.summary.get("error")}


def _result(run: RunRecord) -> str:
    """How a pass ended, in a few words."""
    if run.finished_at is None:
        return "running, or stopped"
    if run.outcome == "error":
        return f"error: {run.summary.get('error')}"
    libraries = [lib for a in run.summary.get("accounts", []) for lib in a.get("libraries", [])]
    counts = [
        f"{total} {result}"
        for result in ("imported", "changed", "failed", "published", "restored", "trashed", "held")
        if (total := sum(library.get(result, 0) for library in libraries))
    ]
    unavailable = sum(1 for a in run.summary.get("accounts", []) if a.get("unavailable"))
    if unavailable:
        counts.append(f"{unavailable} account{'s' if unavailable > 1 else ''} not read")
    return f"{run.outcome}, {', '.join(counts) or 'nothing to do'}"


def _when(moment: datetime, zone: tzinfo | None) -> str:
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def _accounts(
    finished: Sequence[RunRecord],
    read_at: Mapping[str, datetime],
    signed_in: Mapping[str, datetime],
) -> list[dict[str, Any]]:
    """Each account of the last pass that read iCloud, and when it was last read: by the
    journal, or by its personal library's cursor, which outlives the journal. An account that
    pass could not read counts as read once its cursor is newer (a pass running now read it), and
    as signed in once it signed in after that pass started."""
    reads = [run for run in finished if "accounts" in run.summary]
    if not reads:
        return []
    last = reads[0]
    found = []
    for account in reads[0].summary["accounts"]:
        name = account["account"]
        last_read = next(
            (
                run.finished_at.isoformat()
                for run in reads
                if run.finished_at is not None
                and any(
                    seen["account"] == name and not seen["unavailable"]
                    for seen in run.summary["accounts"]
                )
            ),
            None,
        )
        cursor = read_at.get(f"personal:{name}")
        if cursor is not None and (last_read is None or cursor.isoformat() > last_read):
            last_read = cursor.isoformat()
        readable, problem = not account["unavailable"], account["unavailable"]
        if not readable and cursor is not None and cursor > _finished(last):
            readable, problem = True, None
        signed = signed_in.get(name)
        signed_since = not readable and signed is not None and signed > last.started_at
        found.append(
            {
                "account": name,
                "readable": readable,
                "sign_in": bool(account["sign_in"]) and not readable and not signed_since,
                "signed_in": signed.isoformat() if signed is not None and signed_since else None,
                "problem": problem,
                "last_read": last_read,
            }
        )
    return found


def _finished(run: RunRecord) -> datetime:
    assert run.finished_at is not None  # noqa: S101 — only finished passes are given
    return run.finished_at


def _gauge(name: str, help_text: str, samples: Sequence[tuple[str, float]]) -> list[str]:
    lines = [f"# HELP {PREFIX}_{name} {help_text}\n", f"# TYPE {PREFIX}_{name} gauge\n"]
    lines += (
        f"{PREFIX}_{name}{{{labels}}} {value}\n" if labels else f"{PREFIX}_{name} {value}\n"
        for labels, value in samples
    )
    return lines
