Update the project's dependencies by running these steps:

1. Run `make update`. It moves the packages in `uv.lock` and the prek hooks to the newest releases that are at least seven days old, except for the packages in `UV_COOLDOWN_EXEMPT` in the `Makefile`, which move to their newest release.
2. Do not edit the `uv` version in the workflows or the `Dockerfile`: `make update` sets it with `scripts/update-uv-version.sh` (see [uv-version-sync-prompt](uv-version-sync.prompt.md)).
3. Run `nox` to ensure linting, type checking, and tests pass.
4. If nox from previous step completed successfully, commit the changed files with a message: "Update dependencies to latest versions".
