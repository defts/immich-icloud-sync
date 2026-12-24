# Contributing

How the project is worked on, by its maintainer, by contributors and by coding agents
([AGENTS.md](AGENTS.md) points here).

## Before you start

- A fix: open a pull request. Anything larger: open an issue first, to agree on the need before the
  code.
- Read [the design](docs/design.md): its non-goals (§4), decisions (§5) and safety invariants (§8).
  A change that contradicts a decision updates the design in the same pull request.

## Set up

Needs [uv](https://docs.astral.sh/uv/), GNU Make, and Docker for the integration tests.

```sh
uv sync
make                              # lint, types, unit tests with full coverage
make integration SERVER=immich-4  # contract and pass tests against a throwaway server
make integration SERVER=noodle-6  # the same against Noodle Gallery; immich-3 and noodle-5 too
make server-down SERVER=immich-4  # remove a throwaway server
```

The integration tests create users with a fixed password on the server they are given: never point
them at a server that matters. Development runs on the oldest supported Python (`.python-version`),
so that nothing newer slips in; CI runs every supported version.

## How the code is written

- **Plan, then apply.** A rule is a pure function in `rules/`, from the iCloud state and the local
  state to a plan. Only the adapters, `icloud/` and `immich/`, touch the network.
- **The iCloud port has no write method.** Never add one.
- **Every invariant of design §8 keeps a test named after it.**
- **Typed**, mypy in strict mode, and ruff for the rest.
- **The status page** is one HTML file, `api/page.html`, its script and style inline: no framework,
  no build step, no data of its own. It reads the API like any client; its text goes through
  `textContent`, never `innerHTML`.
- **Small modules with one job.** No dead code, no option nobody asked for.
- **English** in code, comments, docs and commits.

## Tests

- Coverage stays at 100 %: what the code does, a test shows.
- A test's name says what it shows: `test_a_photo_held_by_another_account_is_found_there`.
- No test needs an Apple account. iCloud is a fake that implements the port
  (`tests/fakes/icloud.py`); the adapter is tested on recorded exchanges, anonymised.
- Unit tests answer for Immich through a stubbed transport. Every behaviour of Immich the tool
  relies on has a contract test in `tests/integration/test_contract.py`, run against Immich and
  Noodle Gallery in CI.

## What a change brings along

| Change | Also |
| --- | --- |
| A setting | Its validation, its line in `check`, [configuration.md](docs/configuration.md), [examples/config.toml](examples/config.toml). |
| A call to Immich | Its permission in `immich/preflight.py` and in the list of [configuration.md](docs/configuration.md#account-one-per-apple-account); a contract test. |
| The state | A migration at the end of `MIGRATIONS` in `state/migrations.py`; never edit a released one, so that states written by earlier releases still open. |
| A command | The README's table, [running.md](docs/running.md), the `cli` row of design §6. |
| A server version | A CI job first (design D19), then the image in the `Makefile` and the versions `immich/preflight.py` accepts. |
| Something learnt about iCloud | A finding in design §3 that says how it was checked; an anonymised fixture when it comes from a real response. |
| Anything a user sees | The docs, which say how things are now, briefly: history stays in git. |

## Personal data

None, anywhere: not in fixtures, tests, docs, commits, issues or pasted logs. Before committing a
real response, replace Apple IDs, names, record names, host names, addresses and places. `check`
masks secrets but shows Apple IDs: take them out before pasting it.

## Commits and pull requests

- [Conventional commits](https://www.conventionalcommits.org): `feat:`, `fix:`, `docs:`, `test:`,
  `chore:`. A change that breaks a configuration, a state or a command takes a `!` (`feat!:`):
  release notes are generated from the commits.
- One change per pull request, `make` passing. CI runs the integration tests too.
- No attribution lines for tools (`Co-authored-by`, "Generated with"). Whatever helped write it,
  you answer for the change: you ran it, and you understand it.

## Python versions

- The minimum is the oldest Python still maintained upstream. It is dropped at its end of life, in
  a `feat!:` change.
- A new Python joins the CI matrix when it is released.
- The container image runs the newest stable Python whose dependencies publish wheels.

## Security

Report a vulnerability privately: see [SECURITY.md](SECURITY.md).
