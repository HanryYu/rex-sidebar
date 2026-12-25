# Rex Sidebar

Rex Sidebar adds a right-hand workspace pane to a coding agent's [Rex](https://www.superlogical.com/rex) tab. The agent stays in its original terminal. The sidebar opens Git changes, commit history, GitHub pull request checks and review comments, live subagent progress, a project terminal or editor, companion `terminal-browser` / `terminal-phone` views, interactive or background project scripts, and live task logs. A single Ratatui binary renders the sidebar, Changes, Pull Request reviews, subagent checklists, task logs, and settings.

![Rex Sidebar overview](docs/sidebar-overview.png)

## Install

Install on the Mac running your Rex server. You need the `rex` CLI, Git, Python 3.9 or newer, and Rust/Cargo 1.91 or newer to build the renderer. Install and sign in to your coding CLI separately. Rex Sidebar does not download agents or change their login, permissions, or model settings.

```sh
git clone https://github.com/HanryYu/rex-sidebar.git
cd rex-sidebar
python3 install.py install
```

The installer adds `rex-sidebar` to `~/.local/bin` and a managed block to Rex's `init.lua`. Add `~/.local/bin` to your `PATH` if needed. Run the installer again to update; use `python3 install.py status` to see the installation. `python3 install.py install --help` lists custom configuration paths and binary overrides.

Run the installer with `--no-reload` if the server is stopped. Rex will pick up the configuration when it next starts, or when you run `rex config reload` on the running server.

To use another Rex host, install there and start the agent in that host's Rex tab. A plain SSH shell does not inherit a Rex pane. Launchers still run the underlying coding CLI outside Rex, without opening a sidebar.

## Start an agent

In a Rex terminal, change to your project and run one of these commands:

| CLI | Command | Notes |
| --- | --- | --- |
| Claude Code | `rex-sidebar claude` | Uses the installed `claude`; enable `--claude-hooks` (or `--all-hooks`) to sync live subagents, transcripts, and background tasks. |
| Codex | `rex-sidebar codex` | Uses the installed `codex`; enable `--codex-hooks` (or `--all-hooks`) to sync live subagents, rollout progress, and tasks. |
| OpenCode | `rex-sidebar opencode` | Accepts the native `[project]` directory argument; enable `--opencode-hooks` (or `--all-hooks`) to sync child subagent sessions and todos. |
| Pi | `rex-sidebar pi` | Uses the installed `pi`; enable `--pi-hooks` (or `--all-hooks`) to sync subagent and tool progress. |
| oh-my-pi (OMP) | `rex-sidebar omp` | Standard OMP gets project controls (and subagent tracking via `--omp-hooks`). OMP builds with the native `rex-view` bridge also show subagents and read-only transcript panes. |
| Antigravity CLI | `rex-sidebar agy` | Uses the installed `agy`; enable `--agy-hooks` (or `--all-hooks`) to sync live background tasks, schedules, subagents, and optional tab titles. |

Arguments after the agent name are for the native CLI. For example, `rex-sidebar claude -- --help` shows Claude Code's help. By default, wrappers resolve the agent on `PATH` at launch, so switching versions does not require a sidebar reinstall. Use `--<agent>-bin PATH` when installing to pin a particular executable, or `--<agent>-bin auto` to clear an existing pin. Use `--omp-bin` with a compatible build if you need OMP's native subagent view; the standalone installer does not build or replace OMP.

If you already have a `rex-omp` distribution with the native bridge, reuse its executable:

```sh
python3 install.py install --omp-bin "$(command -v rex-omp)"
rex-sidebar omp
```

The sidebar opens on the right. Known native Codex and AGY installations can also open it when launched directly in Rex. A managed `rex-omp` launch that publishes its native workspace outside the standalone sidebar can be attached automatically. Use **Toggle Sidebar** in Rex's command palette to open or hide it. **Show Sidebar** and **Hide Sidebar** are also available. Showing the sidebar can attach to a supported agent already running in the current Rex pane. Pressing `q` hides the sidebar without stopping project commands.

For Claude Code and OpenCode, **Show Sidebar** also attaches to a verified, already-running local native session. Headless modes and sessions attached to another server do not get a project sidebar. To use the sidebar with a Claude worktree, enter that checkout first, then run `rex-sidebar claude` without `--worktree`; the wrapper cannot infer where Claude will create a new checkout.

