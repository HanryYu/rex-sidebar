use super::Detail;
use crossterm::event::{Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers, MouseEvent, MouseEventKind};
use ratatui::{backend::TestBackend, style::{Color, Modifier}, Terminal};
use serde_json::{json, Value};
use unicode_width::UnicodeWidthStr;

struct Fixture {
    view: Detail,
    terminal: Terminal<TestBackend>,
}

impl Fixture {
    fn new(width: u16, height: u16) -> Self {
        Self { view: Detail::new(), terminal: Terminal::new(TestBackend::new(width, height)).unwrap() }
    }

    fn redraw(&mut self) { self.terminal.draw(|frame| self.view.draw(frame)).unwrap(); }

    fn receive(&mut self, snapshot: Value) {
        self.view.receive(snapshot);
        self.redraw();
    }

    fn lines(&self) -> Vec<String> {
        let buffer = self.terminal.backend().buffer();
        (0..buffer.area.height).map(|row| {
            let mut text = String::new();
            let mut col = 0;
            while col < buffer.area.width {
                let symbol = buffer[(col, row)].symbol();
                text.push_str(symbol);
                col += symbol.width().max(1) as u16;
            }
            text
        }).collect()
    }

    fn screen(&self) -> String { self.lines().join("\n") }

    fn event(&mut self, event: Event) -> Option<Value> {
        let result = self.view.event(event);
        self.redraw();
        result
    }

    fn key(&mut self, code: KeyCode) -> Option<Value> {
        self.event(Event::Key(KeyEvent::new(code, KeyModifiers::NONE)))
    }

    fn wheel(&mut self, kind: MouseEventKind) -> Option<Value> {
        self.event(Event::Mouse(MouseEvent { kind, column: 3, row: 2, modifiers: KeyModifiers::NONE }))
    }
}

fn task(text: &str) -> Value {
    json!({"task": {
        "label": "Dev", "pid": 42, "state": "running", "command": "bun run dev",
        "cwd": "/project", "logFile": "/private/dev.log", "text": text
    }})
}

fn numbered(count: usize) -> String {
    (0..count).map(|index| format!("line-{index:03}")).collect::<Vec<_>>().join("\n")
}

#[test]
fn task_status_keeps_running_pid_and_exit_code_from_the_opentui_view() {
    let mut fixture = Fixture::new(37, 10);
    fixture.receive(task("ready"));
    assert!(fixture.screen().contains("PID 42 · Running"));
    assert!(fixture.terminal.backend().buffer()[(0, 0)].modifier.contains(Modifier::BOLD));
    fixture.receive(json!({"task": {"label": "Dev", "pid": 42, "state": "done", "exitCode": 0, "text": "done"}}));
    assert!(fixture.screen().contains("PID 42 · Exited 0"));
    assert!(fixture.screen().contains("done"));
    fixture.receive(json!({"task": {"label": "Dev", "pid": 42, "state": "done", "exitCode": 17, "text": "failed"}}));
    assert!(fixture.screen().contains("PID 42 · Exited 17"));
    fixture.receive(json!({"task": {"label": "Dev", "pid": 42, "state": "done"}}));
    assert!(fixture.screen().contains("PID 42 · Exited ?"));
}

#[test]
fn task_defaults_to_follow_and_home_reveals_command_directory_and_log_path() {
    let mut fixture = Fixture::new(64, 8);
    fixture.receive(task(&numbered(30)));
    assert!(fixture.screen().contains("line-029"));
    assert!(!fixture.screen().contains("Command"));
    fixture.key(KeyCode::Home);
    let screen = fixture.screen();
    assert!(screen.contains("Command  bun run dev"));
    assert!(screen.contains("Directory  /project"));
    assert!(screen.contains("Log  /private/dev.log"));
    assert!(screen.contains("↑↓ Scroll · Home Details · End Follow · Esc Close"));
    assert_eq!(fixture.terminal.backend().buffer()[(0, 3)].fg, Color::Indexed(8));
    assert_eq!(fixture.view.offset, Some(0));
    fixture.key(KeyCode::End);
    assert_eq!(fixture.view.offset, None);
    assert!(fixture.screen().contains("line-029"));
    fixture.key(KeyCode::Home);
    fixture.key(KeyCode::Char('G'));
    assert_eq!(fixture.view.offset, None);
    assert!(fixture.screen().contains("line-029"));
}

