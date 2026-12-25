use crate::panel::Panel;
use crossterm::event::{Event, KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::{backend::TestBackend, style::Color, Terminal};
use serde_json::{json, Value};

struct Fixture {
    panel: Panel,
    terminal: Terminal<TestBackend>,
    snapshot: Value,
}

impl Fixture {
    fn new(width: u16, height: u16) -> Self {
        let mut fixture = Self {
            panel: Panel::new(),
            terminal: Terminal::new(TestBackend::new(width, height)).unwrap(),
            snapshot: json!({
                "capabilities": {"scriptCuration": true}, "notice": "", "noticeError": false,
                "project": {"cwd": "/project", "editor": {"label": "Cursor", "available": true}, "git": true,
                    "changes": {"files": 1, "staged": 0, "added": 3, "removed": 0},
                    "scripts": [{"id": "dev", "label": "Dev", "command": "bun run dev", "cwd": ".", "executionCwd": "/project", "state": ""}],
                    "servers": [{"id": "port-3000", "label": "App", "port": 3000}]},
                "agents": [{"key": "worker:1", "name": "Worker", "status": "running"}],
                "scriptCuration": {"id": "old", "phase": "done", "error": ""}
            }),
        };
        fixture.refresh();
        fixture
    }

    fn refresh(&mut self) {
        self.panel.receive(self.snapshot.clone());
        self.redraw();
    }

    fn redraw(&mut self) {
        self.terminal.draw(|frame| self.panel.draw(frame)).unwrap();
    }

    fn lines(&self) -> Vec<String> {
        let buffer = self.terminal.backend().buffer();
        (0..buffer.area.height).map(|row| (0..buffer.area.width)
            .map(|col| buffer[(col, row)].symbol()).collect()).collect()
    }

    fn screen(&self) -> String { self.lines().join("\n") }

    fn row(&self, label: &str) -> u16 {
        self.lines().iter().position(|line| line.contains(label)).unwrap_or_else(|| panic!("Missing {label}:\n{}", self.screen())) as u16
    }

    fn event(&mut self, event: Event) -> Option<Value> {
        let action = self.panel.event(event);
        self.redraw();
        action
    }

    fn key(&mut self, code: KeyCode) -> Option<Value> {
        self.event(Event::Key(KeyEvent::new(code, KeyModifiers::NONE)))
    }

    fn mouse(&mut self, row: u16, kind: MouseEventKind) -> Option<Value> {
        self.event(Event::Mouse(MouseEvent { row, column: 3, kind, modifiers: KeyModifiers::NONE }))
    }

    fn click_at(&mut self, row: u16, col: u16) -> Option<Value> {
        assert_eq!(self.event(Event::Mouse(MouseEvent { row, column: col, kind: MouseEventKind::Down(MouseButton::Left), modifiers: KeyModifiers::NONE })), None);
        self.event(Event::Mouse(MouseEvent { row, column: col, kind: MouseEventKind::Up(MouseButton::Left), modifiers: KeyModifiers::NONE }))
    }

    fn click(&mut self, label: &str) -> Option<Value> {
        let row = self.row(label);
        assert_eq!(self.mouse(row, MouseEventKind::Down(MouseButton::Left)), None);
        self.mouse(row, MouseEventKind::Up(MouseButton::Left))
    }
}

#[test]
fn project_actions_use_visible_rows_and_exact_ids() {
    let mut f = Fixture::new(37, 26);
    for (label, action) in [("Open in Cursor", json!({"type":"open-editor"})), ("Terminal", json!({"type":"open-terminal"})),
        ("Changes ·", json!({"type":"diff"})), ("Worker", json!({"type":"select","key":"worker:1"})),
        (":3000", json!({"type":"open-url","id":"port-3000"}))] {
        assert_eq!(f.click(label), Some(action));
    }
    f.snapshot["project"]["git"] = json!(false);
    f.snapshot["project"]["editor"]["available"] = json!(false);
    f.snapshot["agents"] = json!([]);
    f.snapshot["project"]["servers"] = json!([]);
    f.refresh();
    for label in ["Open in", "Changes", "Commit", "Subagents", "Servers"] { assert!(!f.screen().contains(label)); }
}

#[test]
fn settings_apply_to_individual_rows_and_keep_the_editor_identity() {
    let mut f = Fixture::new(37, 26);
    f.snapshot["project"]["editor"] = json!({"id":"zed","label":"Zed","available":true});
    f.snapshot["project"]["entries"] = json!(["editor", "changes", "tasks"]);
    f.snapshot["project"]["tasks"] = json!([{"id":"dev","label":"Dev"}]);
    f.refresh();
    assert_eq!(f.click("Open in Zed"), Some(json!({"type":"open-editor","id":"zed"})));
    assert_eq!(f.click("Dev"), Some(json!({"type":"open-task","id":"dev"})));
    for label in ["Terminal", "Commit staged", "Subagents", "Scripts", "Servers"] {
        assert!(!f.screen().contains(label));
    }
    assert!(f.screen().contains("Changes"));
    f.snapshot["project"]["editor"]["available"] = json!(false);
    f.refresh();
    assert!(f.screen().contains("Zed unavailable"));
    assert!(!f.screen().contains("Open in"));
}

#[test]
fn settings_rows_support_selection_by_mouse_and_keyboard() {
    let mut f = Fixture::new(37, 26);
    f.panel = Panel::settings();
    f.snapshot = json!({"v":2, "autoShow":["claude", "opencode", "pi"], "editor":"auto", "entries":["changes"]});
    f.refresh();
    let positions = ["Claude Code", "Codex", "OpenCode", " Pi", "oh-my-pi", "Antigravity"].map(|label| f.row(label));
    assert!(positions.windows(2).all(|pair| pair[0] < pair[1]));
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"toggle-auto","id":"claude"})));
    assert_eq!(f.click("☑ OpenCode"), Some(json!({"type":"toggle-auto","id":"opencode"})));
    assert_eq!(f.click("☑ Pi"), Some(json!({"type":"toggle-auto","id":"pi"})));
    assert_eq!(f.click("○ Cursor"), Some(json!({"type":"set-editor","id":"cursor"})));
    assert_eq!(f.click("☑ Changes"), Some(json!({"type":"toggle-entry","id":"changes"})));
    assert_eq!(f.key(KeyCode::Esc), Some(json!({"type":"close-settings"})));
}

