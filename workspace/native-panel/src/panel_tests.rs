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

fn scripts_fixture(width: u16, height: u16) -> Fixture {
    let mut f = Fixture::new(width, height);
    f.panel = Panel::scripts();
    f.snapshot = json!({"token": 7, "revision": 12, "candidates": [
        {"id":"dev", "label":"Dev server", "command":"bun run dev", "cwd":".", "source":"package.json"},
        {"id":"api", "label":"API", "command":"make serve", "cwd":"services/api", "source":"Makefile"}
    ], "error":null, "truncated":false});
    f.refresh();
    f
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
        assert_eq!(f.click("Pick existing script"), Some(json!({"type":"open-scripts"})));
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
fn script_candidate_rows_review_before_explicit_add_and_never_run() {
    let mut f = scripts_fixture(52, 18);
    assert!(!f.screen().contains("bun run dev"));
    assert_eq!(f.click("services/api"), None);
    assert!(!f.screen().contains("Working directory"));
    assert_eq!(f.click("API"), None);
    assert!(f.screen().contains("make serve"));
    assert!(f.screen().contains("Working directory"));
    assert!(f.screen().contains("services/api"));
    assert!(f.screen().contains("Command · not run"));
    assert_eq!(f.key(KeyCode::Esc), None);
    assert!(!f.screen().contains("make serve"));
    assert_eq!(f.key(KeyCode::Home), None);
    assert_eq!(f.key(KeyCode::Enter), None);
    assert!(f.screen().contains("bun run dev"));
    assert_eq!(f.click("Add script"), Some(json!({"type":"add-script","id":"dev","token":7,"revision":12})));
    assert!(f.screen().contains("Adding script"));
    assert_eq!(f.key(KeyCode::Enter), None);
    assert_eq!(f.key(KeyCode::Esc), None);
    assert_eq!(f.key(KeyCode::Esc), Some(json!({"type":"close-preview"})));
}

#[test]
fn script_candidates_reject_drags_and_changed_snapshots() {
    let mut f = scripts_fixture(52, 18);
    let row = f.row("Dev server");
    f.mouse(row, MouseEventKind::Down(MouseButton::Left));
    f.mouse(row, MouseEventKind::Drag(MouseButton::Left));
    assert_eq!(f.mouse(row, MouseEventKind::Up(MouseButton::Left)), None);
    assert!(!f.screen().contains("bun run dev"));
    f.mouse(row, MouseEventKind::Down(MouseButton::Left));
    f.snapshot["token"] = json!(8);
    f.refresh();
    assert_eq!(f.mouse(row, MouseEventKind::Up(MouseButton::Left)), None);
    f.click("Dev server");
    let add = f.row("Add script");
    f.mouse(add, MouseEventKind::Down(MouseButton::Left));
    f.snapshot["candidates"][0]["command"] = json!("bun run changed");
    f.refresh();
    assert_eq!(f.mouse(add, MouseEventKind::Up(MouseButton::Left)), None);
    assert!(!f.screen().contains("bun run changed"));
    assert!(f.screen().contains("Script list changed"));
}

#[test]
fn script_candidates_show_empty_errors_and_allow_retry_after_failure() {
    let mut f = scripts_fixture(60, 18);
    f.snapshot["candidates"] = json!([]);
    f.snapshot["error"] = json!("Discovery failed");
    f.snapshot["truncated"] = json!(true);
    f.refresh();
    assert!(f.screen().contains("No scripts available"));
    assert!(f.screen().contains("! Discovery failed"));
    assert!(f.screen().contains("Discovery limit reached"));
    assert_eq!(f.key(KeyCode::Enter), None);
    assert_eq!(f.key(KeyCode::Esc), Some(json!({"type":"close-preview"})));
    f = scripts_fixture(60, 18);
    f.key(KeyCode::Enter);
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"add-script","id":"dev","token":7,"revision":12})));
    f.snapshot["error"] = json!("Selection changed; choose again");
    f.snapshot["revision"] = json!(13);
    f.refresh();
    assert!(f.screen().contains("Selection changed"));
    assert!(!f.screen().contains("Adding script"));
    assert_eq!(f.click("API"), None);
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type":"add-script","id":"api","token":7,"revision":13})));
    f.panel.report("Request refused", true);
    f.redraw();
    assert!(f.screen().contains("Request refused"));
    assert_eq!(f.key(KeyCode::Char('q')), Some(json!({"type":"close-preview"})));
}

#[test]
fn script_candidates_scroll_with_keys_wheel_and_long_confirmation() {
    let mut f = scripts_fixture(28, 10);
    f.snapshot["candidates"] = (0..20).map(|i| json!({"id":format!("script-{i}"),
        "label":format!("Workflow {i}"), "command":"x".repeat(400) + " LAST_ARGUMENT",
        "cwd":".", "source":"scripts"})).collect();
    f.refresh();
    f.key(KeyCode::End);
    assert!(f.screen().contains("Workflow 19"));
    f.key(KeyCode::Enter);
    for _ in 0..4 { f.key(KeyCode::PageDown); }
    assert!(f.lines().iter().map(|line| line.trim_end()).collect::<String>().contains("LAST_ARGUMENT"));
    f.key(KeyCode::Esc);
    f.key(KeyCode::Home);
    f.mouse(1, MouseEventKind::ScrollDown);
    assert!(!f.screen().contains("Workflow 0"));
    assert_eq!(f.key(KeyCode::Char('q')), Some(json!({"type":"close-preview"})));
}

#[test]
fn script_save_error_resets_pending_even_with_unchanged_candidates_and_revision() {
    let mut f = scripts_fixture(60, 18);
    f.snapshot["token"] = json!(u64::MAX);
    f.snapshot["revision"] = json!(u64::MAX - 1);
    f.refresh();
    for _ in 0..2 {
        assert_eq!(f.click("Dev server"), None);
        assert_eq!(f.key(KeyCode::Enter), Some(json!({
            "type":"add-script", "id":"dev", "token":u64::MAX, "revision":u64::MAX - 1
        })));
        f.snapshot["error"] = json!("Cannot save selection");
        f.refresh();
        assert!(f.screen().contains("Cannot save selection"));
        assert!(!f.screen().contains("Adding script"));
        assert!(!f.screen().contains("Working directory"));
    }
}

#[test]
fn script_confirmation_keeps_add_visible_while_reviewing_multiline_command() {
    let mut f = scripts_fixture(52, 10);
    f.snapshot["candidates"][0]["command"] = json!("first line\n".to_owned() + &"x".repeat(600) + "\nLAST_LINE");
    f.refresh();
    f.key(KeyCode::Enter);
    f.key(KeyCode::End);
    assert!(f.screen().contains("LAST_LINE"));
    assert!(f.lines().last().unwrap().contains("Add script"));
    f.key(KeyCode::Home);
    assert!(f.screen().contains("first line"));
    assert_eq!(f.click("Back"), None);
    assert!(!f.screen().contains("first line"));
}
