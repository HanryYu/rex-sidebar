# Rex Sidebar

Rex Sidebar adds a right-hand workspace pane to a coding agent's [Rex](https://www.superlogical.com/rex) tab. The agent stays in its original terminal. The sidebar opens Git changes, commit history, GitHub pull request checks and review comments, live subagent progress, a project terminal or editor, companion `terminal-browser` / `terminal-phone` views, interactive or background project scripts, and live task logs with process controls.

On **Rex 1.1+**, the sidebar renders as a **native pure-Lua custom block** (`com.hanryyu.rexsidebar.panel`, recommended, keyboard-first with persistent state across restarts) and integrates with **Rex native Command Palette UI** (`rex.ui.pick` / `rex.ui.input`). On **Rex 1.0** — or whenever you prefer full mouse-click & wheel interaction — you can switch seamlessly to the **Custom Ratatui TUI** in Sidebar Settings. Both UIs provide full feature parity.

![Rex Sidebar overview](docs/sidebar-overview.png)

## Quick Install

Install on the Mac running your Rex server (requires the `rex` CLI, Git, and Python 3.9+; prebuilt macOS binaries are downloaded automatically from GitHub Releases when Rust/Cargo is not installed):

```sh
curl -fsSL https://raw.githubusercontent.com/HanryYu/rex-sidebar/main/install.sh | sh
```

Re-run the same command anytime to update. It clones/updates into `~/.local/share/rex-sidebar/repo`, enables agent lifecycle hooks (`--all-hooks`), adds `rex-sidebar` to `~/.local/bin`, and reloads Rex.

### Manual install (or building from source)

```sh
git clone https://github.com/HanryYu/rex-sidebar.git
cd rex-sidebar
python3 install.py install --all-hooks
```

Add `~/.local/bin` to your `PATH` if needed. Use `python3 install.py status` to verify the installation, or `python3 install.py install --help` for custom paths and binary overrides. Pass `--no-reload` if the Rex server is stopped.

To use another Rex host, install there and start the agent in that host's Rex tab. A plain SSH shell does not inherit a Rex pane. Launchers still run the underlying coding CLI outside Rex, without opening a sidebar.

## Start an agent

In a Rex terminal, change to your project and run one of these commands:

| CLI | Command | Notes |
| --- | --- | --- |
| Claude Code | `rex-sidebar claude` | Uses the installed `claude`; `--claude-hooks` / `--all-hooks` sync live subagents, transcripts, PRs, and background tasks. |
| Codex | `rex-sidebar codex` | Uses the installed `codex`; `--codex-hooks` / `--all-hooks` sync live subagents, rollout progress, PRs, and tasks. |
| OpenCode | `rex-sidebar opencode` | Accepts the native `[project]` directory argument; `--opencode-hooks` / `--all-hooks` sync child subagent sessions and todos. |
| Pi | `rex-sidebar pi` | Uses the installed `pi`; `--pi-hooks` / `--all-hooks` sync subagent and tool progress. |
| oh-my-pi (OMP) | `rex-sidebar omp` | Standard OMP gets project controls (and subagent tracking via `--omp-hooks`). OMP builds with the native `rex-view` bridge also show subagents and read-only transcript panes. |
| Antigravity CLI | `rex-sidebar agy` | Uses the installed `agy`; `--agy-hooks` / `--all-hooks` sync live background tasks, schedules, subagents, PRs, and optional tab titles. |

Arguments after the agent name are for the native CLI. For example, `rex-sidebar claude -- --help` shows Claude Code's help. By default, wrappers resolve the agent on `PATH` at launch, so switching versions does not require a sidebar reinstall. Use `--<agent>-bin PATH` when installing to pin a particular executable, or `--<agent>-bin auto` to clear an existing pin. Use `--omp-bin` with a compatible build if you need OMP's native subagent view; the standalone installer does not build or replace OMP.