#[test]
fn narrow_rows_preserve_action_before_status() {
    let mut f = Fixture::new(37, 26);
    f.snapshot["agents"][0]["name"] = json!("构建 Worker");
    f.snapshot["agents"][0]["status"] = json!("failed");
    f.refresh();
    let row = f.row("Worker");
    assert!(f.lines()[row as usize].trim_end().ends_with("failed"));
    assert_eq!(f.terminal.backend().buffer()[(30, row)].fg, Color::Indexed(1));
    f.terminal.backend_mut().resize(14, 26);
    f.redraw();
    let row = f.row("Worker");
    assert!(f.lines()[row as usize].contains("Worker"));
    assert!(!f.lines()[row as usize].contains("failed"));
}

#[test]
fn mouse_release_keeps_the_same_generation_and_rejects_drags() {
    let mut f = Fixture::new(37, 26);
    let y = f.row("Worker");
    f.mouse(y, MouseEventKind::Down(MouseButton::Left));
    f.snapshot["agents"][0]["status"] = json!("waiting");
    f.snapshot["notice"] = json!("Updated");
    f.refresh();
    assert_eq!(f.mouse(y, MouseEventKind::Up(MouseButton::Left)), Some(json!({"type":"select","key":"worker:1"})));
    f.mouse(y, MouseEventKind::Down(MouseButton::Left));
    f.snapshot["agents"][0]["key"] = json!("worker:2");
    f.refresh();
    assert_eq!(f.mouse(y, MouseEventKind::Up(MouseButton::Left)), None);
    f.mouse(y, MouseEventKind::Down(MouseButton::Left));
    f.mouse(y, MouseEventKind::Drag(MouseButton::Left));
    assert_eq!(f.mouse(y, MouseEventKind::Up(MouseButton::Left)), None);
}

#[test]
fn run_confirms_the_exact_command_and_running_opens_its_task() {
    let mut f = Fixture::new(37, 26);
    assert_eq!(f.click("Run Dev"), None);
    assert!(f.screen().contains("/project"));
    f.snapshot["project"]["scripts"][0]["command"] = json!("bun run changed");
    f.refresh();
    assert_eq!(f.key(KeyCode::Enter), None);
    assert!(f.screen().contains("Command changed"));
    assert_eq!(f.click("Run Dev"), None);
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"run-script","id":"dev"})));
    f.snapshot["project"]["scripts"][0]["state"] = json!("running");
    f.refresh();
    assert!(f.lines()[23].contains("Running · 1"));
    assert_eq!(f.click("Dev"), Some(json!({"type":"open-task","id":"dev"})));
    f.snapshot["project"]["scripts"][0]["state"] = json!("done");
    f.refresh();
    assert!(!f.screen().contains("Running ·"));
}

#[test]
fn keyboard_scrolls_to_offscreen_scripts() {
    let mut f = Fixture::new(37, 14);
    f.snapshot["project"]["scripts"] = (1..=7).map(|i| json!({"id":format!("script-{i}"),"label":format!("Workflow {i}"),"command":"true","cwd":"."})).collect();
    f.refresh();
    assert!(!f.screen().contains("Run Workflow 7"));
    for _ in 0..25 {
        if f.screen().contains("Run Workflow 7") { break; }
        f.key(KeyCode::Down);
    }
    f.click("Run Workflow 7");
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"run-script","id":"script-7"})));
}

#[test]
fn commit_paste_requires_explicit_nonempty_submission() {
    let mut f = Fixture::new(37, 26);
    assert_eq!(f.click("Commit staged"), None);
    assert_eq!(f.key(KeyCode::Enter), None);
    assert_eq!(f.event(Event::Paste("更新 workspace\nsettings👨‍👩‍👧‍👦".into())), None);
    assert_eq!(f.key(KeyCode::Backspace), None);
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"commit","message":"更新 workspace settings"})));
}

