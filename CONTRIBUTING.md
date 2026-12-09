# Contributing

Thank you for your interest in contributing!

## Quick Start

```bash
# Install uv if needed
curl -LsSf https://astral.sh/uv/install.sh | sh

# Setup
uv sync --all-extras

# Install poe globally (optional)
uv tool install poethepoet
```

## Available Commands

View all available tasks:
```bash
poe --help
```

## Suppression Comments

Use a suppression comment only when a real fix is not reasonable. Put the
directive first, then two spaces, a second `#`, and a plain-English reason.
Suppressions must always name the specific rule they silence. Use this format
for ty ignores and Ruff `# noqa` comments:

```python
value = upstream_value  # ty: ignore[invalid-assignment]  # The upstream package does not provide this type.
name = value  # noqa: F841  # This local value is required by the example.
```

Keep the explanation specific to the code and do not use unexplained or
file-wide suppressions. Ty does not honor coded mypy-style
`# type: ignore[code]`; use `# ty: ignore[rule]` instead.

## GitHub Actions

Reference GitHub Actions by exact release tag. The
`.github/workflows/actions.lock` file pins those tags to commit SHAs.
Run `gh actions-lock` (or `gh actions-lock --no-narrow` to keep an existing ref)
to update the lockfile, then commit the workflow and lockfile changes together.
See GitHub's
[workflow dependency lockfiles documentation](https://docs.github.com/en/actions/concepts/security/workflow-dependency-lockfiles).

## 🚀 Releasing

This project uses [`semantic-pr-release-drafter`](https://github.com/airbytehq/semantic-pr-release-drafter) for automated release management. Merging to `main` publishes the release automatically, which triggers the PyPI publish. Running the Release Drafter workflow manually via `workflow_dispatch` only refreshes the draft — it can then be published by hand from the [releases page](https://github.com/airbytehq/fastmcp-extensions/releases).

ℹ️ For more detailed instructions, please see the [Releasing Guide](https://github.com/airbytehq/semantic-pr-release-drafter/blob/main/docs/releasing.md).