If you already have a `rex-omp` distribution with the native bridge, reuse its executable:

```sh
python3 install.py install --omp-bin "$(command -v rex-omp)"
rex-sidebar omp
```

The sidebar opens on the right. Known native Codex and AGY installations can also open it when launched directly in Rex. A managed `rex-omp` launch that publishes its native workspace outside the standalone sidebar can be attached automatically.

## Command Palette Actions

All actions work on both local and remote Rex hosts (including the Rex iOS app):

- **Toggle Sidebar** / **Show Sidebar** / **Hide Sidebar** — open or hide the sidebar for the focused agent pane (attaches to already-running local sessions without restarting them).
- **Sidebar Settings** — opens Rex's native searchable picker (`rex.ui.pick`, with automatic fallback to the floating TUI overlay on older Rex builds).
- **Sidebar: Run Script…** — fuzzy-search and launch any curated project script directly from the Command Palette.
- **Sidebar: Open in App…** — pick any installed editor, Finder, or terminal to open the current checkout.
- **Sidebar: Commit Staged…** — enter a commit message via Rex's native input prompt (`rex.ui.input`) and commit staged changes without switching panes.

## Sidebar settings

Open **Sidebar Settings** from the Rex Command Palette, by clicking `, Settings` in the bottom-right footer, pressing `,` in the sidebar, or running `rex-sidebar settings`. Settings are saved on the Rex host and shared across its tabs:

![Sidebar Settings overlay](docs/settings.png)

- **Default editor:** choose **Automatic**, any detected IDE/editor (`Cursor`, `VS Code`, `VS Code Insiders`, `Antigravity`, `Grok Build`, `Zed`, `Windsurf`, `Trae`, `Kiro`, `Xcode`, `Sublime Text`, `Nova`, `Fleet`, `CotEditor`, JetBrains IDEs, `Android Studio`, `Finder`, `iTerm`, `Warp`, `Terminal.app`), browse all apps in `/Applications` & `~/Applications`, or enter a custom macOS app name / CLI executable.
- **Sidebar UI mode:** switch live between **Rex native UI (recommended, keyboard-first)** and **Custom TUI (mouse click & wheel)**. Automatically detects whether the host Rex server supports native Lua blocks and grays out the option with an explanation if unsupported.
- **Default expanded sections:** choose which collapsible groups (`Pull Requests`, `History`, `Subagents`, `Scripts`, `Servers`, `Views`) start expanded by default (`History` starts collapsed by default to keep the top view compact).
- **Show automatically:** choose which agents open the sidebar on launch. Upgrades enable new agents without resetting previous choices.
- **Sidebar entries:** show or hide the editor, terminal, Changes, staged commit, History, Pull request, subagents, scripts, servers, and running tasks independently.
- **History length:** choose `15`, `30` (default), `60`, or `100` commits.
- **Sidebar width:** set per-pane width (`15%`–`35%`).

## Optional agent setup

- Install the sidebar skill with `python3 install.py install --skills /path/to/skills/rex-sidebar`. Common paths are `~/.agents/skills/rex-sidebar` for Codex, `~/.omp/agent/skills/rex-sidebar` for OMP, and `~/.gemini/config/skills/rex-sidebar` for AGY. Repeat `--skills` for multiple locations. With no path, it uses `~/.agents/skills/rex-sidebar`.
- Enable live subagent, PR, and task hooks across all supported coding agents with `python3 install.py install --all-hooks`, or opt in individually:
  - `--agy-hooks [PATH]` (default `~/.gemini/config/hooks.json`)
  - `--claude-hooks [PATH]` (default `~/.claude/settings.json`)
  - `--codex-hooks [PATH]` (default `~/.codex/hooks.json`)
  - `--opencode-hooks [PATH]` (default `~/.config/opencode/plugins/rex-sidebar.ts`)
  - `--pi-hooks [PATH]` (default `~/.pi/agent/extensions/rex-sidebar.ts`) and `--omp-hooks [PATH]` (default `~/.omp/agent/extensions/rex-sidebar.ts`)
