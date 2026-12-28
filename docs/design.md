# immich-icloud-sync — design

**Status:** M1 to M5 and M7 done; M6 under way.

## 1. Summary

`immich-icloud-sync` is a one-way sync daemon from iCloud Photos to [Immich](https://immich.app) and
[Noodle Gallery](https://github.com/open-noodle/gallery). Its reason to exist is the **iCloud Shared
Photo Library**: a household keeps using the Camera toggle "personal / shared" on their iPhones, and
the server ends up with the same split.

- Every photo lands in the Immich account of **the person who contributed it**.
- Photos of the shared library are also published to a **shared destination**: a shared space on
  Noodle Gallery, a shared album on Immich.
- Favourites, hidden photos and deletions made in iCloud follow, behind safety brakes.
- It runs unattended (daemon, Docker or systemd), reports what it does (status page, HTTP API,
  metrics, webhooks) and can be told to sync now.

Nothing is ever written to iCloud.

## 2. Why a server-side tool

The decision "personal or shared" is taken in Apple's Camera app, and nothing else can read it
where it is taken:

- No public iOS API tells an app whether a `PHAsset` belongs to the Shared Library (Apple Developer
  Forums threads 798440 and 833093), and no app can add a control to Apple's Camera.
- When both partners back up with the mobile app, each phone uploads the whole Shared Library:
  duplicates across accounts, wrong owner. This is a long-standing request on the Immich side
  (immich-app/immich discussion 6478).

The iCloud web API does expose the split, and who contributed each photo (§3). So the sync has to
happen server-side, from iCloud.

## 3. Findings the design rests on

Checked in December 2026 against a real two-person Shared Library (33,000 photos), read-only.

| # | Finding | Consequence |
| --- | --- | --- |
| F1 | The Shared Library is a CloudKit zone `SharedSync-<uuid>` of the container `com.apple.photos.cloud`, in the private database of the member who created it. Photos are `CPLMaster` + `CPLAsset` record pairs, as in the personal zone `PrimarySync`. | Personal and shared photos are read the same way; the zone tells which is which. |
| F2 | Shared-zone records carry a `contributors` field: a reference list whose `recordName` is the contributor's CloudKit user record name. It can hold several people (F30). | The owner of a shared photo can be decided with no configuration. |
| F3 | `GET …/public/users/caller` returns the calling account's user record name, and `records/lookup` of `cloudkit.zoneshare` in the shared zone lists the participants with theirs. | Each configured Apple account maps to its contributor id automatically; an unconfigured participant is detected. |
| F4 | On 898 sampled photos, `contributors` agrees with the owner previously decided from the camera model in all 228 cases where that rule had decided. | A single contributor is a sound default for "who took it"; of several, see F30. |
| F5 | `created.userRecordName` is a constant placeholder in the shared zone, and `modified.userRecordName` is whoever touched the record last. | Neither can stand in for `contributors`. |
| F6 | The same records carry `isFavorite`, `isHidden`, `assetDate`, `timeZoneOffset`, `locationEnc`, `keywordsEnc`, `masterRef`, the adjustment fields, and on the master `filenameEnc`, `originalCreationDate`, `resOriginal*` (download URL, size, type, fingerprint). | Flags and metadata come from records, not from files or logs. |
| F7 | Neither icloudpd nor pyicloud requests `contributors` in its default key list. | The iCloud adapter issues its own record queries. |
| F8 | icloudpd's PyPI wheel (1.35.0) contains a compiled executable and no importable package; the project is looking for a maintainer (its issue 1305). | It cannot be the library this tool builds on. |
| F9 | [pyicloud](https://github.com/timlaing/pyicloud) (MIT, on PyPI, active) handles login, 2FA and session reuse, has a typed CloudKit client, discovers `SharedSync-` zones and exposes a change feed (`sync_cursor`, `iter_changes`). | The login and transport layer (F10). |
| F10 | With pyicloud 2026.11 a stored session is reused without a password, and raw CloudKit calls through its client work: zone list, indexed queries, counts, lookups, asset download. A request takes about 0.9 s. | D3 holds. Reading 33,000 photos in full is about 330 requests. |
| F11 | `changes/zone` works on the personal and on the shared zone: pages chain through the sync token, and a zone's current token returns nothing when nothing changed. | An idle pass costs one request per zone. |
| F12 | `resOriginalFingerprint`, identical to the resource's `fileChecksum`, is the byte `0x01` followed by the SHA-1 of a fixed Apple salt and then the file, for every kind of file (checked on nine downloads, a 2.9 GB video included). It is not the plain SHA-1 that Immich stores. | Every download can be verified before upload. An existing Immich library cannot be matched to iCloud by checksum alone. |
| F13 | Recently Deleted is an indexed list (`CPLAssetAndMasterDeletedByExpungedDate`); its records have `isDeleted = 1`, `isExpunged = 0` and a `trashReason`. | Deletions are read like any other list. |
| F14 | From a member's account the Shared Library is the same zone, reached through the `shared` database (its owner is the creator). Counts are identical from both accounts, and so are `contributors`, `isFavorite` and `isHidden` on 300 photos and on the full favourite and hidden lists; downloads work. `zones/list` gives no sync token there, a `records/query` response does. A request takes about 1.5 s. | One valid session of any member is enough to read the Shared Library, and its flags need no merging between accounts. The adapter looks for `SharedSync-` zones in both databases. |
| F15 | A master's record name is the fingerprint of its original (300 of 300 sampled, in three zones). A file present in a personal library and in the shared one has the same master name in both (2 of 100 sampled). | The same file is recognised across libraries before any download. A master name alone does not identify a photo, hence the library in D4. |
| F16 | Replaying `changes/zone` from the start does not scale: a personal zone of 3,800 photos returned over 90,000 records, nearly half of them tombstones, without reaching the end. A page can be empty while `moreComing` is true. | The first pass of a zone reads its indexed list and stores the zone's current token; the feed serves increments only. Paging follows `moreComing`, never the page size. |
| F17 | Indexed lists are newest first and end with a page that brings nothing new; a start rank far past the end returned the first page again. Index counts (`HyperionIndexCountLookup`) can disagree with the list: 62 against 7 for one Recently Deleted, 809 against 807 for favourites. | A list is complete when paging ends without error; counts are only informative. A removal needs the record itself to say so (`isDeleted = 1`), never an absence or a count. |
| F18 | Besides its photos, a personal zone holds a sparse `CPLAsset` (no master, `isSparsePrivateRecord`, `linkedShare*` fields) for each Shared Library photo: 34,700 in a zone of 7,800 photos. Photos shows exactly the assets that have a master, are neither deleted nor expunged, carry no `remappedRef` (a duplicate Photos merged into another) and are not a burst frame flagged `0x2` in `burstFlags`: the visible and hidden lists hold those, record for record (7,797 of 7,797). | Records from the change feed go through the same rule as the lists. |
| F19 | Several assets can share a master. Duplicating a photo in Photos adds an asset on the same original, which can then be edited or redated on its own; the frames of a burst share one too. | A photo is an asset (D4); its master is its original file. |
| F20 | Edits are rendered on the asset: `resJPEGFull` for a photo, `resVidFull` for a video, whose `resJPEGFull` is only a poster frame. A RAW master's own `resJPEGFull` is Apple's rendering of the RAW, not an edit. Slow-motion adjustments have no rendering. | The edited version comes from the asset alone. |
| F21 | Every shown asset has `assetDate` and `timeZoneOffset`; the date differs from the master's `originalCreationDate` when it was corrected in Photos (28 of 7,865). `locationEnc`, a binary plist (`lat`, `lon`…), is the place Photos shows: the file's GPS for 3,345, added in Photos for 58, removed for none. The caption is `extendedDescEnc` (86: 71 empty, 9 the path of an old import), the title `captionEnc` (1). | Date, place and caption are set from the asset on every photo; a caption that is only a file name or path is dropped. |
| F22 | Download URLs expire within hours (HTTP 410); looking the record up again gives a working one. `changes/zone` sends at most about 200 records per page whatever `resultsLimit` asks, and answers an unknown token with `BAD_REQUEST`. Reading a 7,800-photo personal zone through its lists takes 85 requests, about 4 minutes. | A download URL is renewed on failure, together with those of the files due after it that were read with it or before, one lookup of 200 records: files further on would expire again before their turn. A refused token leads to a full read. |
| F23 | On Immich 3.4, a date set through `PUT /assets` right after an upload can be replaced by the file's own when Immich extracts its metadata: 7 of 393 photos and videos kept the file's date or the UTC zone of a video. An XMP sidecar uploaded with the file is read before the file at every extraction, a forced one included: with it, the same 393 photos, imported again through a pass killed twice, all hold their date and local time, but for duplicates of F19 sharing one file. The locked folder has no stacks. | Date, place and caption travel in a sidecar with each upload; nothing is set afterwards. A hidden photo's files go to the locked folder side by side. |
| F24 | Photos' Recently Deleted shows the deletions of the personal library and of the Shared Library together: 61 on a member's iPhone, the 7 of the member's personal zone list and the 54 of the shared zone's, the same from both accounts. That personal zone's index announces 62; the other zones' indexes match their lists. | Each zone's list is read, the Shared Library's once; an index count is never trusted (F17). |
| F25 | icloudpd keeps file names in ASCII: it drops accents and symbols (`Crème™ brûlée.jpg` becomes `Creme brulee.JPG`, a typographic apostrophe or a non-breaking space goes too), often upper-cases the extension and adds a suffix of seven characters (`_QWR6OUZ`). Seen on a library of 44,000 photos it had downloaded, where these names made 470 photos look missing. | Matching a library another tool built compares names without accents or symbols, in any case. |
| F26 | pyicloud's trusted-device challenge is single-use: a code that Apple refuses spends it, and since pyicloud 2026.12.1 `validate_2fa_code` then raises `PyiCloudTrustedDeviceChallengeRequiredException`; the right code given next would be refused too, until a new one is asked for with `request_2fa_code`. A code sent by text message, or one already shown on a device (`use_existing_trusted_device_code`), keeps no such challenge: a refusal returns `False` and nothing new is sent. Checked on a real account with `auth`. | A spent challenge asks Apple for a new code; a plain refusal asks for the code again. |
| F27 | A sign-in started where an earlier one had stopped, its session directory holding what that attempt left, had the right code refused three times on a real account, though the device showed the prompt at once; the same account signed in at the first code from an empty directory. pyicloud starts from the cookies and tokens it finds in its directory before it asks for the password. | `auth` starts each sign-in from an empty directory beside the session, which takes the session's place only once Apple trusts it: a sign-in that fails, or is stopped, leaves the session as it was. |
| F28 | When Apple wants an account to accept new iCloud terms, pyicloud raises `PyiCloudAcceptTermsException` at sign-in rather than accept them, unless asked to. Seen on a real account. | The tool never accepts terms for a person: `auth`, and a pass that meets it, say so, and the person accepts them on one of their devices or at icloud.com. |
| F29 | pyicloud asks for a code as soon as Apple accepts the password, inside the constructor of `PyiCloudService`, and with a trusted device that request can wait until the person allows the sign-in on it; not allowed, Apple sends a text message after about 30 seconds. After several sign-ins in a short time Apple sends no code for a while, and asking fails. Checked on a real account, with `auth` and from the status page. | Signing in defers the request until the code is asked for; the status page asks on a thread of its own (D21). A request that fails ends the sign-in, with a word to wait a few minutes. |
| F30 | `contributors` holds everyone who added a copy of the photo: when identical copies are merged in Photos' Duplicates, the other person joins the list, three in all at the most seen. Its order does not say who took the photo: of 212 shared photos with two contributors, judged by the camera model and who used that phone then, the first took 132, the second 21, neither 56, and 3 stayed unknown. Nor does it say who shared it first: in 12 merges tried on a real library, its creator came first each time, 6 of them for photos only someone else had shared. The order of the others varied, and one older photo has the creator second. The order is the same from two accounts. | A photo several people shared goes to the first of them with an account: a fixed rule, not a guess at who took it (D6). |

F10 to F13 and F18 to F22 were checked from the account that created the Shared Library, F14 from
the other member's, F23 on throwaway Immich and Noodle Gallery servers, F24 from both, F30 on
another library, from its creator's account.

## 4. Goals and non-goals

**Goals**

- N Apple accounts mapped to N Immich users, with at most one Shared Library between them.
- New photos reach Immich within one polling interval, or on demand.
- Faithful import: originals, Live Photos, edited versions (stacked), RAW+JPEG pairs, captions,
  dates and locations corrected in Photos.
- Works on stock Immich; uses shared spaces when the server is Noodle Gallery.
- Safe by default, observable, and tested without an Apple account.

**Non-goals**

- Writing anything to iCloud, or syncing changes made in Immich back.
- iCloud *Shared Albums* (the older shared streams): a different feature.
- Album sync in the first version. Albums are curated in Immich.
- Mirroring favourites between Immich users.
- Accounts with Advanced Data Protection: Apple disables web access to their photos.
- Being a backup. It is a bridge between two systems that each need their own.

## 5. Decisions

| # | Decision | Rationale |
| --- | --- | --- |
| D1 | New repository, Python ≥ 3.12, English code and docs. | The iCloud ecosystem (login, 2FA, CloudKit quirks) is in Python. |
| D2 | iCloud is reached through a narrow, **read-only port** (`ICloudPhotos`, one per Apple account): list its libraries, read a library's photos changed since a cursor (all of them without one), download a file checked against its fingerprint; Recently Deleted joins with deletions. It speaks photos, not CloudKit records: the adapter decodes the records, the rules never see them. | One place to swap the transport; the "never writes to iCloud" guarantee is structural (the port has no write method) and enforced by a test over every request the adapter can emit. |
| D3 | The first adapter uses pyicloud for login and session, and issues its own CloudKit queries on that session. | F7, F8, F9. The queries are small (zone list, record query with paging, lookup); owning them gives control over the requested keys. |
| D4 | A photo's identity is its **library and asset record name**, never a file path. The library is `personal:<account>` or `shared:<zone>`. Its master's record name, the fingerprint of its original (F15), identifies the file across libraries. | Paths change when a photo moves between libraries or when a downloader changes its naming; record names do not. Several photos can share a master (F19). Every account has a personal zone named `PrimarySync`, and the shared zone is the same whichever member reads it. |
| D5 | **No permanent staging copy.** A resource is downloaded to a temporary directory, verified against its iCloud fingerprint (F12), uploaded, then removed. | The disk need is the largest file in flight, not a second copy of the library. |
| D6 | The owner of a shared-library photo is its **contributor** (F2–F4); of several, the first with an account here (F30). The owner is set once, at import; while an account's id is still unknown, a photo with an unknown contributor listed before a known one waits, so that the owner does not depend on which account was read first. Optional `owner_rule`s by camera make and model override it; photos of an unconfigured participant go to `fallback_owner` or are skipped. A personal-library photo always belongs to its account. | Zero configuration for the common case; rules cover a shared camera whose card is always imported by the same person. |
| D7 | Shared-library photos are published to a **target**, `space:<name>` (Noodle), `album:<name>` (Immich and Noodle) or `none`; the space or album found on the server for it is its destination. Each photo is published **once**: removing it from the destination in Immich is respected. | Immich has no shared space; a shared album is the closest it offers. |
| D8 | **Hidden** photos are uploaded hidden and moved to the locked folder (`[hidden] mode = "lock"`, default), or not uploaded at all (`"skip"`). They are never published. The locked folder has no stacks: a hidden photo's files go there side by side, and the video of a Live Photo stays hidden, linked to its still. A photo hidden after its import goes to the locked folder, which takes it out of any album or space; one shown again in Photos stays there (R5). | A hidden photo must not be visible, even for an instant. |
| D9 | **Favourites** go from iCloud to Immich. The state keeps each photo's flags as last applied, and only a change between two iCloud states is applied, so a favourite set in Immich survives. A locked photo's favourite is only recorded. | iCloud is not the only place where people favourite. |
| D10 | **Deletions are off by default.** `[deletions] mode = "trash"` moves photos found in iCloud's Recently Deleted to Immich's trash, under the guards of §8. | A public tool that removes photos must be opted into. |
| D11 | Every step is **plan, then apply**: a pure function builds a plan from the iCloud state and the local state; `--dry-run` prints it; apply executes it item by item. The plan says, photo by photo, what a pass will attempt; what only a download can tell (a file Immich already holds) is settled while applying. | The rules are testable without network, and a dry run shows what a real run would do. |
| D12 | State is one SQLite file with numbered migrations. | Single process, no server to run. |
| D13 | One process, one run at a time: a scheduler (interval and weekly full reconcile), a worker, and an HTTP thread. `run` does a single pass, for cron and systemd timers; `daemon` keeps running. | Docker users get a daemon; nobody needs a second process to see the status. |
| D14 | The HTTP API is built on the standard library; it listens on `127.0.0.1` and requires a bearer token as soon as it listens elsewhere. It serves a status page: one HTML file in the package, its script and style inline, with no framework and no build step. The page holds no data: it reads the API from the browser, with the token the browser keeps, and its content security policy lets it run its own script and reach this API only. | Six endpoints do not justify a web framework and an event loop next to a synchronous worker. A page that only reads the API needs no server-side rendering, and leaves the token with whoever has it. |
| D15 | Notifications are **outbound webhooks** (JSON). | Home Assistant, ntfy, Apprise and chat tools all accept one; no integration to maintain. |
| D16 | Configuration is one TOML file validated at start-up. Secrets are never written in it: each one comes from a file (`*_file`) or an environment variable (`*_env`). `check` prints the effective configuration with secrets masked. | Docker secrets and systemd credentials both work; the file can be pasted into a bug report as is; a typo fails at start, not at 3 a.m. |
| D17 | Stock Immich is a first-class target, tested in CI against a real server, as is Noodle Gallery. | A mode the author does not run daily only stays working if CI runs it. |
| D18 | MIT licence. | The licence of the two iCloud libraries; the tool talks to Immich over HTTP and embeds none of its code. |
| D19 | Supported servers: Immich from 3.4 to 4.x, and the Noodle Gallery releases built on them. Any other version is refused at start-up. The client makes the same calls to all of them. | What CI tests is what is supported: one release of each major version, with the database it comes with; a new major version gets its own CI job before it is accepted. Two major versions at once let the tool be updated first, the server next. |
| D20 | `reconcile` compares iCloud with Immich **without downloading a file**: every library is read in full, every asset of each account is listed (the locked folder is out of reach, R5). Assets are listed through the search's `filter`, trash included, and its `cursor`, which every supported version takes; those of a partner shown in the timeline come with them, and are left to the partner, whose key alone can change them. A file is matched by its size, then its name (the same stem, or one that starts with its original's, as other tools name edits and Live Photo videos; accents and symbols dropped, F25), then the closest date; one Immich has not sized yet, by its name. A photo is found when its original is, in whichever account holds it, in the trash too: one deleted in Immich stays deleted. One a pass imported whose original's asset no account lists any more is gone, not missing, as a pass never uploads an original again: deleted in Immich, or in the locked folder when the state says it went there. One adopted on an asset still listed, one whose account is no longer configured, and one the tool trashed that Photos brought back stay missing. `--adopt` records the photos found as imported in that account, and the Shared Library ones as published, with no flag applied yet: the next pass applies Photos' favourites (D9: adding, never removing) and hiding. It writes the local state only. | Fingerprints are not Immich checksums (F12). A library another tool built has to be followed, not imported again: a copy in another account, or a second publication, would undo its work. |
| D21 | **Signing in from the status page**, off unless a second token is set (`[api] sign_in_token_file` or `_env`): the steps of `auth` in requests, the password, then the code, each answered at once. Only the sign-in token reaches the sign-in endpoints, and it reaches all the main token does, so read-only clients keep the main one. The page still holds no data (D14): the password goes from the form to the API and on to Apple, never kept; the Apple ID stays in the configuration and is in no answer. The form shows only in a secure context (HTTPS, or the page opened on this machine): TLS is left to a reverse proxy. A sign-in works in `sessions/<account>.signing-in`, as `auth` does (F27), and takes the session's place once Apple trusts it. It waits for its code ten minutes at most, and ends once signed in, refused, given up, replaced by a new password, out of time, or when the daemon stops. A pass and a sign-in never share an account: a sign-in is refused while a pass reads it, and a pass skips an account whose sign-in waits for its code, as an expired one (§8.3). Asking Apple for a code can wait for the person's device (F29), so it runs on its own thread, followed by the page. Three refused passwords hold an account back for fifteen minutes. A sign-in asks for no pass; it leaves the moment it succeeded in the session, so the status shows the account signed in until the next pass reads it, whether it signed in here or with `auth`. `#sign-in=<account>` in the page's address opens that account's sign-in, when it has to sign in. A prompt already on the person's devices stays when a sign-in ends: Apple offers no way to withdraw it. | A session ends every few weeks (R2), for each person of the household: signing in should not need a shell on the server. A token kept apart keeps that power away from the clients that only read. |

## 6. Architecture

```mermaid
flowchart LR
  subgraph apple [iCloud]
    P1[Personal library<br>account A]
    P2[Personal library<br>account B]
    S[Shared library]
  end
  subgraph tool [immich-icloud-sync]
    IC[iCloud port<br>read-only]
    PL[Planner<br>pure rules]
    AP[Applier]
    ST[(State<br>SQLite)]
    SCH[Scheduler]
    API[HTTP API<br>metrics]
    NT[Webhooks]
  end
  subgraph server [Immich or Noodle]
    UA[User A]
    UB[User B]
    D[Space or<br>shared album]
  end
  P1 --> IC
  P2 --> IC
  S --> IC
  IC --> PL --> AP
  PL <--> ST
  AP --> UA
  AP --> UB
  AP --> D
  SCH --> PL
  API --> SCH
  AP --> NT
```

| Package | Role |
| --- | --- |
| `config` | TOML model, validation, secret loading |
| `icloud` | The port, its photo model, the pyicloud-backed adapter |
| `immich` | HTTP client, version guard, start-up checks (keys, permissions, destination, trash) |
| `rules` | Pure decisions: owner, import plan, flag changes, publication, deletions, reconciliation |
| `sync` | One pass: runs the steps in order, applies plans, writes the run report |
| `state` | SQLite access and migrations |
| `daemon` | Scheduler, signals, the daemon's loop |
| `api` | HTTP endpoints, the status page and Prometheus metrics |
| `notify` | Webhook delivery, rate limiting of repeated alerts |
| `cli` | `run`, `daemon`, `auth`, `check`, `status`, `trigger`, `accept-deletions`, `reconcile` |

### One pass

1. **Sessions.** Each account's iCloud session is validated. An expired one is reported once a day
   and its account is skipped.
2. **Read.** For each zone, records changed since the stored cursor; the first pass of a zone reads
   its indexed list instead and stores the zone's current cursor (F16). The weekly pass reads every
   record to catch what a change feed can miss. The Shared Library is read once, through any member
   with a valid session (F14).
3. **Import.** For each new photo: decide the owner, download, upload original, Live Photo video,
   edited version and second original, each with a sidecar giving its caption, date and place
   (F23), and stack them. A file Immich already holds is reused, not duplicated. A new photo taken
   before `[import] since` is left out.
4. **Flags.** Apply the favourites and hiding changed in Photos since they were last applied; a
   refusal keeps the cursor, like a failed import.
5. **Publish.** Shared-library photos not yet published go to the destination.
6. **Deletions** (if enabled). Plan, check the guards, trash.
7. **Report.** Store the run, update metrics, send webhooks.

A photo moved from a personal library to the shared one leaves the first and appears in the second
under the same master record name (F15). Its upload returns the asset Immich already holds, which
the new record then refers to; the deletion step never trashes a file still referenced by a live
record.

## 7. Configuration

```toml
data_dir = "/data"             # state and iCloud sessions; default: $XDG_DATA_HOME/immich-icloud-sync

[immich]
url = "http://immich-server:2283"

[[account]]
name = "alice"                 # part of the identity of the account's photos: never rename it
apple_id = "alice@example.com"
immich_api_key_file = "/run/secrets/immich_alice"

[[account]]
name = "bob"
apple_id = "bob@example.com"
immich_api_key_env = "IMMICH_API_KEY_BOB"

[shared_library]
target = "space:Family"        # "album:Family" on stock Immich, or "none"
fallback_owner = "alice"       # photos of a participant with no account here; omit to skip them

[[owner_rule]]                 # optional: overrides the contributor
make = "Canon"
model = "EOS R6"
owner = "alice"

[schedule]
interval = "15m"
full_scan = "Sun 03:30"

[import]
since = "1 year"               # or a date, 2026-01-01; omit to import every photo
videos = true
live_photo_videos = true
edited_versions = true

[hidden]
mode = "lock"                  # or "skip"

[deletions]
mode = "off"                   # or "trash"
window_days = 30
brake = 200
personal_delay = "15m"

[api]
listen = "127.0.0.1:8787"
token_file = "/run/secrets/api_token"

[[notify]]
url = "https://example.com/hooks/photos"
events = ["session_expired", "run_failed"]   # and "brake_engaged" with deletions
```

The state file and the iCloud sessions live in `data_dir`. `auth <account>` is the only interactive
command: it asks for the Apple password and the 2FA code, and stores the session, never the password.
With a sign-in token, the status page does the same through the API (D21).
Every setting is described in [configuration.md](configuration.md).

## 8. Safety invariants

Each one is backed by at least one test named after it.

1. **Nothing is written to iCloud.**
2. **Nothing is permanently deleted from Immich.** Deletions go to the trash, and only if the
   server's trash is enabled and keeps items longer than the tool needs to bring one back.
3. **An incomplete read removes nothing.** With an expired session or a failed query, the pass
   still imports, and trashes only in the libraries it read in full: a deletion in a library it
   could not read waits. A removal never follows from an absence: a favourite is removed, or a
   photo trashed, only when its own record says so (F17). A photo moved back from the Shared
   Library to a personal library that cannot be read meanwhile is trashed, then comes back when
   that library is read, as Immich answers its upload with the trashed asset.
4. **A hidden photo is never visible**, at any point of its import.
5. **Deletions are bounded.** Only photos imported within `window_days` are trashed, older
   ones are kept; more than `brake` deletions in 24 hours stops them all until a human accepts; a
   personal-library deletion waits `personal_delay`, the time for a moved photo to show up in the
   shared library.
6. **A photo removed from the destination in Immich is not published again.**
7. **A pass can stop anywhere.** The next one converges without duplicates.
8. **Secrets never reach logs, API responses or webhooks.**

## 9. HTTP API

| Method and path | Purpose |
| --- | --- |
| `GET /` | The status page, without the token |
| `GET /healthz` | Liveness |
| `GET /api/v1/status` | Per account: session state, last successful read; last and next run; brake state; pending deletions |
| `GET /api/v1/runs?limit=` | Recent run reports |
| `GET /metrics` | Prometheus text format |
| `POST /api/v1/sync` | Trigger a pass now (`{"full": true}` for a reconcile). A trigger during a pass queues exactly one more. |
| `POST /api/v1/deletions/accept` | Release the brake for the pending deletions |
| `POST /api/v1/accounts/<account>/sign-in` | With the sign-in token: the password; signs in, or waits for a code (D21) |
| `GET /api/v1/accounts/<account>/sign-in` | With the sign-in token: where that sign-in stands while Apple is asked for a code |
| `POST /api/v1/accounts/<account>/sign-in/code` | With the sign-in token: the two-factor code of the sign-in that waits for it |
| `DELETE /api/v1/accounts/<account>/sign-in` | With the sign-in token: gives up the sign-in that waits |

`SIGUSR1` and `immich-icloud-sync trigger` do the same as `POST /api/v1/sync`.

A webhook body: `{"event": "session_expired", "account": "bob", "at": "...", "message": "..."}`.

## 10. Testing

- **Rules**: unit tests on pure functions, over photos built for each case.
- **Adapters**: the iCloud adapter against recorded HTTP exchanges, anonymised; the Immich client
  against a stubbed transport, and against real servers through a contract suite.
- **Integration (CI)**: a full pass from the fake iCloud into real Immich and Noodle Gallery
  containers, then assertions through their APIs. No Apple account in CI.
- **Fakes** live in `tests/`. The fake iCloud implements the port. There is no fake Immich: it would
  drift from the real API, which the contract suite checks instead.
- **Real iCloud**: [a checklist](releasing.md#real-icloud-checklist) run by hand before each
  release, never automated.
- **Gates**: `ruff`, strict type checking, `pytest` with full coverage, enforced on `rules`.

## 11. Relation to the private tool it replaces

This project grows out of a private tool that has run the same sync for one household. It keeps the
behaviour and the test cases, not the code: the private tool identifies photos by downloaded file
path and reads icloudpd's logs; this one identifies them by record.

| Kept as behaviour | Left behind |
| --- | --- |
| Plan-then-apply steps and their guards | One-off migration commands (legacy archive, Mac Photos database matching, date repair) |
| Deletion rules: window, brake, personal delay, rescue of a file still in use | The permanent staging copy and the log parsing |
| "Only apply the difference between two iCloud states" | The device table as the main owner rule |
| Publish once, hidden never published | Hard-coded accounts, space name and notification target |
| Reuse of a file Immich already holds | Mirrored favourites between users |

## 12. Risks and open questions

| # | Risk | Mitigation |
| --- | --- | --- |
| R1 | The iCloud web API is private and can change. | One adapter behind a port; recorded fixtures make a change visible; pyicloud is a shared dependency with an active community. |
| R2 | A session expires every few weeks and only a human can renew it. | Expiry is detected, announced once a day, and blocks nothing but its own account's reads and every removal. The person can sign in again from the status page (D21). |
| R3 | Immich's API changes between major versions. | CI runs against the supported versions; the client declares the versions it accepts and refuses others at start-up. |
| R4 | A bug in a tool that trashes photos. | Deletions off by default, §8, dry run. |
| R5 | A locked photo cannot be read with an API key. | Un-hiding and trashing a locked photo, and stacking an edit made after it was locked, are left to its owner: the photo stays locked and the pass says so. |

Open questions:

- **Q3** How does a moved photo leave its personal zone: a tombstone, a Recently Deleted entry, or
  both? The tombstones of F16 suggest the first; the private tool has seen the second. It matters
  less than it did: a photo trashed before its shared copy shows up comes back when that copy is
  imported, since Immich answers its upload with the trashed asset, which is then restored; so
  `personal_delay` is short, one interval.

## 13. Milestones

| # | Content | Done when |
| --- | --- | --- |
| S1 | Spike: does the web API give the contributor? | Done (F2–F5). |
| S2 | Spike: pyicloud login and record queries, personal and shared zones, both members, change feed. | Done (F10, F11, F13 to F17). |
| S3 | Spike: match `resOriginalFingerprint` to Immich checksums. | Done (F12): not by checksum. An existing library is matched by file size and name instead (D20). |
| M1 | Skeleton: config, state, Immich client, CI with real servers; dry-run import plan of a personal library from a fake iCloud. | `run --dry-run` prints a correct plan. |
| M2 | Personal library for real: iCloud adapter, `auth`, change feed, download and verification, upload, stacks, hidden photos; dates and locations checked against real records. | Done: 393 photos imported byte for byte, a pass stopped by hand resumed, the next pass does nothing. |
| M3 | Shared library: owner, destination (space and album), moved photos. | Done: 180 shared photos of two members imported to their contributor and published to a space, the next pass doing nothing. |
| M4 | Flags, deletions and edits made again or undone in Photos, with every guard. | Done: §8 covered by tests; an edit redone goes on top of its stack, one undone puts the original back on top, old edits stay below. |
| M5 | Daemon, API, metrics, webhooks, Docker image. | Done: the container runs passes on schedule and on request, and answers `status`. |
| M6 | Switch-over from the private tool: `reconcile` on the library it built, `--adopt`, dry runs beside it, then cut over. | `reconcile` explains every difference; after the cut-over, passes import new photos only, without a copy. |
| M7 | First public release: README, user docs, PyPI and container image. | — |

This project is independent and not affiliated with Immich, FUTO, Noodle Gallery or Apple.
