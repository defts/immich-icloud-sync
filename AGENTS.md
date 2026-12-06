# immich-icloud-sync — notes for agents

One-way sync from iCloud Photos to Immich and Noodle Gallery, built around the iCloud Shared Photo
Library. **Read [docs/design.md](docs/design.md) first**: scope, decisions (§5), safety invariants
(§8) and milestones (§13) live there.

## This repository is public

- English everywhere: code, comments, docs, commit messages.
- No personal data, ever: names, Apple IDs, hosts, IP addresses, real record names. Fixtures taken
  from real responses are anonymised before they are committed.
- No AI attribution in commits or pull requests.
- Conventional commits (`feat:`, `fix:`, `docs:`, `test:`).

## How the code is written

- Python 3.12 or later, `src/` layout, fully typed.
- **Plan, then apply.** A rule is a pure function from the iCloud state and the local state to a
  plan; only adapters touch the network. A rule ships with its unit tests.
- No test needs an Apple account. Integration tests run against real Immich and Noodle Gallery
  servers, never against iCloud.
- Small modules with one job; no dead code, no option nobody asked for.

## What must stay true

- The iCloud port has no write method. Never add one.
- Every invariant of design §8 keeps a test named after it.
- Deletions are off by default.
- A change that contradicts a decision of the design updates `docs/design.md` in the same commit.

## Docs

The docs state how things are now, briefly. History is in git.

## Scratch

`.scratch/` is ignored by git: spikes and one-off scripts go there. Secrets and sessions never
enter the repository, not even there.
