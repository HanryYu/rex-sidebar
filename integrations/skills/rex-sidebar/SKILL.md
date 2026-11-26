---
name: rex-sidebar
description: Show or hide the Rex workspace sidebar, configure project commands, and open a project terminal in the current coding-agent pane.
---

# Rex Sidebar

`rex-sidebar` operates on the pane that launched this coding agent. If it cannot resolve that pane, report the error. Don't fall back to a focused tab, pass a local pane ID through SSH, select another client, or restart Rex.

Show or hide the sidebar without sending input to the conversation:

```sh
printf '%s\n' '{"type":"show"}' | @REX_SIDEBAR_CLI@ request
printf '%s\n' '{"type":"hide"}' | @REX_SIDEBAR_CLI@ request
```

Open a terminal in the current checkout:

```sh
printf '%s\n' '{"type":"open-terminal"}' | @REX_SIDEBAR_CLI@ request
```

Discover commands with `@REX_SIDEBAR_CLI@ scripts --cwd "$PWD" discover`. Read the candidate files and project docs. Discovery never runs commands. Preserve existing selections and save the full list with `@REX_SIDEBAR_CLI@ scripts --cwd "$PWD" set --revision REVISION`, using `project.revision` from discovery. Standard input is one JSON object: `{"scripts":[{"name":"Build","command":"./scripts/build.sh","cwd":"."}]}`. Use the actual command and a checkout-relative working directory. On a revision conflict, rediscover and reconcile rather than overwriting someone else's selection.

Don't run a command just to discover or configure it. Use the sidebar's Run confirmation or an explicit user request. Task previews show combined stdout/stderr. `Esc` or `q` closes the preview without stopping the task. Use `rex __internal skill` for other Rex operations.