#[test]
fn curation_stays_pending_until_worker_response_or_failure() {
    let mut f = Fixture::new(37, 26);
    assert_eq!(f.click("Add script"), Some(json!({"type":"curate-scripts"})));
    assert!(!f.screen().contains("Add script"));
    f.snapshot["scriptCuration"] = json!({"id":"new","phase":"running"});
    f.refresh();
    assert!(f.screen().contains("Selecting scripts"));
    f.snapshot["scriptCuration"] = json!({"id":"new","phase":"error","error":"Selection failed"});
    f.refresh();
    assert_eq!(f.click("Add script"), Some(json!({"type":"curate-scripts"})));
    f.panel.report("Request refused", true);
    f.redraw();
    assert!(f.screen().contains("Request refused"));
}

#[test]
fn folded_groups_reopen_and_narrow_long_confirmation_scrolls() {
    let mut f = Fixture::new(23, 18);
    assert_eq!(f.click("Scripts"), None);
    assert!(!f.screen().contains("Run Dev"));
    f.key(KeyCode::Right);
    f.click("Run Dev");
    f.key(KeyCode::Esc);
    f.snapshot["project"]["scripts"][0]["command"] = json!("x".repeat(420) + " LAST_ARGUMENT");
    f.refresh();
    f.click("Run Dev");
    for _ in 0..4 { f.key(KeyCode::PageDown); }
    assert!(f.lines().iter().map(|line| line.trim_end()).collect::<String>().contains("LAST_ARGUMENT"));
    f.key(KeyCode::Esc);
    assert_eq!(f.key(KeyCode::Char('q')), Some(json!({"type":"hide"})));
}

#[test]
fn scripts_add_action_is_available_without_native_curation() {
    let mut f = Fixture::new(45, 26);
    for provider in ["omp", "omp-cli", "claude", "codex", "opencode", "pi", "agy"] {
        f.snapshot["provider"] = json!(provider);
        f.snapshot["capabilities"] = json!({});
        f.snapshot["scriptCuration"]["phase"] = json!("running");
        f.refresh();
        assert_eq!(f.click("Add script"), Some(json!({"type":"draft-scripts"})));
        assert!(!f.screen().contains("Pick existing script"));
    }
    f.click("Scripts");
    assert!(!f.screen().contains("Add script"));
    f.key(KeyCode::Right);
    assert_eq!(f.click("Add script"), Some(json!({"type":"draft-scripts"})));
    f.snapshot["project"]["entries"] = json!([]);
    f.refresh();
    assert!(!f.screen().contains("Add script"));
}

#[test]
fn settings_shortcut_lives_in_footer_only_and_opens_settings() {
    let mut f = Fixture::new(40, 26);
    let lines = f.lines();
    let body = &lines[..lines.len() - 1];
    assert!(!body.iter().any(|line| line.contains("Settings")));
    let footer = lines.last().unwrap();
    assert!(footer.contains(", Settings"));
    let col = footer.find(", Settings").unwrap() as u16;
    assert_eq!(f.click_at(25, col + 2), Some(json!({"type":"open-settings"})));
    assert_eq!(f.click_at(25, 1), None);
    assert_eq!(f.key(KeyCode::Char(',')), Some(json!({"type":"open-settings"})));
    f.snapshot["project"]["entries"] = json!([]);
    f.refresh();
    let lines = f.lines();
    let footer = lines.last().unwrap();
    let col = footer.find(", Settings").unwrap() as u16;
    assert_eq!(f.click_at(25, col), Some(json!({"type":"open-settings"})));
    let mut narrow = Fixture::new(20, 14);
    let narrow_footer = narrow.lines().last().unwrap().clone();
    assert!(!narrow_footer.contains(", Settings"));
    let byte_idx = narrow_footer.rfind(',').unwrap();
    let comma_col = narrow_footer[..byte_idx].chars().count() as u16;
    assert_eq!(narrow.click_at(13, comma_col), Some(json!({"type":"open-settings"})));
}