#[test]
fn new_logs_follow_the_tail_but_do_not_move_a_paused_view() {
    let mut fixture = Fixture::new(64, 8);
    fixture.receive(task(&numbered(30)));
    fixture.receive(task(&numbered(35)));
    assert!(fixture.screen().contains("line-034"));
    fixture.key(KeyCode::Up);
    assert!(fixture.view.offset.is_some());
    let paused = fixture.screen();
    let offset = fixture.view.offset;
    fixture.receive(task(&numbered(40)));
    assert_eq!(fixture.view.offset, offset);
    assert_eq!(fixture.screen(), paused);
    fixture.key(KeyCode::End);
    assert!(fixture.screen().contains("line-039"));
    fixture.receive(task(&numbered(45)));
    assert!(fixture.screen().contains("line-044"));
}

#[test]
fn every_manual_scroll_pauses_follow_including_down_at_the_tail() {
    for code in [KeyCode::Up, KeyCode::Down, KeyCode::Char('k'), KeyCode::Char('j'), KeyCode::PageUp, KeyCode::PageDown] {
        let mut fixture = Fixture::new(64, 8);
        fixture.receive(task(&numbered(40)));
        let maximum = fixture.view.maximum();
        assert_eq!(fixture.key(code), None);
        let expected = match code {
            KeyCode::Up | KeyCode::Char('k') => maximum - 1,
            KeyCode::PageUp => maximum - 5,
            _ => maximum,
        };
        assert_eq!(fixture.view.offset, Some(expected));
        let paused = fixture.screen();
        fixture.receive(task(&numbered(45)));
        assert_eq!(fixture.screen(), paused, "manual scroll {code:?} resumed follow");
    }
    for (kind, distance) in [(MouseEventKind::ScrollUp, 3), (MouseEventKind::ScrollDown, 0)] {
        let mut fixture = Fixture::new(64, 8);
        fixture.receive(task(&numbered(40)));
        let maximum = fixture.view.maximum();
        assert_eq!(fixture.wheel(kind), None);
        assert_eq!(fixture.view.offset, Some(maximum - distance));
        let paused = fixture.screen();
        fixture.receive(task(&numbered(45)));
        assert_eq!(fixture.screen(), paused);
    }
}

#[test]
fn arrows_pages_and_wheel_move_the_original_row_offset_and_clamp_at_edges() {
    let mut fixture = Fixture::new(64, 8);
    fixture.receive(task(&numbered(40)));
    fixture.key(KeyCode::Home);
    fixture.key(KeyCode::Up);
    assert_eq!(fixture.view.offset, Some(0));
    fixture.key(KeyCode::PageDown);
    assert_eq!(fixture.view.offset, Some(5));
    fixture.key(KeyCode::Char('j'));
    assert_eq!(fixture.view.offset, Some(6));
    fixture.key(KeyCode::Char('k'));
    assert_eq!(fixture.view.offset, Some(5));
    fixture.wheel(MouseEventKind::ScrollDown);
    assert_eq!(fixture.view.offset, Some(8));
    fixture.wheel(MouseEventKind::ScrollUp);
    assert_eq!(fixture.view.offset, Some(5));
    fixture.key(KeyCode::PageUp);
    assert_eq!(fixture.view.offset, Some(0));
    fixture.wheel(MouseEventKind::ScrollUp);
    assert_eq!(fixture.view.offset, Some(0));
    fixture.key(KeyCode::End);
    fixture.key(KeyCode::PageDown);
    assert_eq!(fixture.view.offset, Some(fixture.view.maximum()));
}

#[test]
fn a_temporarily_shorter_snapshot_clamps_rendering_without_discarding_the_anchor() {
    let mut fixture = Fixture::new(64, 8);
    let original = task(&numbered(40));
    fixture.receive(original.clone());
    fixture.key(KeyCode::Up);
    let offset = fixture.view.offset;
    let screen = fixture.screen();
    fixture.receive(task("short log"));
    assert_eq!(fixture.view.offset, offset);
    assert!(fixture.screen().contains("short log"));
    fixture.receive(original);
    assert_eq!(fixture.screen(), screen);
    assert_eq!(fixture.view.offset, offset);
}

