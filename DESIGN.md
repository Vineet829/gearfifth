# Working with Gear Fifth

Use Gear Fifth from the [terminal or desktop](docs/FRONTENDS.md), from
[VS Code](editors/vscode/README.md), or in an [ACP editor](docs/ACP.md).
The available controls depend on the client.

## Choose a mode

| Mode | Use it to |
| --- | --- |
| Plan | Explore a project and ask questions before editing. |
| Build | Edit files, run commands and check the results. |
| [TDD](docs/TDD.md) | Make a change with a failing test and verify it against the project suite. |
| [Docs](docs/DOCS_MODE.md) | Ask questions about a document folder and follow the sources. |

## Decide when to intervene

Choose [Ask, Auto or Sandbox](docs/ISOLATION.md) before a task. Ask and Auto
run commands on the host. Use Sandbox on a supported system when you need
operating-system restrictions. Review the [known limits](docs/KNOWN_LIMITS.md)
before running code from an unfamiliar project.

During a task, use **Activity** to review a step, pause work or set a rule.
Open **Changes** to check the edits. For example, after a failed test you can
review the failure, send a correction and inspect the next diff.

## Keep or revisit work

- [Resume a session or export it](docs/EXPORT.md).
- [Restore files or try another approach](docs/UNDO.md). Check what a
  restore covers before you rely on it.
- [Manage background commands](docs/BACKGROUND_JOBS.md) that may continue
  after you close the client.

For supported integrations, see [client and extension interfaces](docs/ARCHITECTURE.md).