#[test]
fn companions_views_and_interactive_script_panes_dispatch_exact_actions() {
    let mut f = Fixture::new(40, 30);
    f.snapshot["companions"] = json!([
        {"id": "block:browser-1", "kind": "browser", "label": "Browser", "detail": "browser", "blockId": "block:browser-1"},
        {"id": "block:phone-1", "kind": "phone", "label": "Phone · iPhone", "detail": "phone", "blockId": "block:phone-1"}
    ]);
    f.snapshot["project"]["scripts"] = json!([
        {"id": "dev", "label": "Dev", "command": "bun run dev", "cwd": ".", "executionCwd": "/project", "state": ""},
        {"id": "menu", "label": "Menu", "command": "./scripts/menu.sh", "cwd": ".", "executionCwd": "/project", "interactive": true, "state": ""}
    ]);
    f.refresh();
    assert!(f.screen().contains("Views"));
    assert_eq!(f.click("Browser"), Some(json!({"type":"focus-companion","id":"block:browser-1"})));
    assert_eq!(f.click("Phone · iPhone"), Some(json!({"type":"focus-companion","id":"block:phone-1"})));
    // Non-interactive script: 't' runs in interactive pane.
    assert_eq!(f.click("Run Dev"), None);
    assert!(f.screen().contains("t In pane"));
    assert_eq!(f.key(KeyCode::Char('t')), Some(json!({"type":"run-script-terminal","id":"dev"})));
    // Interactive script: Enter runs in pane, 'b' runs in background.
    assert_eq!(f.click("Run Menu"), None);
    assert!(f.screen().contains("interactive pane"));
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"run-script-terminal","id":"menu"})));
    assert_eq!(f.click("Run Menu"), None);
    assert_eq!(f.key(KeyCode::Char('b')), Some(json!({"type":"run-script","id":"menu"})));
    // Running script pane appears in Running and opens unified detail popup on click.
    f.snapshot["scriptPanes"] = json!([{"id": "menu", "blockId": "block:pane-1", "label": "Menu"}]);
    f.refresh();
    assert!(!f.screen().contains("Run Menu"));
    assert_eq!(f.click("Menu"), Some(json!({"type":"open-script-pane","id":"menu"})));
}

#[test]
fn agy_tasks_appear_under_running_and_subagents_under_subagents_group() {
    let mut f = Fixture::new(42, 30);
    f.snapshot["provider"] = json!("agy");
    f.snapshot["agents"] = json!([]);
    f.snapshot["project"]["agentTasks"] = json!([
        {"id": "agy-123", "label": "Run backend tests", "command": "cargo test", "cwd": "/project",
         "pid": 4242, "started": "Fri Dec 5 01:00:00 2026", "elapsed": "05:12", "detail": "05:12",
         "state": "running", "kind": "command", "stoppable": true},
        {"id": "agy-sub-legacy", "label": "Legacy Subagent", "command": "Audit", "cwd": "/project",
         "detail": "agent", "state": "running", "kind": "subagent", "stoppable": false}
    ]);
    f.snapshot["project"]["subagents"] = json!([
        {"id": "agy-sub", "label": "Codebase Researcher", "command": "Audit hooks", "cwd": "/project",
         "detail": "2/5", "activity": "● Inspecting hook lifecycle", "stepsDone": 2, "stepsTotal": 5,
         "elapsed": "03:10", "state": "running", "kind": "subagent", "stoppable": false},
        {"id": "agy-sub-done", "label": "Security Auditor", "command": "Review auth", "cwd": "/project",
         "detail": "done", "activity": "▸ All checks passed", "stepsDone": 3, "stepsTotal": 3,
         "elapsed": "01:45", "state": "done", "kind": "subagent", "stoppable": false}
    ]);
    f.refresh();
    assert!(!f.screen().contains("AGY /tasks"));
    assert!(f.screen().contains("Subagents"));
    assert!(f.screen().contains("Codebase Researcher"));
    assert!(f.screen().contains("2/5"));
    assert!(f.screen().contains("Security Auditor"));
    assert!(f.screen().contains("done"));
    assert!(f.screen().contains("Legacy Subagent"));
    assert!(f.screen().contains("Running · 1"));
    assert!(f.screen().contains("05:12"));
    assert_eq!(f.click("Run backend tests"), Some(json!({"type":"open-agent-task","id":"agy-123"})));
    assert_eq!(f.click("Codebase Researcher"), Some(json!({"type":"open-agent-task","id":"agy-sub"})));
    assert_eq!(f.click("Security Auditor"), Some(json!({"type":"open-agent-task","id":"agy-sub-done"})));
    // Keyboard focus on a subagent previews its current activity in the footer.
    for _ in 0..12 {
        if f.lines().last().unwrap().contains("Inspecting hook lifecycle") { break; }
        f.key(KeyCode::Up);
    }
    assert!(f.lines().last().unwrap().contains("Inspecting hook lifecycle"));
    // Disabling the subagents entry hides AGY subagents cleanly.
    f.snapshot["project"]["entries"] = json!(["editor", "changes", "tasks"]);
    f.refresh();
    assert!(!f.screen().contains("Subagents"));
    assert!(!f.screen().contains("Codebase Researcher"));
    assert!(f.screen().contains("Running · 1"));
}

