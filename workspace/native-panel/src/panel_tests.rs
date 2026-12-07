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
    // Running script pane appears in Running and focuses on click.
    f.snapshot["scriptPanes"] = json!([{"id": "menu", "blockId": "block:pane-1", "label": "Menu"}]);
    f.refresh();
    assert!(!f.screen().contains("Run Menu"));
    assert_eq!(f.click("Menu"), Some(json!({"type":"focus-script-pane","id":"menu"})));
}

#[test]
fn agy_tasks_appear_under_running_and_open_preview_without_draft_button() {
    let mut f = Fixture::new(40, 30);
    f.snapshot["provider"] = json!("agy");
    f.snapshot["project"]["agentTasks"] = json!([
        {"id": "agy-123", "label": "Run backend tests", "command": "cargo test", "cwd": "/project",
         "pid": 4242, "started": "Fri Dec 5 01:00:00 2026", "elapsed": "05:12", "detail": "05:12",
         "state": "running", "kind": "command", "stoppable": true},
        {"id": "agy-sub", "label": "Codebase Researcher", "command": "Audit hooks", "cwd": "/project",
         "detail": "agent", "state": "running", "kind": "subagent", "stoppable": false}
    ]);
    f.refresh();
    assert!(!f.screen().contains("AGY /tasks"));
    assert!(f.screen().contains("Running · 2"));
    assert!(f.screen().contains("05:12"));
    assert!(f.screen().contains("agent"));
    assert_eq!(f.click("Run backend tests"), Some(json!({"type":"open-agent-task","id":"agy-123"})));
    assert_eq!(f.click("Codebase Researcher"), Some(json!({"type":"open-agent-task","id":"agy-sub"})));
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
