use crate::pr::PrView;
use crossterm::event::{Event, KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::{backend::TestBackend, style::Color, Terminal};
use serde_json::{json, Value};

struct Fixture {
    view: PrView,
    terminal: Terminal<TestBackend>,
}

impl Fixture {
    fn new(width: u16, height: u16, snapshot: Value) -> Self {
        let mut fixture = Self {
            view: PrView::new(),
            terminal: Terminal::new(TestBackend::new(width, height)).unwrap(),
        };
        fixture.view.receive(snapshot);
        fixture.redraw();
        fixture
    }

    fn redraw(&mut self) {
        self.terminal.draw(|frame| self.view.draw(frame)).unwrap();
    }

    fn lines(&self) -> Vec<String> {
        let buffer = self.terminal.backend().buffer();
        (0..buffer.area.height)
            .map(|row| (0..buffer.area.width).map(|col| buffer[(col, row)].symbol()).collect())
            .collect()
    }

    fn screen(&self) -> String {
        self.lines().join("\n")
    }

    fn event(&mut self, event: Event) -> Option<Value> {
        let action = self.view.event(event);
        self.redraw();
        action
    }

    fn key(&mut self, code: KeyCode) -> Option<Value> {
        self.event(Event::Key(KeyEvent::new(code, KeyModifiers::NONE)))
    }

    fn key_mod(&mut self, code: KeyCode, modifiers: KeyModifiers) -> Option<Value> {
        self.event(Event::Key(KeyEvent::new(code, modifiers)))
    }

    fn click_at(&mut self, row: u16, col: u16) -> Option<Value> {
        assert_eq!(
            self.event(Event::Mouse(MouseEvent {
                row,
                column: col,
                kind: MouseEventKind::Down(MouseButton::Left),
                modifiers: KeyModifiers::NONE,
            })),
            None
        );
        self.event(Event::Mouse(MouseEvent {
            row,
            column: col,
            kind: MouseEventKind::Up(MouseButton::Left),
            modifiers: KeyModifiers::NONE,
        }))
    }
}

fn sample_pr() -> Value {
    json!({
        "v": 1,
        "pr": {
            "number": 42,
            "title": "Add PR detail view",
            "state": "open",
            "headRefName": "feat/pr-view",
            "baseRefName": "main",
            "author": "alice",
            "additions": 240,
            "deletions": 18,
            "changedFiles": 5,
            "mergeable": "MERGEABLE",
            "reviewDecision": "CHANGES_REQUESTED",
            "body": "Implements the floating PR detail view.\n\nSupports Overview, Checks, and Comments.",
            "reviewers": [
                {"login": "bob", "state": "CHANGES_REQUESTED"},
                {"login": "carol", "state": "APPROVED"},
                {"login": "dave", "state": "PENDING"}
            ],
            "checks": {"total": 4, "passed": 1, "failed": 1, "pending": 1, "skipped": 1},
            "checkItems": [
                {
                    "id": "chk-fail",
                    "name": "cargo test",
                    "workflow": "Rust CI",
                    "status": "fail",
                    "statusText": "FAILURE",
                    "description": "1 test failed in pr_tests",
                    "url": "https://github.com/org/repo/actions/runs/1"
                },
                {
                    "id": "chk-pend",
                    "name": "clippy",
                    "workflow": "Rust CI",
                    "status": "pending",
                    "statusText": "IN_PROGRESS",
                    "description": "Running lints",
                    "url": "https://github.com/org/repo/actions/runs/2"
                },
                {
                    "id": "chk-pass",
                    "name": "fmt",
                    "workflow": "Rust CI",
                    "status": "pass",
                    "statusText": "SUCCESS",
                    "description": "",
                    "url": "https://github.com/org/repo/actions/runs/3"
                },
                {
                    "id": "chk-skip",
                    "name": "deploy-preview",
                    "workflow": "Deploy",
                    "status": "skipped",
                    "statusText": "SKIPPED",
                    "description": "",
                    "url": ""
                }
            ],
            "comments": {"total": 3, "unresolved": 1},
            "threads": [
                {
                    "id": "th-1",
                    "path": "src/pr.rs",
                    "line": 88,
                    "isResolved": false,
                    "isOutdated": true,
                    "diffHunk": "line1\nline2\nline3\n@@ -85,3 +85,5 @@\n context\n-old_line\n+new_line\n+extra_1\n+extra_2\n+extra_3\n+extra_4",
                    "comments": [
                        {"id": "c-1", "author": "bob", "time": "2h ago", "body": "Please handle empty checks."}
                    ]
                },
                {
                    "id": "th-2",
                    "path": "src/panel.rs",
                    "line": 410,
                    "isResolved": true,
                    "isOutdated": false,
                    "diffHunk": "@@ -408,2 +408,4 @@\n+let pr = property(project, \"pr\");",
                    "comments": [
                        {"id": "c-2", "author": "carol", "time": "1h ago", "body": "Looks good!"}
                    ]
                }
            ],
            "conversation": [
                {
                    "id": "conv-1",
                    "kind": "review_changes_requested",
                    "author": "bob",
                    "stateLabel": "Changes requested",
                    "time": "2h ago",
                    "body": "Please fix the failing check and unresolved thread."
                },
                {
                    "id": "conv-2",
                    "kind": "comment",
                    "author": "dave",
                    "stateLabel": "Comment",
                    "time": "30m ago",
                    "body": "Nice progress!"
                }
            ]
        }
    })
}

#[test]
fn overview_renders_header_callouts_metadata_and_global_actions() {
    let mut f = Fixture::new(110, 30, sample_pr());
    let lines = f.lines();
    assert!(lines[0].contains("▌ PR #42 · Add PR detail view"));
    assert!(lines[0].contains("+240") && lines[0].contains("−18"));
    assert!(lines[1].contains("OPEN") && lines[1].contains("feat/pr-view → main") && lines[1].contains("@alice"));
    assert!(lines[2].contains("1 Overview") && lines[2].contains("2 Checks (1/4)") && lines[2].contains("3 Comments (1 open)"));

    let screen = f.screen();
    assert!(screen.contains("1 failing CI check"));
    assert!(screen.contains("1 unresolved review thread"));
    assert!(screen.contains("✓ @carol") && screen.contains("✗ @bob") && screen.contains("○ @dave"));
    assert!(screen.contains("src/pr.rs:88 (@bob)"));
    assert!(screen.contains("Description"));
    assert!(screen.contains("Implements the floating PR detail view."));

    // Reserved rightmost column is always blank.
    for row in &lines {
        assert_eq!(row.chars().last(), Some(' '));
    }

    // Global actions on Overview.
    assert_eq!(f.key(KeyCode::Char('o')), Some(json!({"type": "open-pr-url"})));
    assert_eq!(f.key(KeyCode::Char('f')), Some(json!({"type": "draft-pr", "intent": "fix-checks"})));
    assert_eq!(f.key(KeyCode::Char('c')), Some(json!({"type": "draft-pr", "intent": "address-all-comments"})));
    assert_eq!(f.key(KeyCode::Char('r')), Some(json!({"type": "refresh-pr"})));
    assert!(f.lines().last().unwrap().contains("Refreshing PR…"));
    assert_eq!(f.key(KeyCode::Esc), Some(json!({"type": "close-preview"})));
    assert_eq!(f.key_mod(KeyCode::Char('c'), KeyModifiers::CONTROL), Some(json!({"type": "close-preview"})));

    // Conflicts without failed checks emit resolve-conflicts on 'f'.
    let mut conflict = sample_pr();
    conflict["pr"]["mergeable"] = json!("CONFLICTING");
    conflict["pr"]["checks"] = json!({"total": 1, "passed": 1, "failed": 0, "pending": 0});
    conflict["pr"]["checkItems"] = json!([{"id": "chk-pass", "name": "fmt", "status": "pass"}]);
    f.view.receive(conflict);
    f.redraw();
    assert!(f.screen().contains("Merge conflicts with main"));
    assert_eq!(f.key(KeyCode::Char('f')), Some(json!({"type": "draft-pr", "intent": "resolve-conflicts"})));

    // Clean open PR displays Ready to merge.
    let mut clean_pr = sample_pr();
    clean_pr["pr"]["reviewDecision"] = json!("APPROVED");
    clean_pr["pr"]["checks"] = json!({"total": 2, "passed": 2, "failed": 0, "pending": 0});
    clean_pr["pr"]["comments"] = json!({"total": 0, "unresolved": 0});
    clean_pr["pr"]["threads"] = json!([]);
    f.view.receive(clean_pr);
    f.redraw();
    assert!(f.screen().contains("Checks passing · Ready to merge"));
}

#[test]
fn tab_switching_works_via_keyboard_and_mouse_clicks() {
    let mut f = Fixture::new(110, 26, sample_pr());
    // Tab / BackTab cycle through tabs.
    f.key(KeyCode::Tab);
    assert!(f.screen().contains("Rust CI"));
    f.key(KeyCode::Tab);
    assert!(f.screen().contains("[Unresolved]"));
    f.key(KeyCode::BackTab);
    assert!(f.screen().contains("Rust CI"));
    f.key(KeyCode::Char('1'));
    assert!(f.screen().contains("Description"));

    // Mouse click on "2 Checks" tab on row 2.
    let tab_line = f.lines()[2].clone();
    let checks_col = tab_line[..tab_line.find("2 Checks").unwrap()].chars().count() as u16 + 2;
    assert_eq!(f.click_at(2, checks_col), None);
    assert!(f.screen().contains("1 test failed in pr_tests"));

    // Mouse click on "3 Comments" tab on row 2.
    let comments_col = tab_line[..tab_line.find("3 Comments").unwrap()].chars().count() as u16 + 2;
    assert_eq!(f.click_at(2, comments_col), None);
    assert!(f.screen().contains("Please handle empty checks."));
}

#[test]
fn checks_tab_supports_wide_rail_narrow_fallback_and_actions() {
    let mut f = Fixture::new(110, 24, sample_pr());
    f.key(KeyCode::Char('2'));

    // Wide rail shows separator and all check icons.
    let screen = f.screen();
    assert!(screen.contains("│"));
    assert!(screen.contains("✗ cargo test"));
    assert!(screen.contains("● clippy"));
    assert!(screen.contains("✓ fmt"));
    assert!(screen.contains("− deploy-preview"));
    assert!(screen.contains("https://github.com/org/repo/actions/runs/1"));

    // Enter and 'o' open selected check URL; 'f' drafts fix-checks.
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type": "open-pr-url", "target": "check", "id": "chk-fail"})));
    assert_eq!(f.key(KeyCode::Char('f')), Some(json!({"type": "draft-pr", "intent": "fix-checks"})));

    // Navigate with ']' and click rail row.
    f.key(KeyCode::Char(']'));
    assert!(f.screen().contains("Running lints"));
    assert_eq!(f.key(KeyCode::Char('o')), Some(json!({"type": "open-pr-url", "target": "check", "id": "chk-pend"})));

    // Click third check in rail (row 4 + 2 = 6).
    assert_eq!(f.click_at(6, 4), None);
    assert_eq!(f.key(KeyCode::Enter), Some(json!({"type": "open-pr-url", "target": "check", "id": "chk-pass"})));

    // Narrow fallback (< 96 cols) hides rail and shows index header.
    f.terminal.backend_mut().resize(60, 24);
    f.redraw();
    assert!(!f.screen().contains("│"));
    assert!(f.screen().contains("3/4"));

    // Empty checks state.
    let mut empty = sample_pr();
    empty["pr"]["checkItems"] = json!([]);
    empty["pr"]["checks"] = json!({"total": 0, "passed": 0, "failed": 0, "pending": 0});
    f.view.receive(empty);
    f.redraw();
    assert!(f.screen().contains("No CI checks reported for this pull request."));
    assert_eq!(f.key(KeyCode::Char('o')), Some(json!({"type": "open-pr-url"})));
}

#[test]
fn comments_tab_renders_diff_hunk_last_8_lines_filters_unresolved_and_emits_actions() {
    let mut f = Fixture::new(110, 28, sample_pr());
    f.key(KeyCode::Char('3'));

    // First item is unresolved outdated thread with last 8 lines of diffHunk (line1..line3 trimmed).
    let screen = f.screen();
    assert!(screen.contains("src/pr.rs:88"));
    assert!(screen.contains("[Unresolved]"));
    assert!(screen.contains("(Outdated)"));
    assert!(!screen.contains("line1"));
    assert!(!screen.contains("line2"));
    assert!(!screen.contains("line3"));
    assert!(screen.contains("@@ -85,3 +85,5 @@"));
    assert!(screen.contains("-old_line"));
    assert!(screen.contains("+extra_4"));
    assert!(screen.contains("@bob · 2h ago"));
    assert!(screen.contains("Please handle empty checks."));

    // Verify diffHunk semantic colors (+ green, - red, @@ cyan).
    let lines = f.lines();
    let hunk_row = lines.iter().position(|l| l.contains("@@ -85,3")).unwrap() as u16;
    let hunk_col = lines[hunk_row as usize][..lines[hunk_row as usize].find("@@").unwrap()].chars().count() as u16;
    assert_eq!(f.terminal.backend().buffer()[(hunk_col, hunk_row)].fg, Color::Indexed(6));

    let del_row = lines.iter().position(|l| l.contains("-old_line")).unwrap() as u16;
    let del_col = lines[del_row as usize][..lines[del_row as usize].find("-old_line").unwrap()].chars().count() as u16;
    assert_eq!(f.terminal.backend().buffer()[(del_col, del_row)].fg, Color::Indexed(1));

    let add_row = lines.iter().position(|l| l.contains("+new_line")).unwrap() as u16;
    let add_col = lines[add_row as usize][..lines[add_row as usize].find("+new_line").unwrap()].chars().count() as u16;
    assert_eq!(f.terminal.backend().buffer()[(add_col, add_row)].fg, Color::Indexed(2));

    // Actions on selected thread.
    assert_eq!(f.key(KeyCode::Char('c')), Some(json!({"type": "draft-pr", "intent": "address-thread", "id": "th-1"})));
    assert_eq!(f.key(KeyCode::Char('a')), Some(json!({"type": "draft-pr", "intent": "address-all-comments"})));
    assert_eq!(f.key(KeyCode::Char('o')), Some(json!({"type": "open-pr-url", "target": "thread", "id": "th-1"})));

    // Navigate to conversation item (index 2: review_changes_requested).
    f.key(KeyCode::Char(']'));
    assert!(f.screen().contains("[Resolved]"));
    f.key(KeyCode::Char(']'));
    assert!(f.screen().contains("@bob · Changes requested · 2h ago"));
    assert_eq!(f.key(KeyCode::Char('o')), Some(json!({"type": "open-pr-url", "target": "comment", "id": "conv-1"})));

    // Toggle 'u' filters to unresolved threads + review_changes_requested only (2 items total), resets to index 0.
    f.key(KeyCode::Char('u'));
    assert!(f.screen().contains("src/pr.rs:88"));
    f.key(KeyCode::Char(']'));
    assert!(f.screen().contains("@bob · Changes requested"));
    // No 3rd item under unresolved filter.
    f.key(KeyCode::Char(']'));
    assert!(f.screen().contains("@bob · Changes requested"));
    assert!(!f.screen().contains("Nice progress!"));

    // Narrow fallback (< 96 cols) shows item header and still scrolls.
    f.terminal.backend_mut().resize(64, 20);
    f.redraw();
    assert!(!f.screen().contains("│"));
    assert!(f.screen().contains("Item 2/2 · unresolved only"));
}

#[test]
fn ansi_control_sequences_are_stripped_from_pr_content() {
    let mut pr = sample_pr();
    pr["pr"]["title"] = json!("\x1b]52;c;AAAA\x07\x1b[31mSafe Title\x1b[0m");
    pr["pr"]["body"] = json!("Clean \x1b[1;32mBody\x1b[0m\u{202e}Text");
    let f = Fixture::new(90, 22, pr);
    let screen = f.screen();
    assert!(screen.contains("Safe Title"));
    assert!(screen.contains("Clean BodyText"));
    assert!(!screen.contains('\x1b'));
    assert!(!screen.contains('\u{202e}'));
}

#[test]
fn multi_pr_header_repo_fullname_footer_hint_and_wrap_around_switching() {
    let mut snap = sample_pr();
    snap["activeKey"] = json!("org/biz-tenon#42");
    snap["pr"]["key"] = json!("org/biz-tenon#42");
    snap["pr"]["repo"] = json!("biz-tenon");
    snap["pr"]["repoFullName"] = json!("org/biz-tenon");
    snap["prs"] = json!([
        {"key": "org/biz-tenon#42", "repo": "biz-tenon", "number": 42, "title": "Add PR detail view"},
        {"key": "org/b2b_agent#88", "repo": "b2b_agent", "number": 88, "title": "Add agent PR endpoint"}
    ]);

    let mut f = Fixture::new(110, 26, snap.clone());
    let lines = f.lines();
    assert!(lines[0].contains("▌ [1/2] biz-tenon #42 · Add PR detail view"));
    assert!(lines[0].contains("+240") && lines[0].contains("−18"));
    assert!(lines[1].contains("OPEN · org/biz-tenon · feat/pr-view → main · @alice"));
    assert!(lines.last().unwrap().contains("p Next PR"));

    // Narrow width uses compact "p PR" footer hint.
    f.terminal.backend_mut().resize(56, 26);
    f.redraw();
    assert!(f.lines().last().unwrap().contains("p PR"));
    f.terminal.backend_mut().resize(110, 26);
    f.redraw();

    // Pressing 'p' moves to next PR, 'P' wraps backward from index 0 to last PR.
    assert_eq!(
        f.key(KeyCode::Char('p')),
        Some(json!({"type": "select-pr", "id": "org/b2b_agent#88"}))
    );
    assert_eq!(
        f.key(KeyCode::Char('P')),
        Some(json!({"type": "select-pr", "id": "org/b2b_agent#88"}))
    );

    // Switch active snapshot to second PR and verify [2/2] + forward wrap-around.
    snap["activeKey"] = json!("org/b2b_agent#88");
    snap["pr"]["key"] = json!("org/b2b_agent#88");
    snap["pr"]["repo"] = json!("b2b_agent");
    snap["pr"]["repoFullName"] = json!("org/b2b_agent");
    snap["pr"]["number"] = json!(88);
    snap["pr"]["title"] = json!("Add agent PR endpoint");
    f.view.receive(snap);
    f.redraw();

    let lines = f.lines();
    assert!(lines[0].contains("▌ [2/2] b2b_agent #88 · Add agent PR endpoint"));
    assert!(lines[1].contains("OPEN · org/b2b_agent · feat/pr-view → main"));
    assert_eq!(
        f.key(KeyCode::Char('p')),
        Some(json!({"type": "select-pr", "id": "org/biz-tenon#42"}))
    );
    assert_eq!(
        f.key(KeyCode::Char('P')),
        Some(json!({"type": "select-pr", "id": "org/biz-tenon#42"}))
    );

    // Single PR does not emit select-pr on 'p'/'P' and omits multi-PR hint.
    let mut single = Fixture::new(110, 26, sample_pr());
    assert!(!single.lines().last().unwrap().contains("p Next PR"));
    assert_eq!(single.key(KeyCode::Char('p')), None);
    assert_eq!(single.key(KeyCode::Char('P')), None);
}

#[test]
fn left_right_keys_and_horizontal_scroll_switch_tabs() {
    let mut f = Fixture::new(110, 26, sample_pr());
    assert!(f.screen().contains("Description"));
    assert!(f.lines().last().unwrap().contains("←→/1-3 Tab"));

    // Right / 'l' advances Overview -> Checks -> Comments -> Overview.
    f.key(KeyCode::Right);
    assert!(f.screen().contains("Workflow"));
    f.key(KeyCode::Char('l'));
    assert!(f.screen().contains("[Unresolved]"));
    f.key(KeyCode::Right);
    assert!(f.screen().contains("Description"));

    // Left / 'h' cycles backward Overview -> Comments -> Checks -> Overview.
    f.key(KeyCode::Left);
    assert!(f.screen().contains("[Unresolved]"));
    f.key(KeyCode::Char('h'));
    assert!(f.screen().contains("Workflow"));
    f.key(KeyCode::Left);
    assert!(f.screen().contains("Description"));

    // Horizontal trackpad scroll switches one tab and debounces immediate repeat.
    let scroll_right = Event::Mouse(MouseEvent {
        row: 10,
        column: 50,
        kind: MouseEventKind::ScrollRight,
        modifiers: KeyModifiers::NONE,
    });
    f.event(scroll_right.clone());
    assert!(f.screen().contains("Workflow"));
    // Immediate second ScrollRight within debounce window stays on Checks.
    f.event(scroll_right);
    assert!(f.screen().contains("Workflow"));
}

#[test]
fn pr_comments_and_description_render_markdown_and_strip_html() {
    let mut snap = sample_pr();
    snap["pr"]["body"] = json!(
        "<!-- auto-generated-header -->\n\
         ## Summary\n\
         <p>Updates <b>PKCE</b> and <a href=\"https://example.com/auth\">auth flow</a> &amp; <code>token</code>.</p>\n\
         - [x] Verified tests"
    );
    snap["pr"]["threads"][0]["comments"][0]["body"] = json!(
        "<!-- coderabbit-meta -->\n\
         <details>\n\
         <summary>Review finding</summary>\n\
         <p>Avoid <code>unwrap()</code> in <a href=\"https://example.com\">src/pr.rs</a> &mdash; return an error.</p>\n\
         > [!WARNING]\n\
         > Panics on malformed input.\n\
         ```diff\n\
         -let x = v.unwrap();\n\
         +let x = v?;\n\
         ```\n\
         </details>"
    );

    let mut f = Fixture::new(110, 32, snap);
    let overview = f.screen();
    assert!(!overview.contains("<!--"));
    assert!(!overview.contains("<p>"));
    assert!(!overview.contains("<b>"));
    assert!(!overview.contains("&amp;"));
    assert!(overview.contains("Summary"));
    assert!(overview.contains("Updates PKCE and auth flow & token."));
    assert!(overview.contains("☑ Verified tests"));

    // Switch to Comments tab and verify HTML + Markdown rendering.
    f.key(KeyCode::Char('3'));
    let comments = f.screen();
    assert!(!comments.contains("<!--"));
    assert!(!comments.contains("<details>"));
    assert!(!comments.contains("<summary>"));
    assert!(!comments.contains("<code>"));
    assert!(!comments.contains("<a href"));
    assert!(!comments.contains("&mdash;"));
    assert!(comments.contains("▸ Review finding"));
    assert!(comments.contains("Avoid unwrap() in src/pr.rs — return an error."));
    assert!(comments.contains("Warning"));
    assert!(comments.contains("Panics on malformed input."));
    assert!(comments.contains("+let x = v?;"));
}

#[test]
fn github_style_action_pills_overview_links_and_continuous_comments_feed() {
    let mut f = Fixture::new(110, 34, sample_pr());

    // Row 2 has clickable GitHub-style action pills on the right.
    let tab_row = f.lines()[2].clone();
    assert!(tab_row.contains("[f Fix]"));
    assert!(tab_row.contains("[c Address]"));
    assert!(tab_row.contains("[o Open]"));

    let open_col = tab_row[..tab_row.find("[o Open]").unwrap()].chars().count() as u16 + 2;
    assert_eq!(f.click_at(2, open_col), Some(json!({"type": "open-pr-url"})));

    let fix_col = tab_row[..tab_row.find("[f Fix]").unwrap()].chars().count() as u16 + 2;
    assert_eq!(f.click_at(2, fix_col), Some(json!({"type": "draft-pr", "intent": "fix-checks"})));

    // Clicking a failing check preview row in Overview jumps straight to Checks tab.
    let lines = f.lines();
    let check_row = lines.iter().position(|l| l.contains("✗ cargo test")).unwrap() as u16;
    assert_eq!(f.click_at(check_row, 6), None);
    assert!(f.screen().contains("1 test failed in pr_tests"));

    // Go back to Overview and click the unresolved thread preview row -> jumps to Comments.
    f.key(KeyCode::Char('1'));
    let lines = f.lines();
    let thread_row = lines.iter().position(|l| l.contains("src/pr.rs:88 (@bob)")).unwrap() as u16;
    assert_eq!(f.click_at(thread_row, 8), None);
    let comments_screen = f.screen();
    // Continuous GitHub-style timeline renders both the first thread and subsequent items in one stream.
    assert!(comments_screen.contains("src/pr.rs:88"));
    assert!(comments_screen.contains("src/panel.rs:410"));
    assert!(comments_screen.contains("Looks good!"));

    // Medium width (80 cols) keeps the left TOC rail visible.
    f.terminal.backend_mut().resize(80, 26);
    f.redraw();
    assert!(f.screen().contains("│"));
}