#[test]
fn closing_keys_only_emit_close_preview_and_other_input_is_inert() {
    let mut fixture = Fixture::new(64, 8);
    fixture.receive(task(&numbered(30)));
    let before = fixture.screen();
    let invocation = fixture.view.task.clone();
    for (code, modifiers) in [
        (KeyCode::Esc, KeyModifiers::NONE),
        (KeyCode::Char('q'), KeyModifiers::NONE),
        (KeyCode::Char('c'), KeyModifiers::CONTROL),
        (KeyCode::Char('d'), KeyModifiers::CONTROL),
    ] {
        assert_eq!(fixture.event(Event::Key(KeyEvent::new(code, modifiers))), Some(json!({"type": "close-preview"})));
        assert_eq!(fixture.view.task, invocation);
        assert_eq!(fixture.screen(), before);
    }
    for code in [KeyCode::Char('c'), KeyCode::Char('d'), KeyCode::Enter, KeyCode::Char('x')] {
        assert_eq!(fixture.key(code), None);
    }
    assert_eq!(fixture.event(Event::Paste("rm -rf /\n".to_owned())), None);
    let mut release = KeyEvent::new(KeyCode::Char('q'), KeyModifiers::NONE);
    release.kind = KeyEventKind::Release;
    assert_eq!(fixture.event(Event::Key(release)), None);
    assert_eq!(fixture.screen(), before);
    assert_eq!(fixture.view.offset, None);
}

#[test]
fn truncation_empty_output_and_reported_errors_keep_the_original_messages() {
    let mut fixture = Fixture::new(80, 12);
    let mut snapshot = task("");
    snapshot["task"]["truncated"] = json!(true);
    fixture.receive(snapshot);
    assert!(fixture.screen().contains("[Earlier output omitted · showing recent log tail]"));
    assert!(fixture.screen().contains("[No output yet]"));
    let empty_row = fixture.lines().iter().position(|line| line.contains("[No output yet]")).unwrap() as u16;
    assert_eq!(fixture.terminal.backend().buffer()[(0, empty_row)].fg, Color::Indexed(8));
    let before = fixture.screen();
    fixture.view.report("informational notice", false);
    fixture.redraw();
    assert_eq!(fixture.screen(), before);
    fixture.view.report("\x1b[31m读取失败\x1b[0m\n请重试", true);
    fixture.redraw();
    assert!(fixture.screen().contains("读取失败"));
    assert!(fixture.screen().contains("请重试"));
    assert!(!fixture.screen().contains("[No output yet]"));
    assert!(fixture.lines()[0].starts_with("Task"));
    assert_eq!(fixture.terminal.backend().buffer()[(0, 1)].fg, Color::Indexed(1));
    fixture.receive(json!({"task": {"error": "No such task"}}));
    assert!(fixture.screen().contains("No such task"));
    fixture.receive(Value::Null);
    assert!(!fixture.screen().contains("No such task"));
}

#[test]
fn chinese_graphemes_and_ansi_payloads_are_safe_and_wrap_without_using_the_last_column() {
    let mut fixture = Fixture::new(41, 6);
    let payload = format!("\x1b]52;c;AAAA\x07\u{202e}{}\n尾部", "中".repeat(20_000));
    fixture.receive(task(&payload));
    assert!(fixture.screen().contains("尾部"));
    assert!(fixture.view.lines.iter().all(|line| UnicodeWidthStr::width(line.text.as_str()) <= 40));
    assert!(!fixture.view.lines.iter().any(|line| line.text.chars().any(|c| matches!(c, '\u{1b}' | '\u{7}' | '\u{202e}'))));
    for row in 0..6 { assert_eq!(fixture.terminal.backend().buffer()[(40, row)].symbol(), " "); }
    fixture.receive(task("中文e\u{301}\t末尾\r\n\x1b[31m红色\x1b[0m\r下一行"));
    assert!(fixture.view.lines.iter().any(|line| line.text == "中文e\u{301}    末尾"));
    assert!(fixture.view.lines.iter().any(|line| line.text == "红色"));
    assert!(fixture.view.lines.iter().any(|line| line.text == "下一行"));
    assert!(fixture.view.lines.iter().any(|line| line.text.contains("e\u{301}")));
}

