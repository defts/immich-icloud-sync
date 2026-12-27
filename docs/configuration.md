# Configuration

One TOML file, given with `--config` or `$IMMICH_ICLOUD_SYNC_CONFIG`.
[examples/config.toml](../examples/config.toml) shows every setting.

Every setting is checked when the tool starts: a typo stops it with a message naming the setting,
before anything is read or written. `immich-icloud-sync check` prints what it understood, secrets
masked.

Secrets never go in the file. Each one is read from a file (`*_file`, a path relative to the
configuration file) or from an environment variable (`*_env`).

## Minimal

```toml
[immich]
url = "http://immich-server:2283"

[[account]]
name = "alice"
apple_id = "alice@example.com"
immich_api_key_file = "secrets/immich_alice"
```

## Top level

| Setting | Default | Meaning |
| --- | --- | --- |
| `data_dir` | `$XDG_DATA_HOME/immich-icloud-sync` | The state file, the iCloud sessions and downloads in flight. A relative path starts from the configuration file's directory. |

Keep `data_dir` safe: it holds the iCloud sessions, and the state that tells which photos are
already imported. Without it, every account signs in again and the next pass sends every photo
again: Immich keeps a single copy of each file, but photos removed from the target are published
again.

## `[immich]`

| Setting | Default | Meaning |
| --- | --- | --- |
| `url` | required | The server, without `/api`. Immich 3.4 to 4.x, or Noodle Gallery 5.11 to 6.x, built on them. |

## `[[account]]`, one per Apple account

| Setting | Default | Meaning |
| --- | --- | --- |
| `name` | required | A short name: lowercase letters, digits, `-` and `_`. It names the account's photos in the state: never rename it. |
| `apple_id` | required | The Apple ID `auth` signs in with. |
| `immich_api_key_file` or `immich_api_key_env` | required | The API key of the Immich user the account's photos go to. |

The API key needs these permissions:

- always: `user.read`, `asset.upload`, `asset.update`, `stack.create`;
- with a space as `target`: `sharedSpace.read`, `sharedSpaceAsset.create`;
- with an album as `target`: `album.read`, `albumAsset.create`;
- with deletions on: `asset.delete`;
- for `reconcile`: `asset.read`.

An account taken out of the configuration keeps its photos in Immich, but they no longer change:
no flag, no publication, no deletion. A Shared Library photo its person adds later goes to
`fallback_owner`, or is left out.

## `[import]`

| Setting | Default | Meaning |
| --- | --- | --- |
| `since` | every photo | Import only the photos taken from a date (`2026-01-01`) or within an age (`"1 year"`, `"6 months"`, `"90 days"`, `"2 weeks"`). A photo already imported is followed whatever its age, and so is one moved between libraries. To import older photos after moving the date back, or making the age longer, run `run --full`. |
| `videos` | `true` | Import videos. |
| `live_photo_videos` | `true` | Import the motion of Live Photos, hidden behind their still. |
| `edited_versions` | `true` | Import the edited version of a photo, stacked on top of its original. |

## `[hidden]`

| Setting | Default | Meaning |
| --- | --- | --- |
| `mode` | `"lock"` | A photo hidden in Photos: `"lock"` puts it in its owner's locked folder, `"skip"` leaves it out. A hidden photo is never published, and one hidden after its import goes to the locked folder whatever the mode. |

## `[deletions]`

| Setting | Default | Meaning |
| --- | --- | --- |
| `mode` | `"off"` | `"trash"`: a photo deleted in Photos goes to the Immich trash, and comes back out if it is taken out of Recently Deleted. `"off"`: it stays in Immich. |
| `window_days` | `30` | A photo imported longer ago is kept. |
| `brake` | `200` | More deletions than this in a day wait until someone runs `accept-deletions`. |
| `personal_delay` | `"15m"` | A deletion from a personal library waits this long: a photo moved to the Shared Library may leave its personal library before it shows up in the shared one. One trashed too early comes back when its shared copy is imported. |