#[test]
fn open_picker_supports_split_click_finder_and_default_switching() {
    let mut f = Fixture::new(40, 28);
    f.snapshot["project"]["editor"] = json!({"id": "antigravity", "label": "Antigravity", "available": true});
    f.snapshot["project"]["editors"] = json!([
        {"id": "antigravity", "label": "Antigravity", "category": "editor", "available": true},
        {"id": "xcode", "label": "Xcode", "category": "editor", "available": true},
        {"id": "finder", "label": "Finder", "category": "files", "available": true},
        {"id": "ghostty", "label": "Ghostty", "category": "terminal", "available": true}
    ]);
    f.refresh();
    assert!(f.screen().contains("Open in Antigravity"));
    assert!(f.screen().contains("▾"));
    // Clicking the main label opens the current default directly.
    assert_eq!(f.click("Open in Antigravity"), Some(json!({"type":"open-editor","id":"antigravity"})));
    // Clicking the right chevron opens the inline picker without launching an app.
    let editor_row = f.row("Open in Antigravity");
    let line = f.lines()[editor_row as usize].clone();
    let chevron_col = line[..line.rfind('▾').unwrap()].chars().count() as u16;
    assert_eq!(f.click_at(editor_row, chevron_col), None);
    assert!(f.screen().contains("Finder"));
    assert!(f.screen().contains("files"));
    assert!(f.screen().contains("Xcode"));
    assert!(f.screen().contains("Ghostty"));
    // Clicking Finder launches Finder and collapses the dropdown.
    assert_eq!(f.click("Finder"), Some(json!({"type":"open-editor","id":"finder"})));
    assert!(!f.screen().contains("Ghostty"));
    // Keyboard 'o' opens the picker, 'd' sets the focused choice as default, Esc closes.
    assert_eq!(f.key(KeyCode::Char('o')), None);
    assert!(f.screen().contains("Xcode"));
    assert_eq!(f.key(KeyCode::Down), None);
    assert_eq!(f.key(KeyCode::Char('d')), Some(json!({"type":"set-editor","id":"xcode"})));
    assert!(!f.screen().contains("Ghostty"));
    // Unavailable preferred editor still exposes the picker when other apps exist.
    f.snapshot["project"]["editor"] = json!({"id": "cursor", "label": "Cursor", "available": false});
    f.refresh();
    assert_eq!(f.click("Cursor unavailable"), None);
    assert!(f.screen().contains("Finder"));
    assert_eq!(f.key(KeyCode::Esc), None);
    assert!(!f.screen().contains("Finder"));

    let mut s = Fixture::new(40, 32);
    s.panel = Panel::settings_with_editors(vec![
        ("antigravity", "Antigravity"),
        ("xcode", "Xcode"),
        ("finder", "Finder"),
        ("ghostty", "Ghostty"),
    ]);
    s.snapshot = json!({"v":2, "autoShow":["agy"], "editor":"finder", "entries":["editor","changes"]});
    s.refresh();
    assert!(s.screen().contains("● Finder"));
    assert!(s.screen().contains("○ Antigravity"));
    assert!(s.screen().contains("○ Xcode"));
    assert!(s.screen().contains("○ Ghostty"));
    assert!(!s.screen().contains("VS Code"));
    assert_eq!(s.click("○ Antigravity"), Some(json!({"type":"set-editor","id":"antigravity"})));
}

#[test]
fn pr_sidebar_rows_settings_toggle_and_narrow_layout() {
    let mut f = Fixture::new(40, 28);
    f.snapshot["project"]["pr"] = json!({
        "number": 42,
        "title": "Add PR panel view",
        "state": "open",
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "reviewDecision": "CHANGES_REQUESTED",
        "checks": {"total": 4, "passed": 3, "failed": 1, "pending": 0},
        "comments": {"total": 5, "unresolved": 2}
    });
    f.refresh();

    // Primary PR row, indented title, and secondary status row appear above Changes.
    let pr_row = f.row("PR #42 · Open");
    let title_row = f.row("Add PR panel view");
    let status_row = f.row("Changes requested · 2 unresolved");
    let changes_row = f.row("Changes ·");
    assert!(pr_row < title_row && title_row < status_row && status_row < changes_row);
    assert!(f.lines()[pr_row as usize].trim_end().ends_with("✗ 3/4"));
    assert_eq!(f.click("PR #42 · Open"), Some(json!({"type":"open-pr"})));

    // Focusing PR row via keyboard shows PR title in footer.
    f.key(KeyCode::Down);
    f.key(KeyCode::Up);
    assert!(f.lines().last().unwrap().contains("Add PR panel view"));

    // Conflicts take top priority on detail and status.
    f.terminal.backend_mut().resize(56, 28);
    f.snapshot["project"]["pr"]["mergeable"] = json!("CONFLICTING");
    f.refresh();
    let pr_row = f.row("PR #42 · Open");
    assert!(f.lines()[pr_row as usize].trim_end().ends_with("conflicts"));
    assert!(f.screen().contains("Conflicts · Changes requested · 2 unresolved"));
    f.terminal.backend_mut().resize(40, 28);

    // Draft PR with passing checks and approved review.
    f.snapshot["project"]["pr"] = json!({
        "number": 99,
        "title": "",
        "state": "draft",
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "checks": {"total": 2, "passed": 2, "failed": 0, "pending": 0},
        "comments": {"total": 1, "unresolved": 0}
    });
    f.refresh();
    let pr_row = f.row("PR #99 · Draft");
    assert!(f.lines()[pr_row as usize].trim_end().ends_with("✓ 2/2"));
    assert!(f.screen().contains("Approved · 1 comment"));

    // Narrow layout preserves PR label before right-aligned status.
    f.terminal.backend_mut().resize(18, 28);
    f.redraw();
    let pr_row = f.row("PR #99");
    assert!(f.lines()[pr_row as usize].contains("PR #99"));

    // Merged PR is hidden from the sidebar automatically so newer PRs have room.
    f.terminal.backend_mut().resize(40, 28);
    f.snapshot["project"]["pr"]["state"] = json!("merged");
    f.refresh();
    assert!(!f.screen().contains("PR #99"));
    assert!(!f.screen().contains("Pull request"));

    // Disabling "pr" entry hides PR section completely.
    f.snapshot["project"]["pr"]["state"] = json!("open");
    f.snapshot["project"]["entries"] = json!(["editor", "changes", "commit"]);
    f.refresh();
    assert!(!f.screen().contains("PR #99"));

    // Settings screen includes "Pull request" entry right after "Commit staged".
    let mut s = Fixture::new(40, 32);
    s.panel = Panel::settings();
    s.snapshot = json!({"v":2, "autoShow":["agy"], "editor":"auto", "entries":["changes", "pr"]});
    s.refresh();
    let commit_row = s.row("Commit staged");
    let history_row = s.row("☐ History");
    let pr_toggle_row = s.row("☑ Pull request");
    assert_eq!(history_row, commit_row + 1);
    assert_eq!(pr_toggle_row, history_row + 1);
    assert_eq!(s.click("☑ Pull request"), Some(json!({"type":"toggle-entry","id":"pr"})));
}

