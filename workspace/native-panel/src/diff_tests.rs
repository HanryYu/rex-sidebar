use crate::{diff::Diff, diff_content::{parse_diff, Kind}};
use crossterm::event::{Event, KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::{backend::TestBackend, style::{Color, Modifier}, Terminal};
use serde_json::{json, Value};
use unicode_width::UnicodeWidthStr;

struct Fixture { view: Diff, terminal: Terminal<TestBackend> }
impl Fixture {
    // The native renderer reserves the terminal's final column.
    fn new(width: u16, height: u16, text: &str) -> Self {
        let mut view = Diff::new();
        view.receive(json!({"title":"Changes", "text":text}));
        let mut fixture = Self { view, terminal: Terminal::new(TestBackend::new(width + 1, height)).unwrap() };
        fixture.redraw();
        fixture
    }
    fn redraw(&mut self) { self.terminal.draw(|frame| self.view.draw(frame)).unwrap(); }
    fn resize(&mut self, width: u16, height: u16) {
        self.terminal.backend_mut().resize(width + 1, height);
        self.terminal.resize(ratatui::layout::Rect::new(0, 0, width + 1, height)).unwrap();
        self.redraw();
    }
    fn lines(&self) -> Vec<String> {
        let buffer = self.terminal.backend().buffer();
        (0..buffer.area.height).map(|row| {
            let mut text = String::new();
            for col in 0..buffer.area.width {
                let cell = &buffer[(col, row)];
                // A wide grapheme's trailing cell is a placeholder, not another space.
                if col > 0 && buffer[(col - 1, row)].symbol().width() > 1 { continue; }
                text.push_str(cell.symbol());
            }
            text.trim_end().to_owned()
        }).collect()
    }
    fn screen(&self) -> String { self.lines().join("\n") }
    fn event(&mut self, event: Event) -> Option<Value> {
        let action = self.view.event(event);
        self.redraw();
        action
    }
    fn key(&mut self, code: KeyCode) -> Option<Value> { self.event(Event::Key(KeyEvent::new(code, KeyModifiers::NONE))) }
    fn mouse(&mut self, x: u16, y: u16, kind: MouseEventKind) -> Option<Value> {
        self.event(Event::Mouse(MouseEvent { column: x, row: y, kind, modifiers: KeyModifiers::NONE }))
    }
}

#[test]
fn unified_changes_renders_true_line_numbers_and_jumps_to_a_final_short_hunk() {
    let mut f = Fixture::new(72, 18, &[
        "相对 HEAD（暂存 + 未暂存）",
        "diff --git a/src/first.ts b/src/first.ts",
        "index 1234567..abcdef0 100644",
        "--- a/src/first.ts", "+++ b/src/first.ts",
        "@@ -10,2 +20,3 @@ setup", " context", "-before", "+after",
        "++++ actual content, not a file header",
        "@@ -99 +100 @@ teardown", "-old tail", "+new tail",
        "diff --git a/src/second.ts b/src/second.ts", "new file mode 100644",
        "--- /dev/null", "+++ b/src/second.ts", "@@ -0,0 +1 @@", "+second file",
    ].join("\n"));
    let first = f.screen();
    assert!(first.contains(" 10  20  │   context"), "{first}");
    assert!(first.contains(" 11      │ − before"), "{first}");
    assert!(first.contains("     22  │ + +++ actual content"), "{first}");
    assert!(!first.contains("index 1234567"));
    f.key(KeyCode::Char('n'));
    assert!(f.screen().contains("teardown"));
    assert!(!f.screen().contains("setup"));
    f.key(KeyCode::Char('N'));
    assert!(f.screen().contains("setup"));
    f.key(KeyCode::Char(']'));
    f.resize(28, 18);
    assert!(f.screen().contains("second file"));
    f.resize(110, 18);
    let first_file = f.lines().iter().position(|line| line.starts_with("  M src/first.ts")).unwrap() as u16;
    assert!(first_file > 0);
    let rail_selected = first_file + 1;
    assert!(f.terminal.backend().buffer()[(0, rail_selected)].modifier.contains(Modifier::REVERSED));
    assert!(!f.terminal.backend().buffer()[(0, first_file)].modifier.contains(Modifier::REVERSED));
    f.mouse(4, first_file, MouseEventKind::Down(MouseButton::Left));
    f.mouse(4, first_file, MouseEventKind::Up(MouseButton::Left));
    assert!(f.screen().contains("actual content"));
    assert!(!f.screen().contains("second file"));
}

#[test]
fn changes_preserves_wrapped_source_metadata_and_hides_untracked_contents() {
    let mut f = Fixture::new(26, 25, &[
        "HEAD 尚不存在；相对空树（暂存 + 未暂存）".to_owned(),
        "diff --git \"a/src/\\346\\225\\260\\346\\215\\256.txt\" \"b/src/\\346\\225\\260\\346\\215\\256.txt\"".into(),
        "new file mode 100644".into(), "--- /dev/null".into(),
        "+++ \"b/src/\\346\\225\\260\\346\\215\\256.txt\"".into(),
        "@@ -0,0 +9 @@".into(), format!("+{} 마지막", "中文".repeat(12)),
        "\\ No newline at end of file".into(), "[Diff 超过 512KiB，显示已截断]".into(), "".into(),
        "未跟踪文件（计入 Changes 数量；不展开文件正文）:".into(), "  notes draft.md".into(),
    ].join("\n"));
    let rows = f.lines();
    assert!(rows.iter().all(|line| line.width() <= 26));
    let screen = rows.join("\n");
    assert!(screen.contains("src/数据.txt"), "{screen}");
    assert!(screen.contains("마지막"), "{screen}");
    assert!(rows.iter().any(|row| row.contains('↳')));
    assert!(rows[0].contains("2+ files"));
    assert!(!rows[0].contains("+1"));
    f.key(KeyCode::Char(']'));
    f.resize(35, 20);
    let screen = f.screen();
    assert!(screen.contains("notes draft.md"));
    assert!(screen.contains("contents not shown"));
    assert!(screen.contains("已截断"));
}

#[test]
fn short_hunk_surfaces_fill_code_tail_but_not_gutter_or_reserved_column() {
    let mut f = Fixture::new(72, 18, "diff --git a/file b/file\n@@ -1 +1 @@ first\n-old\n+new\n@@ -99 +100 @@ final\n-tail\n+끝");
    let add = Color::Rgb(1, 28, 3);
    let remove = Color::Rgb(31, 2, 3);
    f.view.set_surface(Some(add), Some(remove));
    f.redraw();
    f.key(KeyCode::Char('n'));
    let lines = f.lines();
    assert!(lines[3].contains("final"), "{}", f.screen());
    assert!(!f.screen().contains("first"));
    let removed = lines.iter().position(|line| line.contains("− tail")).unwrap() as u16;
    let added = lines.iter().position(|line| line.contains("+ 끝")).unwrap() as u16;
    let buffer = f.terminal.backend().buffer();
    assert_eq!(buffer[(0, removed)].bg, Color::Reset);
    assert_eq!(buffer[(9, removed)].bg, Color::Reset); // gutter's vertical separator
    assert_eq!(buffer[(10, removed)].bg, remove);
    assert_eq!(buffer[(11, removed)].fg, Color::Indexed(1));
    assert_eq!(buffer[(13, removed)].fg, Color::Reset); // code keeps the terminal foreground
    assert_eq!(buffer[(71, removed)].bg, remove);
    assert_eq!(buffer[(71, added)].bg, add);
    assert_eq!(buffer[(72, added)].bg, Color::Reset);
    assert_eq!(buffer[(0, 3)].fg, Color::Indexed(6));
    assert!(buffer[(0, 0)].modifier.contains(Modifier::BOLD));
    // A short final hunk may sit beyond the usual final-page offset.
    f.key(KeyCode::Down);
    assert!(f.lines()[3].contains("final"));
    f.key(KeyCode::Char('N'));
    assert!(f.lines()[3].contains("first"));
    assert_eq!(f.key(KeyCode::Esc), Some(json!({"type":"close-preview"})));
}

#[test]
fn parser_preserves_space_paths_and_git_byte_quoted_utf8() {
    let patch = parse_diff(&json!([
        "diff --git a/long path with b/slash/name.txt b/long path with b/slash/name.txt",
        "--- a/long path with b/slash/name.txt\t", "+++ b/long path with b/slash/name.txt\t",
        "@@ -10 +20 @@", "-old", "+new",
        "diff --git \"a/\\346\\225\\260\\346\\215\\256.txt\" \"b/\\346\\225\\260\\346\\215\\256.txt\"",
        "old mode 100644", "new mode 100755",
        "diff --git a/old name b/new name", "similarity index 100%",
        "rename from old name", "rename to new name",
        "diff --git a/source b/copied", "copy from source", "copy to copied",
    ].join("\n")));
    assert!(patch.notes.is_empty(), "{:?}", patch.notes);
    assert_eq!(patch.files[0].path, "long path with b/slash/name.txt");
    assert_eq!(patch.files[0].lines[1].old, Some(10));
    assert_eq!(patch.files[0].lines[2].next, Some(20));
    assert_eq!(patch.files[1].path, "数据.txt");
    assert_eq!(patch.files[1].lines.len(), 2);
    assert_eq!(patch.files[2].status, 'R');
    assert_eq!(patch.files[2].previous.as_deref(), Some("old name"));
    assert_eq!(patch.files[2].path, "new name");
    assert_eq!(patch.files[3].status, 'C');
    assert_eq!(patch.files[3].previous.as_deref(), Some("source"));
}

#[test]
fn parser_keeps_header_shaped_content_numbering_and_no_newline_markers() {
    let patch = parse_diff(&json!("--- a/a space\t\n+++ b/a space\t\n@@ -7,2 +19,2 @@\n--- old content\n+++ new content\n same\n\\ No newline at end of file"));
    assert!(patch.notes.is_empty(), "{:?}", patch.notes);
    let file = &patch.files[0];
    assert_eq!(file.path, "a space");
    assert_eq!((file.added, file.removed), (1, 1));
    assert_eq!(file.lines[1].text, "-- old content");
    assert_eq!((file.lines[1].old, file.lines[1].next), (Some(7), None));
    assert_eq!((file.lines[2].old, file.lines[2].next), (None, Some(19)));
    assert_eq!((file.lines[3].old, file.lines[3].next), (Some(8), Some(20)));
    assert_eq!(file.lines[4].kind, Kind::Meta);
    assert_eq!(file.lines[4].text, "No newline at end of file");
}

#[test]
fn parser_reports_partial_and_overflowing_hunks_without_inventing_lines() {
    let patch = parse_diff(&json!("diff --git a/f b/f\n@@ -10,4 +20,3 @@ short\n-old\n+new\n[Diff truncated]"));
    assert_eq!((patch.files[0].added, patch.files[0].removed), (1, 1));
    assert!(patch.notes.iter().any(|s| s.contains("缺少旧行 3 / 新行 2")));
    assert!(patch.notes.iter().any(|s| s.contains("truncated")));
    for header in ["@@ -9007199254740991,2 +0 @@", "@@ -999999999999999999999999999999 +1 @@", "@@ broken @@"] {
        let patch = parse_diff(&json!(format!("diff --git a/f b/f\n{header}\n-old\n+new")));
        let file = &patch.files[0];
        assert_eq!((file.added, file.removed), (1, 1));
        assert_eq!(file.lines[1].old, None);
        assert_eq!(file.lines[2].next, None);
        assert_eq!(patch.notes.len(), 1);
        assert!(patch.notes[0].contains("无法匹配"));
    }
    let patch = parse_diff(&json!("diff --git a/f b/f\n@@ -1 +1 @@\n-old\n+new\n+extra"));
    assert_eq!(patch.files[0].lines[3].next, None);
    assert_eq!(patch.files[0].added, 2);
    assert!(patch.notes[0].contains("仅统计可见内容"));
}

#[test]
fn parser_hides_binary_payload_hashes_and_untracked_bodies() {
    let patch = parse_diff(&json!([
        "diff --git a/img b/img", "index 123abc..456def 100644", "GIT binary patch",
        "literal 1", "Ac${Nk", "", "delta 0", "diff --git a/gone b/gone",
        "deleted file mode 100644", "Binary files a/gone and /dev/null differ",
        "未跟踪文件（不展开文件正文）:", "  notes draft.md",
    ].join("\n")));
    assert!(patch.notes.is_empty(), "{:?}", patch.notes);
    assert_eq!(patch.files.len(), 3);
    assert_eq!(patch.files[0].lines.len(), 1);
    assert_eq!(patch.files[0].lines[0].text, "二进制补丁（不展开正文）");
    assert_eq!(patch.files[1].status, 'D');
    let untracked = &patch.files[2];
    assert_eq!(untracked.status, '?');
    assert!(untracked.lines.is_empty());
    assert_eq!((untracked.added, untracked.removed), (0, 0));
}

#[test]
fn changes_sanitizes_terminal_controls_unicode_and_scrolls_to_the_tail() {
    let payload = format!("\x1b]52;c;AAAA\x07\u{202e}{}\n尾部", "中".repeat(20_000));
    let mut f = Fixture::new(40, 6, &payload);
    f.key(KeyCode::End);
    assert!(f.lines().iter().any(|line| line == "尾部"));
    assert!(!f.screen().chars().any(|c| matches!(c, '\x1b' | '\x07' | '\u{202e}')));
    assert_eq!(f.key(KeyCode::Char('q')), Some(json!({"type":"close-preview"})));
    let patch = parse_diff(&json!("diff --git a/f b/f\n@@ -0,0 +1 @@\n+e\u{301}🧑‍💻中\x1b[31mSAFE\x1b[0m\x1b]0;BAD\x1b\\"));
    assert_eq!(patch.files[0].lines[1].text, "e\u{301}🧑‍💻中SAFE");
    for width in [1, 3, 7, 15, 26, 95, 96] {
        let mut f = Fixture::new(width, 12, "diff --git a/a long filename b/a long filename\n@@ -1 +2 @@\n-é🧑‍💻中\n+中文é🧑‍💻");
        assert!(f.lines().iter().all(|line| line.width() <= usize::from(width)));
        f.key(KeyCode::End);
        assert!(f.lines().iter().all(|line| line.width() <= usize::from(width)));
    }
}

#[test]
fn changes_mouse_wheel_uses_three_rows_and_rail_click_requires_matching_release() {
    let mut text = "diff --git a/first b/first\n@@ -0,0 +1,40 @@\n".to_owned();
    for i in 1..=40 { text.push_str(&format!("+row-{i:02}\n")); }
    text.push_str("diff --git a/second b/second\n@@ -0,0 +1 @@\n+second body");
    let mut f = Fixture::new(110, 12, &text);
    f.mouse(70, 5, MouseEventKind::ScrollDown);
    assert!(f.lines()[3].contains("row-03"));
    f.mouse(70, 5, MouseEventKind::ScrollUp);
    assert!(f.lines()[3].contains("──"));
    f.mouse(4, 4, MouseEventKind::Down(MouseButton::Left));
    f.mouse(70, 4, MouseEventKind::Up(MouseButton::Left));
    assert!(!f.screen().contains("second body"));
    f.mouse(4, 4, MouseEventKind::Down(MouseButton::Left));
    f.mouse(4, 4, MouseEventKind::Up(MouseButton::Left));
    assert!(f.screen().contains("second body"));
}

#[test]
fn long_paths_wrap_without_loss_and_low_panes_keep_the_legacy_thresholds() {
    let path = format!("src/{}file.txt", "long-segment/".repeat(8));
    let text = format!("相对 HEAD（暂存 + 未暂存）\ndiff --git a/{path} b/{path}\n@@ -1 +1 @@\n-old\n+new");
    let f = Fixture::new(26, 30, &text);
    assert!(f.lines().join("").contains(&path));
    assert!(f.screen().contains("HEAD · staged + unstaged"));
    assert!(f.screen().contains("n/N"));
    let f = Fixture::new(40, 6, &text);
    assert!(!f.screen().contains("staged + unstaged"));
    assert!(!f.screen().contains("─".repeat(40).as_str()));
    assert!(f.lines().last().unwrap().contains("Esc"));
    let f = Fixture::new(40, 2, &text);
    assert!(!f.screen().contains("Esc"));
}

#[test]
fn rail_wheel_moves_three_files_without_changing_selection() {
    let text = (0..12).map(|index| format!("diff --git a/file-{index:02} b/file-{index:02}\n@@ -0,0 +1 @@\n+body-{index:02}"))
        .collect::<Vec<_>>().join("\n");
    let mut f = Fixture::new(110, 10, &text);
    assert!(f.lines()[3].starts_with("› M file-00"));
    f.mouse(4, 4, MouseEventKind::ScrollDown);
    assert!(f.lines()[3].starts_with("  M file-03"));
    assert!(f.screen().contains("body-00"));
    f.mouse(4, 4, MouseEventKind::ScrollUp);
    assert!(f.lines()[3].starts_with("› M file-00"));
}
