## What and why

<!-- The problem, the resulting behaviour, and the issue it closes, if any. -->

## Validation

<!-- How you validated the change: the `bash scripts/check.sh` result, with the operating system and Python version it ran on. -->

## Limitations

<!-- What this change does not cover. -->

## Checklist

- [ ] An issue was agreed first, if the change is in the "open an issue first" list of CONTRIBUTING.md.
- [ ] `bash scripts/check.sh` passes on macOS or Linux, and CI is green.
- [ ] New behaviour and fixed bugs have tests that fail without the change.
- [ ] User-facing changes are in the "Unreleased" section of CHANGELOG.md and in the relevant docs.
- [ ] `ruff format` ran only on the changed files.
- [ ] Commits follow the commit style in CONTRIBUTING.md.
- [ ] This change alters what the model sees: yes / no (prompts, tools, orchestration, routing or context).
- [ ] No credentials, personal paths or real session data appear in code, fixtures, logs or this description.