#[test]
fn history_lists_commits_and_opens_the_selected_patch() {
    let mut f = Fixture::new(48, 40);
    let sha = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    f.snapshot["project"]["history"] = json!([
        {"id": sha, "short": "aaaaaaa", "subject": "extend tracked"},
        {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "short": "bbbbbbb", "subject": "add a tracked file"}
    ]);
    f.refresh();
    // History starts collapsed by default so long commit logs don't push down other sections.
    assert!(f.screen().contains("History"));
    assert!(!f.screen().contains("extend tracked"));
    assert_eq!(f.click("History"), None);
    let heading = f.row("History");
    let first = f.row("extend tracked");
    let second = f.row("add a tracked file");
    assert!(heading < first && first < second);
    assert!(f.lines()[first as usize].contains("aaaaaaa"));
    assert_eq!(f.click("extend tracked"), Some(json!({"type":"show-commit","id":sha})));
    assert_eq!(f.click("History"), None);
    assert!(!f.screen().contains("extend tracked"));
}

#[test]
fn history_length_defaults_to_30_and_selects_another_size() {
    let mut f = Fixture::new(40, 48);
    f.panel = Panel::settings();
    f.snapshot = json!({"v":5, "autoShow":["claude"], "editor":"auto", "entries":["history"]});
    f.refresh();
    assert!(f.screen().contains("● 30 commits"));
    assert_eq!(f.click("○ 60 commits"), Some(json!({"type":"set-history-limit","id":"60"})));
}

#[test]
fn multi_repo_parent_directory_renders_prs_group_folding_and_ids() {
    let mut f = Fixture::new(48, 30);
    f.snapshot["project"]["cwd"] = json!("/workspace/parent");
    f.snapshot["project"]["git"] = json!(false);
    f.snapshot["project"]["prs"] = json!([
        {
            "key": "org/biz-tenon#42",
            "repo": "biz-tenon",
            "repoFullName": "org/biz-tenon",
            "number": 42,
            "title": "Wire multi-PR sidebar",
            "state": "open",
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "reviewDecision": "CHANGES_REQUESTED",
            "checks": {"total": 4, "passed": 3, "failed": 1, "pending": 0},
            "comments": {"total": 3, "unresolved": 1}
        },
        {
            "key": "org/b2b_agent#88",
            "repo": "b2b_agent",
            "repoFullName": "org/b2b_agent",
            "number": 88,
            "title": "Add agent PR endpoint",
            "state": "open",
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "checks": {"total": 2, "passed": 2, "failed": 0, "pending": 0},
            "comments": {"total": 1, "unresolved": 0}
        }
    ]);
    f.refresh();

    // Non-git parent directory hides local git rows but still renders Pull requests group.
    assert!(!f.screen().contains("Changes ·"));
    assert!(!f.screen().contains("Commit staged"));
    let group_row = f.row("Pull requests");
    let first_pr_row = f.row("biz-tenon #42 · Open");
    let second_pr_row = f.row("b2b_agent #88 · Open");
    assert!(group_row < first_pr_row && first_pr_row < second_pr_row);
    assert!(f.lines()[group_row as usize].trim_end().ends_with('2'));
    assert!(f.lines()[first_pr_row as usize].trim_end().ends_with("✗ 3/4"));
    assert!(f.lines()[second_pr_row as usize].trim_end().ends_with("✓ 2/2"));
    assert!(f.screen().contains("Wire multi-PR sidebar"));
    assert!(f.screen().contains("Add agent PR endpoint"));

    // Clicking a PR emits its unique key id.
    assert_eq!(
        f.click("b2b_agent #88 · Open"),
        Some(json!({"type":"open-pr","id":"org/b2b_agent#88"}))
    );

    // Keyboard focus on a multi-PR row shows repoFullName: title in footer.
    f.key(KeyCode::Up);
    f.key(KeyCode::Down);
    assert!(f.lines().last().unwrap().contains("org/b2b_agent: Add agent PR endpoint"));

    // Folding and expanding the Pull requests group hides and restores PR rows.
    assert_eq!(f.click("Pull requests"), None);
    assert!(!f.screen().contains("biz-tenon #42"));
    assert!(!f.screen().contains("b2b_agent #88"));
    f.key(KeyCode::Right);
    assert!(f.screen().contains("biz-tenon #42 · Open"));
    assert!(f.screen().contains("b2b_agent #88 · Open"));
}