Deletions need the server's trash, keeping assets 30 days or more, as long as Photos keeps a
deleted photo; the tool checks it at start. Nothing is ever deleted for good. A photo is trashed only
when its own record says it was deleted, never because a read missed it, and only in a library the
pass read in full: one whose account could not be read waits. A file another photo still uses
stays, and so does a photo in the locked folder.

## `[shared_library]`

| Setting | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | `false` leaves the Shared Library out: only personal libraries are imported. |
| `target` | `"none"` | Where Shared Library photos are also published: `"space:<name>"` (a Noodle Gallery space), `"album:<name>"`, or `"none"`. |
| `fallback_owner` | none | The account that gets the photos of a participant without an account here. Without it, those photos are left out. |

The tool never creates the target. Create the space or the album, and make every account a member
that can add photos (an editor). Each photo is added once, by its owner: one removed from the
target stays removed. A photo the target refuses, one locked in Immich meanwhile, is tried again at
the next pass, and given up after three.

## `[[owner_rule]]`, any number

A Shared Library photo belongs to whoever put it in the library. When several people did, as when
Photos merged their copies, it goes to the first of them, in iCloud's order, who has an account
here. That is a fixed rule, not a guess at who took the photo:

- Merged photos mostly go to the creator of the Shared Library, whom iCloud usually lists first.
- The owner is set once, at import: a merge does not change it later. A photo merged before its
  import may go to someone other than the person who shared it.

A rule gives the photos of a camera to an account instead, for a camera whose photos one person
always imports. Rules are tried in order; the first that matches decides.

| Setting | Default | Meaning |
| --- | --- | --- |
| `make` | required | The camera make, as the photo's metadata says it (`Canon`). Case does not matter. |
| `model` | every model | The model (`EOS R6`). |
| `owner` | required | The account the photos go to. |

## `[schedule]`, for `daemon`

| Setting | Default | Meaning |
| --- | --- | --- |
| `interval` | `"15m"` | The time between the end of a pass and the start of the next: `"30s"`, `"15m"`, `"2h"`, `"1d"`. |
| `full_scan` | `"Sun 03:30"` | A weekly pass that reads every photo, to catch what the change feed missed, in local time (`TZ`). `"off"` turns it off. |

## `[api]`, for `daemon`

| Setting | Default | Meaning |
| --- | --- | --- |
| `listen` | `"127.0.0.1:8787"` | Where the HTTP API and the status page listen (`"[::1]:8787"` for IPv6), or `"off"`. |
| `token_file` or `token_env` | none | A bearer token for every endpoint but `/healthz` and the status page. Required when `listen` is not a loopback address. |
| `sign_in_token_file` or `sign_in_token_env` | none | A second bearer token: set, accounts sign in to iCloud from the status page, as `auth` does, with this token only. It also does all the token does. It has to differ from the token. |

With a sign-in token, the Apple password and the two-factor code go through the API: the password is
handed to Apple and never kept, the code is awaited for ten minutes, and three refused passwords
hold the account back for fifteen. Whoever holds the sign-in token can sign any account in and so
send sign-in prompts to its owner's devices: keep it to the people of the household, and give the
clients that only read, such as a Home Assistant sensor, the token. The form shows only over HTTPS,
from a reverse proxy, or with the page opened on the machine the daemon runs on.

## `[[notify]]`, any number

| Setting | Default | Meaning |
| --- | --- | --- |
| `url` | required | Where events are posted as JSON. `check` shows its host only: the rest often holds a secret. |
| `events` | all three | `"session_expired"`: an account has to sign in again. `"run_failed"`: a pass could not read an account for another reason, failed a photo, or could not reach Immich. `"brake_engaged"`: the brake holds deletions. |

Each problem is told at once, then at most once a day while it lasts; once it is over, the next one
is told at once again.
