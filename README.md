# immich-icloud-sync

One-way sync from iCloud Photos to [Immich](https://immich.app) and
[Noodle Gallery](https://github.com/open-noodle/gallery), built around the iCloud Shared Photo
Library: every photo lands in the account of the person who took it, and shared photos are also
published to a shared space or album.

```mermaid
flowchart LR
  A[Alice's library] --> T[immich-icloud-sync]
  B[Bob's library] --> T
  S[Shared Library] --> T
  T --> UA[Alice in Immich]
  T --> UB[Bob in Immich]
  T --> D[Family space<br>or shared album]
```

It runs on your server, reads iCloud through the same web service as icloud.com, and never writes
to iCloud.

**Status:** pre-release. Personal libraries and the Shared Library are imported and published;
edits, favourites, hiding and, if you turn them on, deletions follow Photos. See
[what is planned](docs/design.md#13-milestones).

## What it does

- **Each photo to its owner.** A personal library goes to its account; a Shared Library photo goes
  to whoever put it there, or to the owner of the camera that took it.
- **Shared photos, shared.** Shared Library photos are also added to a Noodle Gallery space or an
  Immich album, once: one removed from there stays removed.
- **As Photos shows them.** Originals, the edited version stacked on top (a newer edit goes on
  top, an edit undone puts the original back there, old edits stay below), Live Photo videos; the
  date and time, the place and the caption as Photos has them, corrections included. Hidden photos
  go to the owner's locked folder.
- **Favourites follow Photos.** A favourite set or removed in Photos is applied in Immich; one set
  in Immich stays. A photo hidden later goes to the locked folder.
- **Deletions, if you want them.** Off by default. Turned on, a photo deleted in Photos goes to
  the Immich trash, and comes back if it is taken out of Recently Deleted, under guards: a window,
  a daily brake, a delay for personal libraries.
- **Incremental.** A pass reads what changed since the previous one; a weekly pass reads everything
  again. A pass stopped anywhere is finished by the next, without duplicates.
- **Takes over.** Photos another tool put in Immich are recognised without downloading anything,
  and followed from there instead of imported again.
- **Unattended.** A daemon with a status page, an HTTP API, Prometheus metrics, and webhooks when
  an iCloud session expires or a pass fails. With a sign-in token, an expired session is signed
  in again from the status page.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/status-page-dark.png">
  <img alt="The status page: up to date, the next pass, two accounts read, and the last passes, library by library" src="docs/images/status-page-light.png" width="520">
</picture>

## Quick start

It works with Immich 3.4 to 4.x, and with Noodle Gallery 5.11 to 6.x, built on them.

Run it with Docker, `ghcr.io/defts/immich-icloud-sync` for amd64 and arm64, and
[examples/compose.yaml](examples/compose.yaml) ([running it with Docker](docs/running.md#docker));
or install it with Python 3.12 or later: `uv tool install immich-icloud-sync` (or `pipx install`).

1. In Immich, create an API key for each person, with the permissions listed in
   [the configuration](docs/configuration.md#account-one-per-apple-account).
2. Write a configuration: [examples/config.toml](examples/config.toml) shows every setting.
3. Sign each Apple account in, once. `auth` asks for the password and a two-factor code, and keeps
   the session, never the password.
4. Check, look at what a pass would do, then run it. Photos already in Immich, put there by
   another tool? [Start from them](docs/running.md#starting-from-a-library-already-in-immich).

```sh
immich-icloud-sync check --config config.toml
immich-icloud-sync auth alice --config config.toml
immich-icloud-sync run --dry-run --config config.toml
immich-icloud-sync daemon --config config.toml
```

## Commands

| Command | Does |
| --- | --- |
| `check` | Shows the configuration, checks the server, each API key and the destination. |
| `auth <account>` | Signs an account in to iCloud and keeps the session. |
| `run [--dry-run] [--full]` | One pass, for cron or a systemd timer. `--full` reads every photo again. |
| `daemon` | Passes on schedule, with the [status page](docs/running.md#status-page) and the HTTP API. |
| `status` | The last passes and the state of each account. |
| `trigger [--full]` | Asks the running daemon for a pass now. |
| `accept-deletions` | Lets the deletions the brake holds go at the next pass. |
| `reconcile [--adopt]` | Compares iCloud with Immich without downloading anything, and says what Immich lacks. `--adopt` takes over the photos it holds. |

Every command takes `--config`, or reads `$IMMICH_ICLOUD_SYNC_CONFIG`.

## Documentation

- [Configuration](docs/configuration.md): every setting.
- [Running it](docs/running.md): Docker, systemd, the status page, the API, metrics, webhooks,
  expired sessions.
- [Design](docs/design.md): how it works and why, findings about iCloud, safety invariants.

## Safety

- Nothing is ever written to iCloud: the iCloud side has no write method, and every request is
  checked to be a read.
- Nothing is ever deleted for good from Immich: deletions, off by default, go to the trash, and
  never follow from a read that missed a photo, nor touch a library that could not be read.
- A hidden photo is never visible, at any point of its import.
- Secrets come from files or environment variables, and never reach logs, the API or webhooks.

## Limits

- Accounts with Advanced Data Protection cannot be read: Apple keeps their photos out of reach of
  the web.
- Apple asks for a new sign-in every few weeks; the daemon warns once a day until it is done.
- A full read (the first pass, the weekly one, `reconcile`) needs memory in proportion to the
  library: about 1.2 GB for 45,000 photos. The passes in between need much less.
- Spaces need Noodle Gallery; on Immich, shared photos go to an album.
- Photos another tool put in Immich are recognised by their size and name: one it converted or
  recompressed is not.

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) says how to set up, how the code is written and tested, and what
a change brings along. Vulnerabilities are reported privately: [SECURITY.md](SECURITY.md).

This project is independent and not affiliated with Immich, FUTO, Noodle Gallery or Apple.