#[test]
fn metadata_is_single_line_sanitized_and_can_wrap_in_a_narrow_view() {
    let mut fixture = Fixture::new(18, 25);
    fixture.receive(json!({"task": {
        "label": "开发\n任务\x1b[31m", "pid": 42, "state": "running",
        "command": "bun\tdev\n服务", "cwd": "/项目\r目录", "logFile": "/私有\u{202e}/日志", "text": "ready"
    }}));
    fixture.key(KeyCode::Home);
    let text = fixture.view.lines.iter().map(|line| line.text.as_str()).collect::<Vec<_>>().join("");
    assert!(text.contains("Command  bun dev 服务"));
    assert!(text.contains("Directory  /项目 目录"));
    assert!(text.contains("Log  /私有/日志"));
    assert!(fixture.view.lines.iter().all(|line| UnicodeWidthStr::width(line.text.as_str()) <= 17));
    assert!(!fixture.screen().contains('\u{1b}'));
}

#[test]
fn resize_rewraps_cached_content_but_keeps_the_numeric_scroll_anchor() {
    let mut fixture = Fixture::new(64, 8);
    fixture.receive(task(&numbered(30)));
    fixture.key(KeyCode::Home);
    fixture.key(KeyCode::PageDown);
    let offset = fixture.view.offset;
    fixture.terminal.backend_mut().resize(12, 8);
    fixture.terminal.resize(ratatui::layout::Rect::new(0, 0, 12, 8)).unwrap();
    fixture.redraw();
    assert_eq!(fixture.view.width, 11);
    assert_eq!(fixture.view.offset, offset);
    assert!(fixture.view.lines.iter().all(|line| UnicodeWidthStr::width(line.text.as_str()) <= 11));
    fixture.key(KeyCode::End);
    assert!(fixture.screen().contains("line-029"));
}

#[test]
fn tiny_views_have_no_body_and_page_navigation_still_advances_at_least_one_row() {
    for (width, height) in [(1, 1), (2, 1), (2, 2), (4, 3)] {
        let mut fixture = Fixture::new(width, height);
        fixture.receive(task(&numbered(3)));
        fixture.key(KeyCode::Home);
        fixture.key(KeyCode::PageDown);
        assert_eq!(fixture.view.offset, Some(1));
        fixture.key(KeyCode::PageUp);
        assert_eq!(fixture.view.offset, Some(0));
        for row in 0..height {
            assert_eq!(fixture.terminal.backend().buffer()[(width - 1, row)].symbol(), " ");
        }
    }
}

#[test]
fn agy_task_without_pid_renders_details_and_stoppable_task_confirms_before_stopping() {
    let mut fixture = Fixture::new(72, 12);
    fixture.receive(json!({"task": {
        "id": "agy-sub", "label": "Codebase Researcher", "kind": "subagent", "state": "running",
        "command": "Inspect hooks", "cwd": "/project", "elapsed": "00:42", "stoppable": false,
        "text": "→ read_file (hooks.md)"
    }}));
    assert!(fixture.screen().contains("Codebase Researcher · subagent · Running"));
    assert!(fixture.screen().contains("→ read_file (hooks.md)"));
    assert!(!fixture.screen().contains("x Stop"));
    assert_eq!(fixture.key(KeyCode::Char('x')), None);

    fixture.receive(json!({"task": {
        "id": "agy-cmd", "label": "Dev Server", "kind": "command", "pid": 4242, "state": "running",
        "command": "bun run dev", "cwd": "/project", "logFile": "/tmp/task-1.log", "stoppable": true,
        "text": "listening"
    }}));
    assert!(fixture.screen().contains("x Stop"));
    assert_eq!(fixture.key(KeyCode::Char('x')), None);
    assert!(fixture.screen().contains("Press x again to stop task"));
    assert_eq!(fixture.key(KeyCode::Esc), None);
    assert!(fixture.screen().contains("x Stop"));
    assert_eq!(fixture.key(KeyCode::Char('x')), None);
    assert_eq!(fixture.key(KeyCode::Char('x')), Some(json!({"type": "stop-task", "id": "agy-cmd"})));

    // Shift+X confirms force kill (SIGKILL), r restarts, f focuses script pane.
    fixture.receive(json!({"task": {
        "id": "dev", "label": "Dev Server", "kind": "script-pane", "pid": 5151, "state": "running",
        "command": "npm run dev", "cwd": "/project", "stoppable": true, "restartable": true, "focusable": true,
        "text": "Interactive terminal pane"
    }}));
    let screen = fixture.screen();
    assert!(screen.contains("f Focus") && screen.contains("x Stop") && screen.contains("X Kill") && screen.contains("r Restart"));
    assert_eq!(fixture.key(KeyCode::Char('X')), None);
    assert!(fixture.screen().contains("Press X again to force kill"));
    assert_eq!(fixture.key(KeyCode::Esc), None);
    assert_eq!(fixture.key(KeyCode::Char('X')), None);
    assert_eq!(fixture.key(KeyCode::Char('X')), Some(json!({"type": "stop-task", "id": "dev", "force": true})));
    assert_eq!(fixture.key(KeyCode::Char('r')), Some(json!({"type": "restart-task", "id": "dev"})));
    assert_eq!(fixture.key(KeyCode::Char('f')), Some(json!({"type": "focus-script-pane", "id": "dev"})));
}

