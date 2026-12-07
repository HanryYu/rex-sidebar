# Rex Sidebar

Rex Sidebar adds a right-hand workspace pane to a coding agent's [Rex](https://www.superlogical.com/rex) tab. The agent stays in its original terminal. The sidebar opens Git changes, a project terminal or editor, companion `terminal-browser` / `terminal-phone` views, interactive or background project scripts, and live task logs. A single Ratatui binary renders the sidebar, Changes, task logs, and settings.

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
| Claude Code | `rex-sidebar claude` | Uses the installed `claude`; no hooks or configuration changes needed. |
| Codex | `rex-sidebar codex` | Uses the installed `codex`; no Codex configuration changes needed. |
| OpenCode | `rex-sidebar opencode` | Accepts the native `[project]` directory argument. |
| Pi | `rex-sidebar pi` | Uses the installed `pi`; no Pi configuration changes needed. |
| oh-my-pi (OMP) | `rex-sidebar omp` | Standard OMP gets project controls. OMP builds with the native `rex-view` bridge also show subagents and read-only transcript panes. |
| Antigravity CLI | `rex-sidebar agy` | Uses the installed `agy`; enable `--agy-hooks` to sync live background tasks, schedules, subagents, and optional tab titles. |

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
- **Sidebar entries:** show or hide the editor, terminal, Changes, staged commit, subagents, scripts, servers, and running tasks independently. Hiding an entry does not stop running commands. Entries still depend on the applicable project or agent capabilities.

## Optional agent setup

- Install the sidebar skill with `python3 install.py install --skills /path/to/skills/rex-sidebar`. Common paths are `~/.agents/skills/rex-sidebar` for Codex, `~/.omp/agent/skills/rex-sidebar` for OMP, and `~/.gemini/config/skills/rex-sidebar` for AGY. Repeat `--skills` for multiple locations. With no path, it uses `~/.agents/skills/rex-sidebar`.
- Enable AGY lifecycle hooks with `python3 install.py install --agy-hooks` (writes managed `rex-sidebar-tasks` and `rex-sidebar` entries into `~/.gemini/config/hooks.json`, and keeps them updated on subsequent `install.py install` runs):
  - `rex-sidebar-tasks` tracks AGY background commands, timers/cron schedules, subagents, and workflows per Rex pane (`REX_BLOCK`), surfacing them directly in **Running** with live log/transcript previews.
  - `rex-sidebar` optionally renames the owning tab from the first task sentence for `rex-sidebar agy` launches without making a model request. Its `"enabled"` flag is preserved across updates if you manage tab titles separately.
- Any `terminal-browser` or `terminal-phone` pane opened in the same Rex tab is discovered automatically under **Views** for click-to-focus. The sidebar does not install a browser extension or register URL schemes with macOS.

## Use the project pane

Click an action row, or select it with the arrow keys and press Enter. Dragging across a row does not activate it.

**Open in … ▾** launches the current checkout in your default editor. Click the right-side `▾` chevron (or press `→` / `o`) to expand the inline picker of installed IDEs, **Finder**, and external terminals (`Xcode` automatically prefers `.xcworkspace`, `.xcodeproj`, or `Package.swift` when present). Click any item to open it immediately, or press `d` on an item to make it the default.

**Changes** compares staged and unstaged changes against `HEAD`. It lists untracked paths without expanding their contents. Use `[` and `]` for files, `n` and `N` for diff hunks, and the keyboard or mouse wheel to scroll. A wide pane shows a file rail; a narrow one keeps the same navigation without the rail.

**Scripts → Add script** asks the current agent to inspect the project and configure useful commands without running them. Native oh-my-pi uses its in-session queue. For other agents, open the agent prompt first, then click **Add script**. Review the draft in that pane and press Enter to send it. Rex Sidebar does not start another conversation or submit the draft.

`rex-sidebar scripts guide` shows the curation instructions even when the optional skill is not installed.

To configure other commands or manage the entire saved selection, discover candidates from the CLI:

```sh
rex-sidebar scripts --cwd "$PWD" discover
```

Use `scripts … set --revision REVISION` with the `project.revision` from discovery and the full `{"scripts":[{"name":"Build","command":"./scripts/build.sh","cwd":"."}]}` list on standard input. Add `"interactive":true` for scripts that need a TTY or user input (`tty`). Use a real command from your checkout in place of the example. Git worktrees share the selection, but a command runs in the current checkout. To start a command, select it in the sidebar and confirm the command and working directory — press `Enter` to run (or `t` to open in an interactive Rex pane below the sidebar, `b` to run in background).

**Running** lists background scripts, active interactive script panes, and live AGY hook tasks (background commands, subagents, schedules, workflows). Clicking a running task opens a floating preview that follows the log or subagent transcript tail; `Home` shows details, `End` resumes following, pressing `x` twice confirms stopping a stoppable local process, and `Esc` closes the preview without stopping the task.

![Task log preview overlay](docs/task-preview.png)

## Uninstall

```sh
python3 install.py uninstall
```

Use the same custom install paths if you supplied them. Uninstall removes the installer's own integration and leaves sidebar settings, project selections, and logs in place. It does not uninstall or change your coding CLIs.

## Development

`workspace/native-panel/` renders terminal views. `workspace/lua/` owns Rex placement and actions; the Python worker owns project state and command execution. `integrations/` contains the installable agent skill. See [contributing](CONTRIBUTING.md), [security reporting](SECURITY.md), and [license notices](NOTICE.md).
