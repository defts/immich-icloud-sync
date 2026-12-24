# Releasing

For the maintainer. A tag `v<version>` publishes everything: the container image to ghcr.io, the
wheel and sdist to a GitHub release, and the same to PyPI through trusted publishing. PyPI trusts
the repository's `pypi` environment only, and that environment takes tags `v*` only.

```mermaid
flowchart LR
  C[main green] --> R[Real-iCloud checklist] --> V[Version bumped] --> T[Tag pushed] --> P[ghcr.io, GitHub, PyPI]
```

## Real-iCloud checklist

CI never reaches iCloud: this list is run by hand on the commit to release, with Apple accounts of
your own, against a throwaway server (`make server SERVER=noodle-6`), never one that matters.

1. A configuration with two accounts if you have them, `since = "3 weeks"`, a space as target,
   deletions in the trash.
2. `check`, then `run --dry-run`: the plan shows what Photos shows for those three weeks.
3. `run`, stopped by hand in the middle, then `run` again: every photo imported once.
4. `run` once more: nothing to do.
5. In the server, against Photos: each photo in its owner's account, with its bytes, date, place and
   caption; edits on top of their stack; Live Photos playing; hidden photos in the locked folder;
   shared photos in the space.
6. In Photos, favourite a photo, hide one, delete one; then `run`: each change is followed.
7. `reconcile`: nothing missing.
8. `status`: the last pass went well.

## Version and tag

While the version is 0.x: `minor` when a commit since the last release is a `feat`, `patch`
otherwise.

```sh
uv version --bump patch                          # pyproject.toml and uv.lock
v=$(uv version --short)
git commit -am "chore: release $v"
git tag -m "immich-icloud-sync $v" "v$v"         # a message: git may sign tags
git push origin main "v$v"
```

The workflow refuses a tag that is not the version in `pyproject.toml`.

## After

- The GitHub release is there, marked pre-release, its notes generated from the commits.
- [PyPI](https://pypi.org/project/immich-icloud-sync/) shows the version.
- `docker run --rm ghcr.io/defts/immich-icloud-sync:<version> --version` prints it.
- The image or PyPI, if it failed, is published again with **Run workflow** on the tag.