#[test]
fn subagent_progress_view_pins_checklist_and_toggles_prompt_with_p() {
    let mut fixture = Fixture::new(84, 18);
    fixture.receive(json!({"task": {
        "id": "agy-sub-1",
        "label": "OAuth Revocation Developer",
        "kind": "subagent",
        "subagentId": "354ef0f5-81c8-4003-a393-60efe89db91d",
        "typeName": "self",
        "model": "gemini-4-pro",
        "state": "running",
        "elapsed": "04:20",
        "lastUpdated": "18:16:19",
        "command": "Implement family-scoped revocation across swan and magpie.",
        "cwd": "/project",
        "logFile": "/brain/354ef0f5/transcript.jsonl",
        "stoppable": false,
        "turnCount": 12,
        "toolCount": 28,
        "tokens": "120k ctx · 4.2k out",
        "stepsDone": 1,
        "stepsTotal": 3,
        "currentActivity": "● Implement swan changes",
        "steps": [
            {"title": "Create git worktrees", "status": "done"},
            {"title": "Implement swan changes", "status": "in_progress"},
            {"title": "Run verification tests", "status": "pending"}
        ],
        "events": [
            {"time": "18:10:01", "kind": "thinking", "text": "💭 Checking branch baselines"},
            {"time": "18:10:02", "kind": "tool", "text": "→ run_command  Create worktree  ✓"},
            {"time": "18:12:15", "kind": "step", "text": "☑ Steps 1/3 · Implement swan changes"},
            {"time": "18:14:00", "kind": "ok", "text": "✓ Run magpie tests (11s, exit 0)"},
            {"time": "18:16:19", "kind": "reply", "text": "▸ magpie tests passed (79/79)"}
        ],
        "text": "fallback"
    }}));

    let screen = fixture.screen();
    assert!(screen.contains("OAuth Revocation Developer · subagent · Running · 04:20 · 1/3"));
    assert!(screen.contains("Model gemini-4-pro · Steps 1/3 · Turns 12 · Tools 28"));
    assert!(screen.contains("Now  ● Implement swan changes"));
    assert!(screen.contains("✓ Create git worktrees"));
    assert!(screen.contains("● Implement swan changes"));
    assert!(screen.contains("○ Run verification tests"));
    assert!(screen.contains("magpie tests passed (79/79)"));
    assert!(screen.contains("p Prompt"));

    // Pressing 'p' jumps to the top to inspect the full Prompt while keeping the pinned header.
    assert_eq!(fixture.key(KeyCode::Char('p')), None);
    let prompt_screen = fixture.screen();
    assert!(prompt_screen.contains("Prompt"));
    assert!(prompt_screen.contains("Implement family-scoped revocation"));
    assert!(prompt_screen.contains("✓ Create git worktrees"));

    // Pressing 'p' again returns to follow-tail mode.
    assert_eq!(fixture.key(KeyCode::Char('p')), None);
    assert_eq!(fixture.view.offset, None);
    assert!(fixture.screen().contains("magpie tests passed (79/79)"));

    // Tiny view degrades gracefully without panicking.
    let mut tiny = Fixture::new(24, 6);
    tiny.receive(fixture.view.task.clone());
    assert!(tiny.screen().contains("Task") || tiny.screen().contains("OAuth"));
}

