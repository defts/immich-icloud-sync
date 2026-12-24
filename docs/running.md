# Running it

The tool runs either as a daemon (`daemon`), or one pass at a time from cron or a systemd timer
(`run`). One process at a time works on a data directory: a `run` or a `daemon` started while
another one works there stops at once with an error. `status` and `auth` can run beside it.

## Signing in

```sh
immich-icloud-sync auth alice
```

`auth` asks for the Apple password and the two-factor code sent to the account's devices, and
keeps the session in `data_dir/sessions/<account>`, never the password. Apple ends a session after
a few weeks: the account is then skipped, `status` and the API say so, the `session_expired`
webhook goes out once a day until it is signed in again, and the other accounts go on. Run `auth`
again; the next pass resumes where the account stopped.

Each `auth` starts afresh, whatever an earlier attempt left, and replaces the account's session
only once it succeeds: one that fails, or is stopped, leaves the session as it was. An empty code
is asked again and counts as no attempt. When Apple wants the account to accept new iCloud terms,
`auth` says so: accept them on one of the account's devices or at icloud.com, then run it again.

With a sign-in token (`[api] sign_in_token_file`), an account can sign in from the
[status page](#status-page) instead: its **Sign in** button opens a form under the account, for the
password, then the two-factor code. Apple sends the code once the sign-in is allowed on one of the
account's devices, or by text message when it is not; the page follows it. The account shows as
signed in at once, and the next pass reads it. `/#sign-in=<account>` opens the form of that account
directly, for a link sent when its session expired.

## Docker

[examples/compose.yaml](../examples/compose.yaml) runs the daemon next to Immich. The image
reads `/config/config.toml` and keeps its data in `/data`; set `data_dir = "/data"`.

```sh
docker compose run --rm icloud-sync auth alice    # once per account
docker compose up -d icloud-sync
docker compose exec icloud-sync immich-icloud-sync status
```

Set `TZ` to your time zone: `full_scan` is in local time. To reach the API from outside the
container, listen on `0.0.0.0:8787` with a token, and publish the port.

## systemd

As a daemon:

```ini
[Service]
ExecStart=/usr/local/bin/immich-icloud-sync daemon --config /etc/immich-icloud-sync/config.toml
Restart=on-failure
User=photos
```

Or one pass at a time, with a timer that starts this service:

```ini
[Service]
Type=oneshot
ExecStart=/usr/local/bin/immich-icloud-sync run --config /etc/immich-icloud-sync/config.toml
User=photos
```

`daemon` stops on `SIGTERM` or `SIGINT`: at once between passes, and during a pass by interrupting
it; the next pass finishes what it left. `SIGUSR1` asks for a pass now.

## Starting from a library already in Immich

When another tool (icloudpd, the Immich app) has put the photos in Immich already, a first pass
would take them all again: the same bytes are not stored twice, but a photo could go to another
account than the other tool chose, and every shared photo would be published again. `reconcile`
compares both sides first, without downloading a file:

```sh
immich-icloud-sync reconcile
```

It reads every library in full, lists the assets of each account, and says, library by library:

- `missing`: the photos Immich lacks; a pass imports those it has not imported or adopted before.
  Those it would leave out, older than `import.since` for instance, are counted;
- `partial`: the photos Immich holds without every file, such as an edit;
- `trashed`: the photos in Immich's trash, deleted there; they stay there;
- `deleted`: the photos a pass imported that Immich no longer has, deleted there for good; no
  pass imports them again. Those a pass put in the locked folder, out of reach of an API key, are
  counted;
- `owner`: the photos in another account than a pass would choose; they stay there;
- how many assets have no photo in iCloud: files from elsewhere, left alone.

A file is recognised by its size and its name, the names other tools give included
(`IMG_1234-adjusted.JPG`, `IMG_1234_HEVC.MOV`, accents and symbols dropped); one they converted or
recompressed is not. The API
keys need `asset.read`. When the result looks right, stop the other tool and adopt what was found:

```sh
immich-icloud-sync reconcile --adopt
immich-icloud-sync run --dry-run
```

Adopting records the photos found as imported, in the account that holds them, and writes nothing
to Immich. Shared Library photos count as published, so one taken out of the target stays out. The
next pass imports the missing photos and files, applies the favourites of Photos, adding them and
never removing one Immich has, and locks the photos hidden in Photos. Adopting again corrects the
account of a photo recorded under someone it was only shared with.

## Freeing space in iCloud

The tool never deletes anything in iCloud. Before deleting photos there, run `reconcile`. When it
succeeds and no photo is missing, partial, left out or unreadable, every photo of the libraries it
read is in Immich, or was deleted there; it checks the files the configuration imports, not those
it leaves out. Check that the photos listed `deleted` are ones you deleted in Immich: deleted in
iCloud too, they are gone for good. Keep deletions off until a pass has run after Recently Deleted
let go of the photos you deleted in iCloud: turned on earlier, deletions could send them to the
Immich trash.

## What a pass does

1. Checks the server, each API key and the target.
2. Reads each personal library, then the Shared Library once, through the first account that sees
   it: what changed since the previous pass, or every photo the first time and in a full pass.
3. Imports each new photo into its owner's account: its files, then its stack or its lock. An
   edit redone in Photos goes on top of its stack, one undone puts the original back on top; the
   old edits stay below.
4. Applies the favourites and hiding changed in Photos since the previous pass. A photo hidden
   later goes to the locked folder, and out of the target; one shown again stays locked, for its
   owner to unlock in Immich.
5. Takes out of the trash the photos taken out of Recently Deleted after their files were trashed.
6. Publishes the new Shared Library photos to the target.
7. With deletions on, trashes the photos deleted in Photos in the libraries the pass read in full,
   under the guards of [the configuration](configuration.md#deletions).
8. Records the pass in the journal, and posts the webhooks it calls for.

When more deletions than `brake` come in a day, they wait: `status`, the API and the
`brake_engaged` webhook say so, and `immich-icloud-sync accept-deletions` lets them go at the next
pass.

A library's place in iCloud's change feed moves on only when every photo of the pass is done: a
photo that failed is tried again at the next pass. One that fails three passes in a row, a file type
Immich refuses or a photo deleted in Immich meanwhile, no longer holds its library: it waits for the
weekly full read, or `run --full`, which plans every photo again. A record the tool cannot read
is said in the pass's results, and read again at the weekly full read.

## Exit codes

| Code | Means |
| --- | --- |
| 0 | Done. For `status`: the last pass went well. |
| 1 | Something failed: an account could not be read, a photo was not imported, Immich could not be reached. The messages say what. For `status`: the last pass did not go well. |
| 2 | The command or the configuration is wrong. |
| 130 | `run` was stopped by hand; the next pass resumes where it stopped. |

## Status page

The daemon serves a status page at the root of its API, `http://127.0.0.1:8787/` by default: what
runs now and next, each account, the deletions the brake holds, and the last passes, library by
library. An account to sign in again comes with a **Sign in** button when the browser keeps the
sign-in token and the page is served over HTTPS or opened on this machine, with the command to run
otherwise; deletions to accept come with the command to run.
**Sync now** and **Full read** ask for a pass; accepting deletions stays a command.

The page holds no data: it reads the API from the browser. When the API has a token, the page asks
for it once, and the browser keeps it. **Change token** puts another in its place, such as the
sign-in token; the link of an account to sign in asks for that one when it is missing.

## HTTP API

The daemon answers on `[api] listen`, by default `127.0.0.1:8787`. With a token, every endpoint
but `/healthz` and the status page needs `Authorization: Bearer <token>`.

| Method and path | Answer |
| --- | --- |
| `GET /` | The status page. |
| `GET /healthz` | `ok`, while the daemon runs. |
| `GET /api/v1/status` | Whether a pass runs; the next pass and full read; the last pass; each account, whether it was read, why not, when it last was, and whether it signed in since; `can_sign_in`: whether the token given can sign accounts in. |
| `GET /api/v1/runs?limit=20` | The last passes (up to 100), the latest first, with what each library became. |
| `GET /metrics` | Prometheus metrics. |
| `POST /api/v1/sync` | Asks for a pass; `{"full": true}` for a full read. A request during a pass queues one more. Answers 202. |
| `POST /api/v1/deletions/accept` | Lets the deletions the brake holds go at the next pass, as `accept-deletions` does. |
| `POST /api/v1/accounts/<account>/sign-in` | With the sign-in token: `{"password": "…"}` signs the account in, as `auth` does. Answers `{"signed_in": true}`, or `{"signed_in": false, "message": "…"}` when Apple asks for a code. |
| `GET /api/v1/accounts/<account>/sign-in` | With the sign-in token: where the sign-in that waits for a code stands: `asking` while Apple waits for the person to allow it on a device, then `message` (where the code comes) or `error`. |
| `POST /api/v1/accounts/<account>/sign-in/code` | With the sign-in token: `{"code": "…"}`, the two-factor code of the sign-in that waits for it. 422 when Apple refused it: give it again, or the one Apple sends anew; 425 when Apple has not sent the code yet; 400 with what went wrong when the sign-in ends; 409 when no sign-in waits. |
| `DELETE /api/v1/accounts/<account>/sign-in` | With the sign-in token: gives up the sign-in that waits. |

A sign-in is refused with 409 while a pass reads the account, with 429 after three refused
passwords, and with 403 to the token.

`immich-icloud-sync trigger` sends that request to the daemon of the configuration.

## Metrics

| Metric | Means |
| --- | --- |
| `immich_icloud_sync_running` | 1 while a pass runs. |
| `immich_icloud_sync_next_pass_timestamp_seconds` | When the next pass starts. |
| `immich_icloud_sync_last_run_timestamp_seconds` | When the last pass ended. |
| `immich_icloud_sync_last_run_ok` | 1 when the last pass went well. |
| `immich_icloud_sync_brake_engaged` | 1 while the brake holds deletions. |
| `immich_icloud_sync_account_readable{account}` | 1 when the last pass read the account. |
| `immich_icloud_sync_last_run_photos{library,result}` | Photos of each library in the last pass: `planned`, `imported`, `changed`, `failed`, `given_up`, `skipped`, `unreadable`, `published`, `unpublished`, `up_to_date`, `restored`, `trashed`, `held`. |

An alert on `immich_icloud_sync_account_readable == 0` catches an expired session.

## Webhooks

Each `[[notify]]` receives the events it lists, as a JSON `POST`:

```json
{
  "event": "session_expired",
  "account": "bob",
  "at": "2026-12-06T03:00:00+00:00",
  "message": "the iCloud session has expired: sign in with `immich-icloud-sync auth bob`"
}
```

`run_failed` and `brake_engaged` have `"account": null` and say what happened. Each problem is
told at once, then at most once a day while it lasts, by `run` from cron as by the daemon; one no
webhook could hear is told again at the next pass. ntfy, Home Assistant, Apprise and most chat
tools take such a request; a webhook that cannot be reached is logged and the sync goes on.
