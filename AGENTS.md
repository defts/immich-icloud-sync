# immich-icloud-sync — notes for agents

One-way sync from iCloud Photos to Immich and Noodle Gallery, built around the iCloud Shared Photo
Library. Read, before any change:

1. [CONTRIBUTING.md](CONTRIBUTING.md): how the code is written and tested, and what each kind of
   change brings along. Its rules are yours.
2. [docs/design.md](docs/design.md): scope, decisions (§5), safety invariants (§8), milestones
   (§13).
3. [docs/releasing.md](docs/releasing.md), before a release.

## For agents

- This repository is public: no personal data, ever, and no attribution lines in commits or pull
  requests.
- A real server or a real Apple account is touched only when the person you work for says so;
  trials run on a throwaway server (`make server`).
- `.scratch/` is ignored by git: spikes and one-off scripts go there. Secrets and sessions never
  enter the repository, not even there.