#[test]
fn subagent_conversation_renders_parent_followups_subagent_replies_and_reports() {
    let mut fixture = Fixture::new(80, 26);
    fixture.receive(json!({"task": {
        "id": "agy-sub-conv",
        "label": "Conversation Auditor",
        "kind": "subagent",
        "state": "done",
        "elapsed": "01:12",
        "command": "Audit hooks and return full findings.",
        "events": [
            {"time": "10:00:01", "kind": "thinking", "text": "💭 Line 1 thinking.\nLine 2 thinking."},
            {"time": "10:00:02", "kind": "tool", "text": "→ read_file  workspace/agy_tasks.py  ✓"},
            {"time": "10:00:05", "kind": "reply", "text": "▸ First assistant update.\nSecond line of reply."},
            {"time": "10:00:10", "kind": "message", "text": "← Parent: Follow-up question\nPlease verify Codex too."},
            {"time": "10:00:20", "kind": "report", "target": "Parent", "text": "▸ All checks passed.\nReady to merge."}
        ],
        "text": "fallback"
    }}));

    let all_text = fixture.view.lines.iter().map(|r| r.text.as_str()).collect::<Vec<_>>().join("\n");
    assert!(all_text.contains("Prompt"));
    assert!(all_text.contains("Conversation"));
    assert!(all_text.contains("10:00:01  💭 Thinking"));
    assert!(all_text.contains("  Line 2 thinking."));
    assert!(all_text.contains("10:00:02  → read_file  workspace/agy_tasks.py  ✓"));
    assert!(all_text.contains("10:00:05  ▸ Subagent"));
    assert!(all_text.contains("  Second line of reply."));
    assert!(all_text.contains("10:00:10  ← Parent"));
    assert!(all_text.contains("  Please verify Codex too."));
    assert!(all_text.contains("10:00:20  ▸ Subagent → Parent"));
    assert!(all_text.contains("  Ready to merge."));
}

#[test]
fn subagent_popup_copies_full_conversation_latest_reply_and_header_button() {
    use crossterm::event::MouseButton;
    let mut fixture = Fixture::new(80, 20);
    fixture.receive(json!({"task": {
        "id": "agy-sub-copy",
        "label": "Copy Tester",
        "kind": "subagent",
        "state": "done",
        "elapsed": "00:35",
        "command": "Inspect the deleted worktree error and explain why.",
        "steps": [
            {"title": "Inspect launcher.py", "status": "done"},
            {"title": "Verify fix", "status": "in_progress"}
        ],
        "events": [
            {"time": "10:00:01", "kind": "reply", "text": "▸ Intermediate update."},
            {"time": "10:00:05", "kind": "message", "text": "← Parent: Follow up question"},
            {"time": "10:00:10", "kind": "report", "target": "Parent", "text": "▸ Final unwrapped answer.\nLine 2 of answer."}
        ],
        "text": "fallback"
    }}));

    // Top-right [y Copy] button is rendered on row 0.
    assert!(fixture.lines()[0].contains("[y Copy]"));

    // Pressing 'y' copies full unwrapped conversation + prompt + steps.
    assert_eq!(fixture.key(KeyCode::Char('y')), None);
    let full = fixture.view.take_copy().expect("full copy payload");
    assert!(full.contains("## Prompt\nInspect the deleted worktree error and explain why."));
    assert!(full.contains("✓ Inspect launcher.py"));
    assert!(full.contains("10:00:05  ← Parent\nFollow up question"));
    assert!(full.contains("10:00:10  ▸ Subagent → Parent\nFinal unwrapped answer.\nLine 2 of answer."));
    assert!(fixture.screen().contains("Copied conversation to clipboard"));

    // Pressing 'Y' copies only the latest reply/report body.
    assert_eq!(fixture.key(KeyCode::Char('Y')), None);
    let latest = fixture.view.take_copy().expect("latest reply payload");
    assert_eq!(latest, "Final unwrapped answer.\nLine 2 of answer.");
    assert!(fixture.screen().contains("Copied latest reply to clipboard"));

    // Clicking [y Copy] on row 0 triggers full copy.
    let btn_col = fixture.lines()[0].find("[y Copy]").unwrap() as u16;
    assert_eq!(fixture.event(Event::Mouse(MouseEvent {
        kind: MouseEventKind::Down(MouseButton::Left),
        column: btn_col + 2,
        row: 0,
        modifiers: KeyModifiers::NONE,
    })), None);
    assert_eq!(fixture.event(Event::Mouse(MouseEvent {
        kind: MouseEventKind::Up(MouseButton::Left),
        column: btn_col + 2,
        row: 0,
        modifiers: KeyModifiers::NONE,
    })), None);
    let clicked = fixture.view.take_copy().expect("header button copy payload");
    assert!(clicked.contains("## Conversation"));
}