- Any `terminal-browser` or `terminal-phone` pane opened in the same Rex tab is discovered automatically under **Views** for one-click focus.

## Use the project pane

Click an action row (Custom TUI) or navigate with `↑`/`↓`/`j`/`k` and press `Enter`. Press `y` on any row (or error banner) to copy its URL, commit hash, command, or full error message.

**Open in … ▾** launches the current checkout in your default editor. Click the right-side `▾` chevron (or press `→` / `o`) to expand the inline picker of installed IDEs, **Finder**, and external terminals (`Xcode` automatically prefers `.xcworkspace`, `.xcodeproj`, or `Package.swift` when present). Select any item to open it immediately, or press `d` to make it the default.

**Changes** compares staged and unstaged changes against `HEAD`. It lists untracked paths without expanding their contents. Use `[` and `]` for files, `n` and `N` for diff hunks, `y` to copy, and the keyboard or mouse wheel to scroll.

**History** lists recent commits on the current branch (collapsed by default; configurable in **Sidebar Settings → Default expanded sections** & **History length**). Select a subject to open its patch against its first parent, or press `y` to copy the commit hash.

**Pull request** shows pull requests linked to the active conversation with their state, CI check status, review decision, unresolved review comment count, merge conflict indicator, and line diff. PR discovery is 100% hook-driven (`--all-hooks` / `--<agent>-hooks`) across one or more repositories with zero polling when no PR is linked. Once bound, open/draft PR content refreshes via throttled background polling with progressive backoff, and polling stops automatically once all PRs are merged/closed or the sidebar is hidden (press `r` anytime for an immediate manual refresh). Clicking a PR opens the floating **Pull Request** overlay with **Overview**, **Checks**, and **Comments** tabs (`1-3`/`Tab` switch tabs, `p`/`P` switch PRs, `u` filter unresolved comments, `o` open in browser, `r` refresh, `f` draft fix prompt, `c`/`a` draft review-comment prompt, `y` copy, `Esc` close).

**Scripts → Add script** asks the current agent to inspect the project and configure useful commands without running them. To start a script, select it to review its command and working directory, then press `Enter` to run (`t` for an interactive Rex pane below the sidebar, `b` for background, `Esc` to cancel).

**Subagents** lists native OMP subagents and hook-tracked subagents from AGY, Claude Code, Codex, OpenCode, Pi, and stock OMP. Selecting a subagent opens a floating progress & full multi-turn conversation overlay (`p` toggle prompt, `y` copy full conversation, `Y` copy latest reply, `End` follow tail, `Esc` close).

**Running** lists running background scripts, interactive script panes, and live agent tasks. Clicking **any** running item opens a unified floating detail overlay where you can inspect logs and control the process via shortcuts:
- `x` (press twice) — stop gracefully (`SIGTERM`, or close interactive pane)
- `X` (Shift+X, press twice) — force kill (`SIGKILL`)
- `r` — restart project script
- `f` — focus interactive script pane
- `y` / `Y` — copy output, `Home` top, `End` follow tail, `Esc`/`q` close overlay without affecting the process.

![Task log preview overlay](docs/task-preview.png)

## Uninstall

```sh
python3 install.py uninstall
```

Use the same custom install paths if you supplied them. Uninstall removes the installer's own integration and leaves sidebar settings, project selections, and logs in place. It does not uninstall or change your coding CLIs.

## Development

`workspace/native-panel/` renders Ratatui terminal views. `workspace/lua/` owns Rex placement, actions, and the Rex 1.1 pure Lua custom block (`block.lua`); the Python worker owns project state, hooks, and command execution. `integrations/` contains the installable agent skill. See [contributing](CONTRIBUTING.md), [security reporting](SECURITY.md), and [license notices](NOTICE.md).