#[test]
fn single_pr_from_different_repo_displays_repo_prefix_and_key() {
    let mut f = Fixture::new(48, 28);
    f.snapshot["project"]["cwd"] = json!("/workspace/biz-tenon");
    f.snapshot["project"]["git"] = json!(false);
    f.snapshot["project"]["prs"] = json!([
        {
            "key": "org/b2b_agent#88",
            "repo": "b2b_agent",
            "repoFullName": "org/b2b_agent",
            "number": 88,
            "title": "Sync agent tools",
            "state": "open",
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "checks": {"total": 2, "passed": 2, "failed": 0, "pending": 0},
            "comments": {"total": 0, "unresolved": 0}
        }
    ]);
    f.refresh();

    assert!(!f.screen().contains("Pull requests"));
    assert!(f.screen().contains("b2b_agent #88 · Open"));
    assert_eq!(
        f.click("b2b_agent #88 · Open"),
        Some(json!({"type":"open-pr","id":"org/b2b_agent#88"}))
    );
    f.key(KeyCode::Down);
    f.key(KeyCode::Up);
    assert!(f.lines().last().unwrap().contains("org/b2b_agent: Sync agent tools"));

    // Single PR matching cwd_name preserves the classic "PR #N" label and title-only footer.
    f.snapshot["project"]["prs"] = json!([
        {
            "key": "org/biz-tenon#42",
            "repo": "biz-tenon",
            "repoFullName": "org/biz-tenon",
            "number": 42,
            "title": "Local repo PR",
            "state": "open"
        }
    ]);
    f.refresh();
    assert!(f.screen().contains("PR #42 · Open"));
    assert!(!f.screen().contains("biz-tenon #42"));
    assert_eq!(
        f.click("PR #42 · Open"),
        Some(json!({"type":"open-pr","id":"org/biz-tenon#42"}))
    );
    f.key(KeyCode::Down);
    f.key(KeyCode::Up);
    let footer = f.lines().last().unwrap().clone();
    assert!(footer.contains("Local repo PR"));
    assert!(!footer.contains("org/biz-tenon:"));
}

#[test]
fn pressing_r_on_pr_row_refreshes_pr_and_ignores_non_pr_rows() {
    let mut f = Fixture::new(40, 28);
    f.snapshot["project"]["pr"] = json!({
        "number": 42,
        "title": "Add PR panel view",
        "state": "open",
        "baseRefName": "main"
    });
    f.refresh();

    // Pressing 'r' on non-PR rows ("Open in Cursor", "Terminal") returns None.
    assert_eq!(f.key(KeyCode::Char('r')), None);
    f.key(KeyCode::Down); // Terminal
    assert_eq!(f.key(KeyCode::Char('r')), None);

    // Focus the PR row via keyboard and press 'r' to trigger refresh-pr.
    f.key(KeyCode::Down); // PR #42 · Open
    assert!(f.lines().last().unwrap().contains("Add PR panel view"));
    assert_eq!(f.key(KeyCode::Char('r')), Some(json!({"type": "refresh-pr"})));
    assert!(f.lines().last().unwrap().contains("Refreshing PR…"));

    // Move focus to Changes (non-PR) and verify pressing 'r' returns None.
    f.key(KeyCode::Down); // Changes
    assert_eq!(f.key(KeyCode::Char('r')), None);

    // When PR has no title, focusing the PR row falls back to "↵ PR details  r Refresh".
    f.snapshot["project"]["pr"]["title"] = json!("");
    f.snapshot["notice"] = json!("Done");
    f.refresh();
    f.snapshot["notice"] = json!("");
    f.refresh();
    f.key(KeyCode::Up); // Back to PR #42 · Open
    assert!(f.lines().last().unwrap().contains("↵ PR details  r Refresh"));
}