**Show Sidebar** and **Toggle Sidebar** can also adopt a verified native oh-my-pi or legacy Codex workspace in the current tab without restarting the agent. They keep the original workspace and its capabilities.

Use `rex-sidebar pi` when starting Pi. Some Pi releases replace their process arguments after startup, so Rex cannot reliably attach a sidebar to those sessions when started directly as `pi`.

## Sidebar settings

Open **Sidebar Settings** by clicking `, Settings` in the bottom-right footer, pressing `,` in the sidebar, choosing **Sidebar Settings** in the Rex command palette, or running `rex-sidebar settings` in a terminal. Settings are saved on the Rex host and shared across its tabs:

![Sidebar Settings overlay](docs/settings.png)

- **Show automatically:** choose which agents open the sidebar on launch. All supported agents are enabled by default. Upgrades enable new agents without resetting previous choices. Existing tabs are unchanged; **Toggle Sidebar** still works when automatic showing is off.
- **Default editor:** choose **Automatic** or any supported app installed on the Rex host (`Cursor`, `VS Code`, `VS Code Insiders`, `Antigravity`, `Zed`, `Windsurf`, `Xcode`, `Sublime Text`, JetBrains IDEs, `Android Studio`, `Finder`, `Ghostty`, `iTerm`, `Warp`, `Terminal.app`). Editors run on the project host. If your chosen editor is unavailable, the sidebar lets you switch to another installed app from the `▾` picker.
- **Sidebar entries:** show or hide the editor, terminal, Changes, staged commit, History, Pull request, subagents, scripts, servers, and running tasks independently. Hiding an entry does not stop running commands. Entries still depend on the applicable project or agent capabilities.

## Optional agent setup

- Install the sidebar skill with `python3 install.py install --skills /path/to/skills/rex-sidebar`. Common paths are `~/.agents/skills/rex-sidebar` for Codex, `~/.omp/agent/skills/rex-sidebar` for OMP, and `~/.gemini/config/skills/rex-sidebar` for AGY. Repeat `--skills` for multiple locations. With no path, it uses `~/.agents/skills/rex-sidebar`.
- Enable live subagent and task hooks across all supported coding agents with `python3 install.py install --all-hooks`, or opt in individually:
  - `--agy-hooks [PATH]` (default `~/.gemini/config/hooks.json`): writes managed `rex-sidebar-tasks` and `rex-sidebar` entries (`"enabled"` preserved across updates).
  - `--claude-hooks [PATH]` (default `~/.claude/settings.json`): appends managed `rex-sidebar` hook entries for `SubagentStart`/`SubagentStop`/tool lifecycle while preserving all existing settings and hooks.
  - `--codex-hooks [PATH]` (default `~/.codex/hooks.json`): appends async managed `rex-sidebar` hook entries for `SubagentStart`/`SubagentStop`/tool lifecycle while preserving all existing hooks.
  - `--opencode-hooks [PATH]` (default `~/.config/opencode/plugins/rex-sidebar.ts`): installs a standalone OpenCode plugin tracking child subagent sessions, todos, and tool calls.
  - `--pi-hooks [PATH]` (default `~/.pi/agent/extensions/rex-sidebar.ts`) and `--omp-hooks [PATH]` (default `~/.omp/agent/extensions/rex-sidebar.ts`): install standalone Pi / stock OMP extensions tracking subagents and tool calls.
- Any `terminal-browser` or `terminal-phone` pane opened in the same Rex tab is discovered automatically under **Views** for click-to-focus. The sidebar does not install a browser extension or register URL schemes with macOS.

## Use the project pane

Click an action row, or select it with the arrow keys and press Enter. Dragging across a row does not activate it.

**Open in … ▾** launches the current checkout in your default editor. Click the right-side `▾` chevron (or press `→` / `o`) to expand the inline picker of installed IDEs, **Finder**, and external terminals (`Xcode` automatically prefers `.xcworkspace`, `.xcodeproj`, or `Package.swift` when present). Click any item to open it immediately, or press `d` on an item to make it the default.

