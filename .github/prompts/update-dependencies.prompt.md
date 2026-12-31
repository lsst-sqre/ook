Update the project's dependencies by running these steps:

1. Run `make update`. It moves the packages in `uv.lock` and the prek hooks to the newest releases that are at least seven days old, except for the packages in `UV_COOLDOWN_EXEMPT` in the `Makefile`, which move to their newest release. If it stops with "No solution found", or moves a package back to a release that is older than the one the project needs, follow "When the wait blocks a release you need" in [docs/dev/development.rst](../../docs/dev/development.rst).
2. Do not edit the `uv` version in the workflows or the `Dockerfile`: `make update` sets it with `scripts/update-uv-version.sh` (see [uv-version-sync-prompt](uv-version-sync.prompt.md)).
3. Run `nox` to ensure linting, type checking, and tests pass.
4. If nox from previous step completed successfully, commit the changed files with a message: "Update dependencies to latest versions".