#[test]
fn pr_card_uses_semantic_colors_readable_title_full_card_click_and_colored_changes() {
    let mut f = Fixture::new(48, 28);
    f.snapshot["project"]["changes"] = json!({"files": 3, "staged": 2, "added": 128, "removed": 31});
    f.snapshot["project"]["pr"] = json!({
        "number": 42,
        "title": "Clarify sidebar PR card",
        "state": "open",
        "baseRefName": "main",
        "additions": 84,
        "deletions": 9,
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "checks": {"total": 4, "passed": 2, "failed": 0, "pending": 2},
        "comments": {"total": 1, "unresolved": 0}
    });
    f.refresh();

    // Dedicated single-PR section heading appears above the PR card.
    let heading_row = f.row("Pull request");
    let pr_row = f.row("PR #42 · Open");
    let title_row = f.row("Clarify sidebar PR card");
    let status_row = f.row("Approved");
    assert!(heading_row < pr_row && pr_row < title_row && title_row < status_row);

    // Semantic colors: Open is green (Indexed(2)), pending checks ◐ is amber (Indexed(3)),
    // PR title is bright primary foreground (Color::Reset, NOT Indexed(8)).
    let buf = f.terminal.backend().buffer();
    let pr_line = &f.lines()[pr_row as usize];
    let open_col = pr_line[..pr_line.find("Open").unwrap()].chars().count() as u16;
    assert_eq!(buf[(open_col, pr_row)].fg, Color::Indexed(2));
    let pending_col = pr_line[..pr_line.find('◐').unwrap()].chars().count() as u16;
    assert_eq!(buf[(pending_col, pr_row)].fg, Color::Indexed(3));

    let title_line = &f.lines()[title_row as usize];
    let title_col = title_line[..title_line.find("Clarify").unwrap()].chars().count() as u16;
    assert_eq!(buf[(title_col, title_row)].fg, Color::Reset);

    // Clicking anywhere on the PR card (title or status sub-row) opens the PR view.
    assert_eq!(f.click("Clarify sidebar PR card"), Some(json!({"type": "open-pr"})));
    assert_eq!(f.click("Approved"), Some(json!({"type": "open-pr"})));

    // Changes row renders +added in green (Indexed(2)) and -removed in red (Indexed(1)).
    let changes_row = f.row("Changes ·");
    let changes_line = &f.lines()[changes_row as usize];
    let add_col = changes_line[..changes_line.find("+128").unwrap()].chars().count() as u16;
    let del_col = changes_line[..changes_line.find("-31").unwrap()].chars().count() as u16;
    let buf = f.terminal.backend().buffer();
    assert_eq!(buf[(add_col, changes_row)].fg, Color::Indexed(2));
    assert_eq!(buf[(del_col, changes_row)].fg, Color::Indexed(1));

    // Draft PR renders amber (Indexed(3)) state badge.
    f.snapshot["project"]["pr"]["state"] = json!("draft");
    f.refresh();
    let draft_row = f.row("PR #42 · Draft");
    let draft_line = &f.lines()[draft_row as usize];
    let draft_col = draft_line[..draft_line.find("Draft").unwrap()].chars().count() as u16;
    assert_eq!(f.terminal.backend().buffer()[(draft_col, draft_row)].fg, Color::Indexed(3));

    // Merged PR is filtered out of multi-PR lists while newer open PR stays visible.
    f.snapshot["project"]["prs"] = json!([
        {"key": "org/repo#42", "repo": "repo", "number": 42, "title": "Old merged PR", "state": "merged"},
        {"key": "org/repo#43", "repo": "repo", "number": 43, "title": "New open PR", "state": "open"}
    ]);
    f.refresh();
    assert!(!f.screen().contains("#42"));
    assert!(f.screen().contains("#43 · Open"));
    assert!(f.screen().contains("New open PR"));

    // Enabling showMergedPrs reveals merged PRs with purple Merged badge.
    f.snapshot["project"]["showMergedPrs"] = json!(true);
    f.refresh();
    assert!(f.screen().contains("#42 · Merged"));
    assert!(f.screen().contains("Old merged PR"));
    assert!(f.screen().contains("#43 · Open"));
}

#[test]
fn sidebar_error_banner_and_y_key_copy_full_unwrapped_message() {
    let mut f = Fixture::new(42, 40);
    let long_error = "工作目录不存在: /Users/henry/.codex/worktrees/a05a/jobright-autofill-mcp";
    f.snapshot["project"]["error"] = json!(long_error);
    f.refresh();
    assert!(f.screen().contains("/Users/henry/"));

    // Clicking any wrapped line of the error banner copies the full unwrapped message.
    assert_eq!(f.click("/Users/henry/"), None);
    assert_eq!(f.panel.take_copy().as_deref(), Some(long_error));
    assert!(f.lines().last().unwrap().contains("Copied error to clipboard"));

    // Pressing 'y' also copies the active project error.
    assert_eq!(f.key(KeyCode::Char('y')), None);
    assert_eq!(f.panel.take_copy().as_deref(), Some(long_error));

    // Clicking an active error notice in the footer copies that notice too.
    f.panel.report("Show Sidebar could not be completed", true);
    f.redraw();
    let footer_row = (f.lines().len() - 1) as u16;
    assert_eq!(f.click_at(footer_row, 2), None);
    assert_eq!(f.panel.take_copy().as_deref(), Some("Show Sidebar could not be completed"));
    assert!(f.lines().last().unwrap().contains("Copied error to clipboard"));
}