**Changes** compares staged and unstaged changes against `HEAD`. It lists untracked paths without expanding their contents. Use `[` and `]` for files, `n` and `N` for diff hunks, and the keyboard or mouse wheel to scroll. A wide pane shows a file rail; a narrow one keeps the same navigation without the rail.

**History** lists recent commits on the current branch. Sidebar Settings → **History length** chooses 15, 30, 60, or 100 commits. The default is 30. Click a subject to open that commit in the same patch view. The files are what the commit changed against its first parent. `[` and `]` move between those files. Click the **History** heading to fold the list.

**Pull request** shows pull requests linked to the active conversation with their state, CI check status, review decision, unresolved review comment count, and merge conflict indicator. PR discovery is 100% hook-driven (`--all-hooks` / `--<agent>-hooks`): PRs are discovered when the agent or its subagents run `gh pr` or `git push` across one or more repositories, with zero polling when no PR is linked. Once bound, open/draft PR content (CI checks, review status, and comments) refreshes via throttled background polling with debouncing and progressive backoff, and polling timers are actively removed once all PRs are merged/closed or the sidebar is hidden (press `r` anytime on a PR row or inside the floating **Pull Request** view for an immediate manual refresh). When multiple PRs are active across repositories, they appear as repo-prefixed rows (`<repo> #<number>`) under a collapsible **Pull requests** group. Clicking a row opens the floating **Pull Request** overlay with **Overview**, **Checks**, and **Comments** tabs (including inline diff hunks for review threads). Use `1-3` or `Tab` to switch tabs, `p` / `P` to switch between PRs, `u` to filter to unresolved comments, `o` to open the PR in your browser, `r` to refresh, `f` to draft a prompt in the agent to fix failing CI checks or merge conflicts, `c`/`a` to draft a prompt addressing review comments, and `Esc` to close.

**Scripts → Add script** asks the current agent to inspect the project and configure useful commands without running them. Native oh-my-pi uses its in-session queue. For other agents, open the agent prompt first, then click **Add script**. Review the draft in that pane and press Enter to send it. Rex Sidebar does not start another conversation or submit the draft.

`rex-sidebar scripts guide` shows the curation instructions even when the optional skill is not installed.

To configure other commands or manage the entire saved selection, discover candidates from the CLI:

```sh
rex-sidebar scripts --cwd "$PWD" discover
```

Use `scripts … set --revision REVISION` with the `project.revision` from discovery and the full `{"scripts":[{"name":"Build","command":"./scripts/build.sh","cwd":"."}]}` list on standard input. Add `"interactive":true` for scripts that need a TTY or user input (`tty`). Use a real command from your checkout in place of the example. Git worktrees share the selection, but a command runs in the current checkout. To start a command, select it in the sidebar and confirm the command and working directory — press `Enter` to run (or `t` to open in an interactive Rex pane below the sidebar, `b` to run in background).

**Subagents** lists native OMP subagents and live/recently finished hook-tracked subagents from AGY, Claude Code, Codex, OpenCode, Pi, and stock OMP (with step progress such as `2/5` and footer activity previews). Clicking a subagent opens a floating progress overlay with a pinned summary (model, turns/tools, current activity, and live checklist) above a scrolling activity timeline; press `p` to toggle the full prompt, `End` to resume following, and `Esc` to close without affecting the subagent.

**Running** lists background scripts, active interactive script panes, and live AGY hook tasks (background commands, schedules, workflows). Clicking a running task opens a floating preview that follows the log tail; `Home` shows details, `End` resumes following, pressing `x` twice confirms stopping a stoppable local process, and `Esc` closes the preview without stopping the task.

![Task log preview overlay](docs/task-preview.png)

## Uninstall

```sh
python3 install.py uninstall
```

Use the same custom install paths if you supplied them. Uninstall removes the installer's own integration and leaves sidebar settings, project selections, and logs in place. It does not uninstall or change your coding CLIs.

## Development

`workspace/native-panel/` renders terminal views. `workspace/lua/` owns Rex placement and actions; the Python worker owns project state and command execution. `integrations/` contains the installable agent skill. See [contributing](CONTRIBUTING.md), [security reporting](SECURITY.md), and [license notices](NOTICE.md).
