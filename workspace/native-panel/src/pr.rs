use std::time::{Duration, Instant};

use crossterm::event::{Event, KeyCode, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind};
use ratatui::{layout::Rect, style::{Color, Modifier, Style}, Frame};
use serde_json::{json, Value};
use unicode_width::UnicodeWidthStr;

use crate::markdown;
use crate::text::{clean, fit, wrap};

const NULL: Value = Value::Null;
const HEADER_ROWS: usize = 4;
const HSCROLL_DEBOUNCE: Duration = Duration::from_millis(280);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Role {
    Text,
    Muted,
    Accent,
    Selected,
    Error,
    Good,
    Warn,
    Merged,
    Heading,
    Project,
    Md(markdown::MdStyle),
}

impl Role {
    fn style(self) -> Style {
        let base = Style::default().fg(Color::Reset).bg(Color::Reset);
        match self {
            Self::Text => base,
            Self::Muted => base.fg(Color::Indexed(8)),
            Self::Accent => base.fg(Color::Indexed(6)),
            Self::Error => base.fg(Color::Indexed(1)),
            Self::Good => base.fg(Color::Indexed(2)),
            Self::Warn => base.fg(Color::Indexed(3)),
            Self::Merged => base.fg(Color::Indexed(5)),
            Self::Heading => base.add_modifier(Modifier::BOLD),
            Self::Project => base.fg(Color::Indexed(6)).add_modifier(Modifier::BOLD),
            Self::Selected => base.add_modifier(Modifier::REVERSED),
            Self::Md(md) => md.style(),
        }
    }
}

struct Part {
    text: String,
    role: Role,
}

struct Row {
    parts: Vec<Part>,
}

impl Row {
    fn plain(text: impl Into<String>, role: Role) -> Self {
        Self { parts: vec![Part { text: text.into(), role }] }
    }

    fn empty() -> Self {
        Self::plain("", Role::Text)
    }

    fn stat(label: &str, role: Role, added: u64, removed: u64, width: usize) -> Self {
        let good = format!("+{added}");
        let bad = format!("−{removed}");
        let size = good.width() + bad.width() + 2;
        if label.width() + size + 2 > width {
            return Self::plain(fit(label, width).into_owned(), role);
        }
        Self {
            parts: vec![
                Part { text: padded(label, width - size), role },
                Part { text: good, role: Role::Good },
                Part { text: "  ".into(), role: Role::Muted },
                Part { text: bad, role: Role::Error },
            ],
        }
    }
}

fn padded(value: &str, width: usize) -> String {
    format!("{value}{}", " ".repeat(width.saturating_sub(value.width())))
}

fn append(rows: &mut Vec<Row>, text: &str, width: usize, role: Role) {
    rows.extend(wrap(text, width).into_iter().map(|line| Row::plain(line, role)));
}

fn append_markdown(rows: &mut Vec<Row>, text: &str, width: usize) {
    for line in markdown::render(text, width) {
        let parts = line
            .spans
            .into_iter()
            .map(|span| Part { text: span.text, role: Role::Md(span.style) })
            .collect();
        rows.push(Row { parts });
    }
}

fn property<'a>(value: &'a Value, key: &str) -> &'a Value {
    value.get(key).unwrap_or(&NULL)
}

fn records(value: &Value) -> impl Iterator<Item = &Value> {
    value.as_array().into_iter().flatten().filter(|v| v.is_object())
}

fn field(value: &Value, key: &str, single_line: bool) -> String {
    clean(value.get(key).and_then(Value::as_str).unwrap_or(""), single_line)
}

fn author_of(value: &Value) -> String {
    match value.get("author") {
        Some(Value::String(s)) => clean(s, true),
        Some(Value::Object(_)) => field(property(value, "author"), "login", true),
        _ => String::new(),
    }
}

fn time_of(value: &Value) -> String {
    let t = field(value, "time", true);
    if !t.is_empty() { return t; }
    let created = field(value, "createdAt", true);
    if !created.is_empty() { return created; }
    field(value, "updatedAt", true)
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Tab {
    Overview = 0,
    Checks = 1,
    Comments = 2,
}

impl Tab {
    fn next(self) -> Self {
        match self {
            Self::Overview => Self::Checks,
            Self::Checks => Self::Comments,
            Self::Comments => Self::Overview,
        }
    }

    fn prev(self) -> Self {
        match self {
            Self::Overview => Self::Comments,
            Self::Checks => Self::Overview,
            Self::Comments => Self::Checks,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CheckStatus {
    Fail,
    Pending,
    Pass,
    Skipped,
}

impl CheckStatus {
    fn from_value(item: &Value) -> Self {
        match item["status"].as_str().unwrap_or("").to_ascii_lowercase().as_str() {
            "fail" | "failure" | "error" | "timed_out" | "cancelled" | "action_required" => Self::Fail,
            "pending" | "queued" | "in_progress" | "waiting" | "requested" => Self::Pending,
            "pass" | "passed" | "success" => Self::Pass,
            _ => Self::Skipped,
        }
    }

    fn icon(self) -> (&'static str, Role) {
        match self {
            Self::Fail => ("✗", Role::Error),
            Self::Pending => ("●", Role::Warn),
            Self::Pass => ("✓", Role::Good),
            Self::Skipped => ("−", Role::Muted),
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CommentSource {
    Thread(usize),
    Conversation(usize),
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum HeaderAction {
    Open,
    Refresh,
    Copy,
    Fix,
    Address,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum OverviewTarget {
    Check(usize),
    Comment(usize),
}

pub struct PrView {
    pr: Value,
    prs: Vec<Value>,
    active_key: String,
    loaded: bool,
    notice: String,
    notice_error: bool,
    tab: Tab,
    // Overview scroll & clickable links
    overview_top: usize,
    overview_links: Vec<(usize, OverviewTarget)>,
    // Checks state
    check_selected: usize,
    check_rail_start: usize,
    check_top: usize,
    // Comments state (continuous GitHub-style timeline)
    unresolved_only: bool,
    comment_selected: usize,
    comment_rail_start: usize,
    comment_top: usize,
    comment_offsets: Vec<usize>,
    pending_comment_jump: bool,
    // Layout / cache
    origin: (u16, u16),
    width: usize,
    height: usize,
    body_top: usize,
    page: usize,
    rail_width: usize,
    rail_height: usize,
    tab_spans: [(usize, usize); 3],
    action_spans: Vec<(usize, usize, HeaderAction)>,
    held_tab: Option<Tab>,
    held_action: Option<HeaderAction>,
    held_rail: Option<usize>,
    last_hscroll: Option<Instant>,
    dirty: bool,
    cached_pane: usize,
    body_rows: Vec<Row>,
    pending_copy: Option<String>,
}

impl PrView {
    pub fn new() -> Self {
        Self {
            pr: Value::Null,
            prs: Vec::new(),
            active_key: String::new(),
            loaded: false,
            notice: String::new(),
            notice_error: false,
            tab: Tab::Overview,
            overview_top: 0,
            overview_links: Vec::new(),
            check_selected: 0,
            check_rail_start: 0,
            check_top: 0,
            unresolved_only: false,
            comment_selected: 0,
            comment_rail_start: 0,
            comment_top: 0,
            comment_offsets: Vec::new(),
            pending_comment_jump: false,
            origin: (0, 0),
            width: 0,
            height: 0,
            body_top: HEADER_ROWS,
            page: 1,
            rail_width: 0,
            rail_height: 0,
            tab_spans: [(0, 0); 3],
            action_spans: Vec::new(),
            held_tab: None,
            held_action: None,
            held_rail: None,
            last_hscroll: None,
            dirty: true,
            cached_pane: 0,
            body_rows: Vec::new(),
            pending_copy: None,
        }
    }

    pub fn take_copy(&mut self) -> Option<String> {
        self.pending_copy.take()
    }

    fn copy_current_tab_text(&self) -> Option<String> {
        if !self.has_pr() {
            let err = field(&self.pr, "error", false);
            return (!err.is_empty()).then_some(err);
        }
        match self.tab {
            Tab::Overview => {
                let mut out = Vec::new();
                let num = self.pr["number"].as_u64().unwrap_or(0);
                let title = field(&self.pr, "title", true);
                let repo = field(&self.pr, "repoFullName", true);
                if repo.is_empty() {
                    out.push(format!("#{num} {title}"));
                } else {
                    out.push(format!("{repo} #{num} {title}"));
                }
                let url = field(&self.pr, "url", true);
                if !url.is_empty() { out.push(url); }
                let head = field(&self.pr, "headRefName", true);
                let base = field(&self.pr, "baseRefName", true);
                if !head.is_empty() || !base.is_empty() {
                    out.push(format!("Branch: {head} -> {base}"));
                }
                let state = field(&self.pr, "state", true);
                if !state.is_empty() { out.push(format!("State: {state}")); }
                let body = field(&self.pr, "body", false);
                if !body.is_empty() {
                    out.push(String::new());
                    out.push(body);
                }
                let err = field(&self.pr, "error", false);
                if !err.is_empty() {
                    out.push(String::new());
                    out.push(format!("Error: {err}"));
                }
                Some(out.join("\n"))
            }
            Tab::Checks => {
                let items = self.check_items();
                if let Some(item) = items.get(self.check_selected) {
                    let mut out = Vec::new();
                    let name = field(item, "name", true);
                    let workflow = field(item, "workflow", true);
                    let status = field(item, "statusText", true);
                    out.push(if workflow.is_empty() {
                        format!("{name}: {status}")
                    } else {
                        format!("{name} ({workflow}): {status}")
                    });
                    let desc = field(item, "description", false);
                    if !desc.is_empty() { out.push(desc); }
                    let url = field(item, "url", true);
                    if !url.is_empty() { out.push(url); }
                    return Some(out.join("\n"));
                }
                None
            }
            Tab::Comments => {
                let items = self.filtered_comments();
                match items.get(self.comment_selected).copied()? {
                    CommentSource::Thread(idx) => {
                        let thread = self.threads().get(idx).copied()?;
                        let mut out = Vec::new();
                        let path = field(thread, "path", true);
                        let line = thread["line"].as_u64().or_else(|| thread["originalLine"].as_u64());
                        let loc = match line {
                            Some(n) if n > 0 => format!("{path}:{n}"),
                            _ => path,
                        };
                        if !loc.is_empty() { out.push(loc); }
                        let hunk = field(thread, "diffHunk", false);
                        if !hunk.is_empty() { out.push(hunk); }
                        for c in records(property(thread, "comments")) {
                            let author = field(c, "author", true);
                            let body = field(c, "body", false);
                            out.push(format!("@{author}: {body}"));
                        }
                        let url = field(thread, "url", true);
                        if !url.is_empty() { out.push(url); }
                        Some(out.join("\n"))
                    }
                    CommentSource::Conversation(idx) => {
                        let c = self.conversation().get(idx).copied()?;
                        let author = field(c, "author", true);
                        let state = field(c, "stateLabel", true);
                        let body = field(c, "body", false);
                        let url = field(c, "url", true);
                        let mut out = vec![format!("@{author} ({state})\n{body}")];
                        if !url.is_empty() { out.push(url); }
                        Some(out.join("\n"))
                    }
                }
            }
        }
    }

    pub fn receive(&mut self, mut snapshot: Value) {
        let pr = snapshot
            .get_mut("pr")
            .map(Value::take)
            .filter(Value::is_object)
            .unwrap_or(Value::Null);
        let prs: Vec<Value> = snapshot
            .get_mut("prs")
            .and_then(|v| v.as_array_mut().map(std::mem::take))
            .unwrap_or_default()
            .into_iter()
            .filter(|v| v.is_object() && v["number"].as_u64().unwrap_or(0) > 0)
            .collect();
        let active_key = snapshot
            .get("activeKey")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| pr.get("key").and_then(Value::as_str).filter(|s| !s.is_empty()))
            .unwrap_or("")
            .to_owned();
        let notice = field(&snapshot, "notice", true);
        let notice_error = snapshot.get("noticeError") == Some(&Value::Bool(true));
        self.pr = pr;
        self.prs = prs;
        self.active_key = active_key;
        self.loaded = true;
        if !notice.is_empty() {
            self.notice = notice;
            self.notice_error = notice_error;
        } else if self.notice == "Refreshing PR…" || self.notice_error {
            self.notice.clear();
            self.notice_error = false;
        }
        self.clamp_selections();
        self.dirty = true;
        self.held_rail = None;
    }

    pub fn report(&mut self, message: &str, error: bool) {
        self.notice = clean(message, true);
        self.notice_error = error;
    }

    fn has_pr(&self) -> bool {
        self.pr.is_object() && self.pr["number"].as_u64().unwrap_or(0) > 0
    }

    fn pr_list_index(&self) -> usize {
        if self.active_key.is_empty() {
            return 0;
        }
        self.prs
            .iter()
            .position(|p| p["key"].as_str() == Some(self.active_key.as_str()))
            .unwrap_or(0)
    }

    fn cycle_pr(&self, delta: isize) -> Option<Value> {
        let len = self.prs.len();
        if len <= 1 {
            return None;
        }
        let cur = self.pr_list_index();
        let next = (cur as isize + delta).rem_euclid(len as isize) as usize;
        let key = self.prs[next]["key"].as_str().filter(|s| !s.is_empty())?;
        Some(json!({"type": "select-pr", "id": key}))
    }

    fn check_items(&self) -> Vec<&Value> {
        records(property(&self.pr, "checkItems")).collect()
    }

    fn threads(&self) -> Vec<&Value> {
        records(property(&self.pr, "threads")).collect()
    }

    fn conversation(&self) -> Vec<&Value> {
        records(property(&self.pr, "conversation")).collect()
    }

    fn filtered_comments(&self) -> Vec<CommentSource> {
        let mut out = Vec::new();
        for (i, thread) in self.threads().into_iter().enumerate() {
            if !self.unresolved_only || thread["isResolved"].as_bool() != Some(true) {
                out.push(CommentSource::Thread(i));
            }
        }
        for (i, item) in self.conversation().into_iter().enumerate() {
            if !self.unresolved_only || item["kind"].as_str() == Some("review_changes_requested") {
                out.push(CommentSource::Conversation(i));
            }
        }
        out
    }

    fn checks_counts(&self) -> (u64, u64, u64, u64, u64) {
        let checks = property(&self.pr, "checks");
        let total = checks["total"].as_u64().unwrap_or(0);
        let passed = checks["passed"].as_u64().unwrap_or(0);
        let failed = checks["failed"].as_u64().unwrap_or(0);
        let pending = checks["pending"].as_u64().unwrap_or(0);
        let skipped = checks["skipped"].as_u64().unwrap_or(0);
        (total, passed, failed, pending, skipped)
    }

    fn comments_counts(&self) -> (u64, u64) {
        let comments = property(&self.pr, "comments");
        let unresolved = comments["unresolved"].as_u64().unwrap_or(0);
        let fallback_total = (self.threads().len() + self.conversation().len()) as u64;
        let total = comments["total"].as_u64().unwrap_or(fallback_total);
        (total, unresolved)
    }

    fn has_failed_checks(&self) -> bool {
        let (_, _, failed, _, _) = self.checks_counts();
        failed > 0 || self.check_items().iter().any(|c| CheckStatus::from_value(c) == CheckStatus::Fail)
    }

    fn is_conflicting(&self) -> bool {
        self.pr["mergeable"].as_str() == Some("CONFLICTING")
    }

    fn has_review_feedback(&self) -> bool {
        let (_, unresolved) = self.comments_counts();
        unresolved > 0 || self.pr["reviewDecision"].as_str() == Some("CHANGES_REQUESTED")
    }

    fn clamp_selections(&mut self) {
        let checks_len = self.check_items().len();
        self.check_selected = self.check_selected.min(checks_len.saturating_sub(1));
        self.check_rail_start = self.check_rail_start.min(checks_len.saturating_sub(1));
        let comments_len = self.filtered_comments().len();
        self.comment_selected = self.comment_selected.min(comments_len.saturating_sub(1));
        self.comment_rail_start = self.comment_rail_start.min(comments_len.saturating_sub(1));
    }

    fn set_tab(&mut self, tab: Tab) {
        if self.tab != tab {
            self.tab = tab;
            self.dirty = true;
            self.held_rail = None;
        }
    }

    fn select_check(&mut self, index: usize) {
        let len = self.check_items().len();
        if len == 0 { return; }
        let target = index.min(len - 1);
        self.check_selected = target;
        self.check_top = 0;
        if target < self.check_rail_start {
            self.check_rail_start = target;
        } else if self.rail_height > 0 && target >= self.check_rail_start + self.rail_height {
            self.check_rail_start = target - self.rail_height + 1;
        }
        self.dirty = true;
    }

    fn select_comment(&mut self, index: usize) {
        let len = self.filtered_comments().len();
        if len == 0 { return; }
        let target = index.min(len - 1);
        self.comment_selected = target;
        if let Some(&offset) = self.comment_offsets.get(target) {
            self.comment_top = offset;
            self.pending_comment_jump = false;
        } else {
            self.comment_top = 0;
            self.pending_comment_jump = true;
        }
        if target < self.comment_rail_start {
            self.comment_rail_start = target;
        } else if self.rail_height > 0 && target >= self.comment_rail_start + self.rail_height {
            self.comment_rail_start = target - self.rail_height + 1;
        }
        self.dirty = true;
    }

    fn sync_comment_selection_from_scroll(&mut self) {
        if self.tab != Tab::Comments || self.comment_offsets.is_empty() {
            return;
        }
        let anchor = self.comment_top.saturating_add(1);
        let idx = self
            .comment_offsets
            .iter()
            .rposition(|&off| off <= anchor)
            .unwrap_or(0);
        if idx != self.comment_selected {
            self.comment_selected = idx;
            self.dirty = true;
        }
    }

    fn current_top_mut(&mut self) -> &mut usize {
        match self.tab {
            Tab::Overview => &mut self.overview_top,
            Tab::Checks => &mut self.check_top,
            Tab::Comments => &mut self.comment_top,
        }
    }

    fn current_top(&self) -> usize {
        match self.tab {
            Tab::Overview => self.overview_top,
            Tab::Checks => self.check_top,
            Tab::Comments => self.comment_top,
        }
    }

    fn maximum(&self) -> usize {
        self.body_rows.len().saturating_sub(self.page)
    }

    fn scroll_body(&mut self, delta: isize) {
        let max = self.maximum();
        let top = self.current_top_mut();
        *top = top.saturating_add_signed(delta).min(max);
        if self.tab == Tab::Comments {
            self.sync_comment_selection_from_scroll();
        }
    }

    fn build_header(&mut self, width: usize) -> Vec<Row> {
        let mut header = Vec::with_capacity(HEADER_ROWS);

        // Row 0: Title + additions/deletions
        let number = self.pr["number"].as_u64().unwrap_or(0);
        let title = field(&self.pr, "title", true);
        let row0 = if number > 0 {
            let label = if self.prs.len() > 1 {
                let pos = self.pr_list_index() + 1;
                let total = self.prs.len();
                let repo = field(&self.pr, "repo", true);
                let prefix = if repo.is_empty() { "PR".to_owned() } else { repo };
                if title.is_empty() {
                    format!("▌ [{pos}/{total}] {prefix} #{number}")
                } else {
                    format!("▌ [{pos}/{total}] {prefix} #{number} · {title}")
                }
            } else if title.is_empty() {
                format!("▌ PR #{number}")
            } else {
                format!("▌ PR #{number} · {title}")
            };
            let additions = self.pr["additions"].as_u64().unwrap_or(0);
            let deletions = self.pr["deletions"].as_u64().unwrap_or(0);
            if additions > 0 || deletions > 0 || self.pr.get("additions").is_some() {
                Row::stat(&label, Role::Project, additions, deletions, width)
            } else {
                Row::plain(fit(&label, width).into_owned(), Role::Project)
            }
        } else {
            Row::plain(fit("▌ Pull Request", width).into_owned(), Role::Project)
        };
        header.push(row0);

        // Row 1: State · head -> base · @author · review/merge summary
        if number > 0 {
            let state_raw = self.pr["state"].as_str().unwrap_or("open").to_ascii_lowercase();
            let (state_text, state_role) = match state_raw.as_str() {
                "merged" => ("MERGED", Role::Merged),
                "closed" => ("CLOSED", Role::Muted),
                "draft" => ("DRAFT", Role::Warn),
                _ if self.pr["isDraft"] == true => ("DRAFT", Role::Warn),
                _ => ("OPEN", Role::Good),
            };
            let head = field(&self.pr, "headRefName", true);
            let base = field(&self.pr, "baseRefName", true);
            let author = author_of(&self.pr);
            let mergeable = self.pr["mergeable"].as_str().unwrap_or("");
            let review = self.pr["reviewDecision"].as_str().unwrap_or("");

            let mut parts = vec![
                Part { text: "  ".into(), role: Role::Muted },
                Part { text: state_text.into(), role: state_role },
            ];
            let repo_full = field(&self.pr, "repoFullName", true);
            if !repo_full.is_empty() {
                parts.push(Part { text: format!(" · {repo_full}"), role: Role::Muted });
            }
            if !head.is_empty() || !base.is_empty() {
                let branch = if !head.is_empty() && !base.is_empty() {
                    format!(" · {head} → {base}")
                } else if !head.is_empty() {
                    format!(" · {head}")
                } else {
                    format!(" · → {base}")
                };
                parts.push(Part { text: branch, role: Role::Muted });
            }
            if !author.is_empty() {
                parts.push(Part { text: format!(" · @{author}"), role: Role::Muted });
            }
            let summary = if mergeable == "CONFLICTING" {
                Some(("Conflicts", Role::Error))
            } else if review == "CHANGES_REQUESTED" {
                Some(("Changes requested", Role::Error))
            } else if review == "APPROVED" {
                Some(("Approved", Role::Good))
            } else if review == "REVIEW_REQUIRED" {
                Some(("Review required", Role::Warn))
            } else if mergeable == "MERGEABLE" {
                Some(("Mergeable", Role::Good))
            } else {
                None
            };
            if let Some((text, role)) = summary {
                parts.push(Part { text: " · ".into(), role: Role::Muted });
                parts.push(Part { text: text.into(), role });
            }
            header.push(Row { parts });
        } else {
            header.push(Row::plain(
                if self.loaded { "  No pull request" } else { "  Loading…" },
                Role::Muted,
            ));
        }

        // Row 2: Interactive Tab Bar
        let (checks_total, checks_passed, _, _, _) = self.checks_counts();
        let (comments_total, comments_unresolved) = self.comments_counts();
        let tab_labels = [
            " 1 Overview ".to_owned(),
            if checks_total > 0 {
                format!(" 2 Checks ({checks_passed}/{checks_total}) ")
            } else {
                " 2 Checks (0) ".to_owned()
            },
            if comments_unresolved > 0 {
                format!(" 3 Comments ({comments_unresolved} open) ")
            } else {
                format!(" 3 Comments ({comments_total}) ")
            },
        ];
        let mut tab_parts = vec![Part { text: " ".into(), role: Role::Muted }];
        let mut col = 1usize;
        self.tab_spans = [(0, 0); 3];
        self.action_spans.clear();
        for (i, label) in tab_labels.iter().enumerate() {
            if i > 0 {
                tab_parts.push(Part { text: " ".into(), role: Role::Muted });
                col += 1;
            }
            let start = col;
            let w = label.width();
            let end = (start + w).min(width);
            self.tab_spans[i] = (start, end);
            col += w;
            let active = self.tab as usize == i;
            tab_parts.push(Part {
                text: label.clone(),
                role: if active { Role::Selected } else { Role::Muted },
            });
        }

        // Right-aligned GitHub-style clickable action pills when width permits
        if self.has_pr() {
            let mut pills: Vec<(&str, Role, HeaderAction)> = Vec::new();
            if self.has_failed_checks() || self.is_conflicting() {
                pills.push(("[f Fix]", Role::Error, HeaderAction::Fix));
            }
            if self.has_review_feedback() {
                pills.push(("[c Address]", Role::Warn, HeaderAction::Address));
            }
            pills.push(("[o Open]", Role::Accent, HeaderAction::Open));
            pills.push(("[r Refresh]", Role::Muted, HeaderAction::Refresh));
            pills.push(("[y Copy]", Role::Muted, HeaderAction::Copy));

            let mut chosen: Vec<(&str, Role, HeaderAction)> = Vec::new();
            let mut pills_w = 0usize;
            for pill in pills {
                let add_w = pill.0.width() + usize::from(!chosen.is_empty());
                if col + 2 + pills_w + add_w <= width {
                    chosen.push(pill);
                    pills_w += add_w;
                }
            }
            if !chosen.is_empty() {
                let pad = width.saturating_sub(col + pills_w);
                tab_parts.push(Part { text: " ".repeat(pad), role: Role::Muted });
                col += pad;
                for (idx, (label, role, act)) in chosen.into_iter().enumerate() {
                    if idx > 0 {
                        tab_parts.push(Part { text: " ".into(), role: Role::Muted });
                        col += 1;
                    }
                    let start = col;
                    let w = label.width();
                    self.action_spans.push((start, (start + w).min(width), act));
                    col += w;
                    tab_parts.push(Part { text: label.to_owned(), role });
                }
            }
        }
        header.push(Row { parts: tab_parts });

        // Row 3: Divider
        header.push(Row::plain("─".repeat(width), Role::Muted));
        header
    }

    fn build_overview(&mut self, width: usize) -> Vec<Row> {
        let mut links = Vec::new();
        let mut rows = Vec::new();
        let pr_error = field(&self.pr, "error", false);
        if !pr_error.is_empty() {
            append(&mut rows, &pr_error, width, Role::Error);
            rows.push(Row::empty());
        }
        if !self.has_pr() {
            append(
                &mut rows,
                if self.loaded {
                    "No pull request found for the current branch."
                } else {
                    "Loading pull request…"
                },
                width,
                Role::Muted,
            );
            return rows;
        }

        let state_raw = self.pr["state"].as_str().unwrap_or("open").to_ascii_lowercase();
        let is_draft = state_raw == "draft" || self.pr["isDraft"] == true;
        let base = field(&self.pr, "baseRefName", true);
        let head = field(&self.pr, "headRefName", true);
        let mergeable = self.pr["mergeable"].as_str().unwrap_or("");
        let review = self.pr["reviewDecision"].as_str().unwrap_or("");
        let (checks_total, checks_passed, checks_failed, checks_pending, checks_skipped) = self.checks_counts();
        let (_, unresolved) = self.comments_counts();

        // Action callouts
        let callouts_before = rows.len();
        if mergeable == "CONFLICTING" {
            let target = if base.is_empty() { "base branch" } else { base.as_str() };
            append(
                &mut rows,
                &format!("! Merge conflicts with {target} · press f to resolve in agent"),
                width,
                Role::Error,
            );
        }
        if checks_failed > 0 {
            let noun = if checks_failed == 1 { "check" } else { "checks" };
            append(
                &mut rows,
                &format!("✗ {checks_failed} failing CI {noun} · press f to fix in agent, or 2 to inspect"),
                width,
                Role::Error,
            );
        }
        if unresolved > 0 {
            let noun = if unresolved == 1 { "thread" } else { "threads" };
            let role = if review == "CHANGES_REQUESTED" { Role::Error } else { Role::Warn };
            append(
                &mut rows,
                &format!("● {unresolved} unresolved review {noun} · press c/a to address in agent, or 3 to inspect"),
                width,
                role,
            );
        } else if review == "CHANGES_REQUESTED" {
            append(
                &mut rows,
                "● Changes requested · press c/a to address in agent, or 3 to inspect",
                width,
                Role::Error,
            );
        }
        if state_raw == "open"
            && !is_draft
            && checks_failed == 0
            && checks_pending == 0
            && unresolved == 0
            && mergeable == "MERGEABLE"
            && review != "CHANGES_REQUESTED"
        {
            append(&mut rows, "✓ Checks passing · Ready to merge", width, Role::Good);
        }
        if rows.len() > callouts_before {
            rows.push(Row::empty());
        }

        // Metadata summary: Branch + changed files
        let changed_files = self.pr["changedFiles"].as_u64().unwrap_or(0);
        let additions = self.pr["additions"].as_u64().unwrap_or(0);
        let deletions = self.pr["deletions"].as_u64().unwrap_or(0);
        let mut branch_parts = Vec::new();
        if !head.is_empty() && !base.is_empty() {
            branch_parts.push(format!("{head} → {base}"));
        } else if !head.is_empty() {
            branch_parts.push(head);
        }
        if changed_files > 0 {
            branch_parts.push(format!(
                "{changed_files} {} (+{additions} −{deletions})",
                if changed_files == 1 { "file" } else { "files" }
            ));
        }
        if !branch_parts.is_empty() {
            append(&mut rows, &format!("Branch     {}", branch_parts.join(" · ")), width, Role::Text);
        }

        // Reviewers
        let reviewers: Vec<&Value> = records(property(&self.pr, "reviewers")).collect();
        if !reviewers.is_empty() {
            let mut parts = vec![Part { text: "Reviewers  ".into(), role: Role::Muted }];
            for (idx, reviewer) in reviewers.iter().enumerate() {
                let login = field(reviewer, "login", true);
                if login.is_empty() { continue; }
                if idx > 0 {
                    parts.push(Part { text: "  ".into(), role: Role::Muted });
                }
                let (icon, role) = match reviewer["state"].as_str().unwrap_or("") {
                    "APPROVED" => ("✓", Role::Good),
                    "CHANGES_REQUESTED" => ("✗", Role::Error),
                    "COMMENTED" => ("●", Role::Accent),
                    _ => ("○", Role::Muted),
                };
                parts.push(Part { text: format!("{icon} @{login}"), role });
            }
            if parts.len() > 1 {
                rows.push(Row { parts });
            }
        }

        // Checks summary + top 5 failing/pending checks preview
        if checks_total > 0 {
            let mut summary = vec![format!("{checks_passed}/{checks_total} passed")];
            if checks_failed > 0 { summary.push(format!("{checks_failed} failed")); }
            if checks_pending > 0 { summary.push(format!("{checks_pending} pending")); }
            if checks_skipped > 0 { summary.push(format!("{checks_skipped} skipped")); }
            let role = if checks_failed > 0 {
                Role::Error
            } else if checks_pending > 0 {
                Role::Warn
            } else {
                Role::Good
            };
            append(&mut rows, &format!("Checks     {}", summary.join(" · ")), width, role);

            let items = self.check_items();
            let mut preview: Vec<(usize, &Value, CheckStatus)> = items
                .iter()
                .enumerate()
                .filter_map(|(orig_idx, &item)| {
                    let st = CheckStatus::from_value(item);
                    matches!(st, CheckStatus::Fail | CheckStatus::Pending).then_some((orig_idx, item, st))
                })
                .collect();
            preview.sort_by_key(|(_, _, st)| if *st == CheckStatus::Fail { 0 } else { 1 });
            for (orig_idx, item, st) in preview.into_iter().take(5) {
                let (icon, role) = st.icon();
                let name = field(item, "name", true);
                let workflow = field(item, "workflow", true);
                let line = if workflow.is_empty() {
                    format!("  {icon} {name}")
                } else {
                    format!("  {icon} {name} ({workflow})")
                };
                let start_row = rows.len();
                append(&mut rows, &line, width, role);
                for r in start_row..rows.len() {
                    links.push((r, OverviewTarget::Check(orig_idx)));
                }
            }
        } else {
            append(&mut rows, "Checks     None", width, Role::Muted);
        }

        // Unresolved review threads preview (top 5, clickable to jump to Comments)
        let unresolved_threads: Vec<(usize, &Value)> = self
            .threads()
            .into_iter()
            .enumerate()
            .filter(|(_, t)| t["isResolved"].as_bool() != Some(true))
            .collect();
        if !unresolved_threads.is_empty() {
            rows.push(Row::empty());
            rows.push(Row::plain("Unresolved threads", Role::Heading));
            for (t_idx, thread) in unresolved_threads.into_iter().take(5) {
                let path = field(thread, "path", true);
                let line_num = thread["line"].as_u64().or_else(|| thread["originalLine"].as_u64());
                let loc = match line_num {
                    Some(n) if n > 0 => format!("{path}:{n}"),
                    _ => path,
                };
                let first_author = records(property(thread, "comments"))
                    .next()
                    .map(author_of)
                    .unwrap_or_default();
                let label = if first_author.is_empty() {
                    format!("  ● {loc}")
                } else {
                    format!("  ● {loc} (@{first_author})")
                };
                let start_row = rows.len();
                append(&mut rows, &label, width, Role::Accent);
                for r in start_row..rows.len() {
                    links.push((r, OverviewTarget::Comment(t_idx)));
                }
            }
        }

        // Description
        rows.push(Row::empty());
        rows.push(Row::plain("Description", Role::Heading));
        let body = field(&self.pr, "body", false);
        if body.trim().is_empty() {
            append(&mut rows, "No description provided.", width, Role::Muted);
        } else {
            append_markdown(&mut rows, &body, width);
        }

        self.overview_links = links;
        rows
    }

    fn build_check_detail(&self, pane: usize, narrow: bool) -> Vec<Row> {
        let items = self.check_items();
        if items.is_empty() {
            return vec![Row::plain(
                fit("No CI checks reported for this pull request.", pane).into_owned(),
                Role::Muted,
            )];
        }
        let idx = self.check_selected.min(items.len() - 1);
        let item = items[idx];
        let status = CheckStatus::from_value(item);
        let (icon, status_role) = status.icon();
        let name = field(item, "name", true);
        let workflow = field(item, "workflow", true);
        let status_text = field(item, "statusText", true);
        let description = field(item, "description", false);
        let url = field(item, "url", true);

        let mut rows = Vec::new();
        if narrow {
            rows.push(Row {
                parts: vec![
                    Part { text: format!("{}/{}  ", idx + 1, items.len()), role: Role::Muted },
                    Part { text: format!("{icon} "), role: status_role },
                    Part { text: fit(&name, pane.saturating_sub(10)).into_owned(), role: Role::Heading },
                ],
            });
        } else {
            rows.push(Row {
                parts: vec![
                    Part { text: format!("{icon} "), role: status_role },
                    Part { text: fit(&name, pane.saturating_sub(2)).into_owned(), role: Role::Heading },
                ],
            });
        }
        rows.push(Row::empty());
        if !workflow.is_empty() {
            append(&mut rows, &format!("Workflow     {workflow}"), pane, Role::Text);
        }
        let display_status = if !status_text.is_empty() {
            status_text
        } else {
            match status {
                CheckStatus::Fail => "Failed".to_owned(),
                CheckStatus::Pending => "Pending".to_owned(),
                CheckStatus::Pass => "Passed".to_owned(),
                CheckStatus::Skipped => "Skipped".to_owned(),
            }
        };
        rows.push(Row {
            parts: vec![
                Part { text: "Status       ".into(), role: Role::Muted },
                Part { text: fit(&display_status, pane.saturating_sub(13)).into_owned(), role: status_role },
            ],
        });
        if !description.trim().is_empty() {
            rows.push(Row::empty());
            rows.push(Row::plain("Details", Role::Heading));
            append(&mut rows, &description, pane, Role::Text);
        }
        if !url.is_empty() {
            rows.push(Row::empty());
            append(&mut rows, &format!("URL  {url}"), pane, Role::Muted);
        }
        rows
    }

    fn build_comment_detail(&mut self, pane: usize, narrow: bool) -> Vec<Row> {
        let mut offsets = Vec::new();
        let items = self.filtered_comments();
        if items.is_empty() {
            self.comment_offsets.clear();
            let msg = if self.unresolved_only && (!self.threads().is_empty() || !self.conversation().is_empty()) {
                "No unresolved review threads. Press u to show all comments."
            } else {
                "No comments or reviews on this pull request."
            };
            return wrap(msg, pane).into_iter().map(|l| Row::plain(l, Role::Muted)).collect();
        }
        let selected_idx = self.comment_selected.min(items.len() - 1);
        let mut rows = Vec::new();

        if narrow {
            let filter_tag = if self.unresolved_only { " · unresolved only" } else { "" };
            rows.push(Row::plain(
                fit(&format!("Item {}/{}{filter_tag}", selected_idx + 1, items.len()), pane).into_owned(),
                Role::Muted,
            ));
        }

        let threads = self.threads();
        let conv = self.conversation();
        let divider_w = pane.min(64);

        for (item_idx, source) in items.iter().copied().enumerate() {
            if item_idx > 0 {
                rows.push(Row::empty());
                rows.push(Row::plain("─".repeat(divider_w), Role::Muted));
                rows.push(Row::empty());
            }
            offsets.push(rows.len());
            let is_active = item_idx == selected_idx;
            let lead = if is_active {
                Part { text: "▌ ".into(), role: Role::Accent }
            } else {
                Part { text: "  ".into(), role: Role::Muted }
            };

            match source {
                CommentSource::Thread(t_idx) => {
                    let Some(thread) = threads.get(t_idx) else { continue; };
                    let path = field(thread, "path", true);
                    let line_num = thread["line"].as_u64().or_else(|| thread["originalLine"].as_u64());
                    let loc = match line_num {
                        Some(n) if n > 0 => format!("{path}:{n}"),
                        _ => if path.is_empty() { "Inline thread".to_owned() } else { path },
                    };
                    let resolved = thread["isResolved"].as_bool() == Some(true);
                    let outdated = thread["isOutdated"].as_bool() == Some(true);

                    let mut header_parts = vec![
                        lead,
                        Part { text: loc, role: Role::Heading },
                        Part { text: " ".into(), role: Role::Muted },
                        Part {
                            text: if resolved { "[Resolved]".into() } else { "[Unresolved]".into() },
                            role: if resolved { Role::Good } else { Role::Error },
                        },
                    ];
                    if outdated {
                        header_parts.push(Part { text: " (Outdated)".into(), role: Role::Muted });
                    }
                    rows.push(Row { parts: header_parts });

                    let hunk = field(thread, "diffHunk", false);
                    if !hunk.is_empty() {
                        rows.push(Row::empty());
                        let all_lines: Vec<&str> = hunk.lines().collect();
                        let start = all_lines.len().saturating_sub(8);
                        for line in &all_lines[start..] {
                            let role = if line.starts_with("@@") {
                                Role::Accent
                            } else if line.starts_with('+') {
                                Role::Good
                            } else if line.starts_with('-') {
                                Role::Error
                            } else {
                                Role::Muted
                            };
                            append(&mut rows, line, pane, role);
                        }
                    }

                    let comments: Vec<&Value> = records(property(thread, "comments")).collect();
                    if comments.is_empty() {
                        rows.push(Row::empty());
                        rows.push(Row::plain("No comment body.", Role::Muted));
                    } else {
                        for comment in comments {
                            rows.push(Row::empty());
                            let author = author_of(comment);
                            let time = time_of(comment);
                            let mut meta = Vec::new();
                            if !author.is_empty() {
                                meta.push(Part { text: format!("@{author}"), role: Role::Accent });
                            }
                            if !time.is_empty() {
                                if !meta.is_empty() {
                                    meta.push(Part { text: " · ".into(), role: Role::Muted });
                                }
                                meta.push(Part { text: time, role: Role::Muted });
                            }
                            if !meta.is_empty() {
                                rows.push(Row { parts: meta });
                            }
                            let body = field(comment, "body", false);
                            if body.trim().is_empty() {
                                append(&mut rows, "(empty comment)", pane, Role::Muted);
                            } else {
                                append_markdown(&mut rows, &body, pane);
                            }
                        }
                    }
                }
                CommentSource::Conversation(c_idx) => {
                    let Some(item) = conv.get(c_idx) else { continue; };
                    let author = author_of(item);
                    let kind = item["kind"].as_str().unwrap_or("comment");
                    let state_label = {
                        let raw = field(item, "stateLabel", true);
                        if !raw.is_empty() {
                            raw
                        } else {
                            match kind {
                                "review_approved" => "Approved".to_owned(),
                                "review_changes_requested" => "Changes requested".to_owned(),
                                "review_commented" => "Reviewed".to_owned(),
                                _ => "Comment".to_owned(),
                            }
                        }
                    };
                    let state_role = match kind {
                        "review_changes_requested" => Role::Error,
                        "review_approved" => Role::Good,
                        _ => Role::Muted,
                    };
                    let time = time_of(item);
                    let mut meta = vec![lead];
                    if !author.is_empty() {
                        meta.push(Part { text: format!("@{author}"), role: Role::Accent });
                        meta.push(Part { text: " · ".into(), role: Role::Muted });
                    }
                    meta.push(Part { text: state_label, role: state_role });
                    if !time.is_empty() {
                        meta.push(Part { text: " · ".into(), role: Role::Muted });
                        meta.push(Part { text: time, role: Role::Muted });
                    }
                    rows.push(Row { parts: meta });
                    rows.push(Row::empty());
                    let body = field(item, "body", false);
                    if body.trim().is_empty() {
                        append(&mut rows, "No comment body.", pane, Role::Muted);
                    } else {
                        append_markdown(&mut rows, &body, pane);
                    }
                }
            }
        }
        self.comment_offsets = offsets;
        rows
    }

    fn rail_len(&self) -> usize {
        match self.tab {
            Tab::Overview => 0,
            Tab::Checks => self.check_items().len(),
            Tab::Comments => self.filtered_comments().len(),
        }
    }

    fn draw_row(&self, frame: &mut Frame<'_>, row: &Row, x: u16, y: u16, width: usize) {
        let buffer = frame.buffer_mut();
        let mut used = 0;
        for part in &row.parts {
            if used >= width { break; }
            let avail = width - used;
            let text = fit(&part.text, avail);
            buffer.set_stringn(x + used as u16, y, text.as_ref(), avail, part.role.style());
            used += text.width().min(avail);
        }
    }

    fn draw_rail_row(&self, frame: &mut Frame<'_>, index: usize, x: u16, y: u16) {
        let rw = self.rail_width;
        let sep = Part { text: "│ ".into(), role: Role::Muted };
        let row = match self.tab {
            Tab::Checks => {
                let items = self.check_items();
                if let Some(item) = items.get(index) {
                    let selected = index == self.check_selected;
                    let status = CheckStatus::from_value(item);
                    let (icon, icon_role) = status.icon();
                    let name = field(item, "name", true);
                    let marker = if selected { '›' } else { ' ' };
                    let text = format!("{marker} {icon} {name}");
                    let fitted = padded(&fit(&text, rw.saturating_sub(1)), rw);
                    if selected {
                        Row { parts: vec![Part { text: fitted, role: Role::Selected }, sep] }
                    } else {
                        let prefix = format!("{marker} {icon} ");
                        let prefix_w = prefix.width();
                        let rest_w = rw.saturating_sub(prefix_w);
                        let rest = padded(&fit(&name, rest_w.saturating_sub(1)), rest_w);
                        Row {
                            parts: vec![
                                Part { text: prefix, role: icon_role },
                                Part { text: rest, role: Role::Text },
                                sep,
                            ],
                        }
                    }
                } else {
                    Row { parts: vec![Part { text: " ".repeat(rw), role: Role::Text }, sep] }
                }
            }
            Tab::Comments => {
                let items = self.filtered_comments();
                if let Some(&source) = items.get(index) {
                    let selected = index == self.comment_selected;
                    let marker = if selected { '›' } else { ' ' };
                    let (icon, icon_role, label) = match source {
                        CommentSource::Thread(t_idx) => {
                            let threads = self.threads();
                            if let Some(t) = threads.get(t_idx) {
                                let resolved = t["isResolved"].as_bool() == Some(true);
                                let path = field(t, "path", true);
                                let short = path.rsplit('/').next().unwrap_or(&path);
                                let line_num = t["line"].as_u64().or_else(|| t["originalLine"].as_u64());
                                let loc = match line_num {
                                    Some(n) if n > 0 => format!("{short}:{n}"),
                                    _ => short.to_owned(),
                                };
                                if resolved { ("✓", Role::Good, loc) } else { ("●", Role::Accent, loc) }
                            } else {
                                ("●", Role::Muted, "Thread".to_owned())
                            }
                        }
                        CommentSource::Conversation(c_idx) => {
                            let conv = self.conversation();
                            if let Some(c) = conv.get(c_idx) {
                                let author = author_of(c);
                                let who = if author.is_empty() { "comment".to_owned() } else { format!("@{author}") };
                                match c["kind"].as_str() {
                                    Some("review_changes_requested") => ("✗", Role::Error, who),
                                    Some("review_approved") => ("✓", Role::Good, who),
                                    _ => ("●", Role::Muted, who),
                                }
                            } else {
                                ("●", Role::Muted, "Comment".to_owned())
                            }
                        }
                    };
                    if selected {
                        let text = format!("{marker} {icon} {label}");
                        let fitted = padded(&fit(&text, rw.saturating_sub(1)), rw);
                        Row { parts: vec![Part { text: fitted, role: Role::Selected }, sep] }
                    } else {
                        let prefix = format!("{marker} {icon} ");
                        let prefix_w = prefix.width();
                        let rest_w = rw.saturating_sub(prefix_w);
                        let rest = padded(&fit(&label, rest_w.saturating_sub(1)), rest_w);
                        Row {
                            parts: vec![
                                Part { text: prefix, role: icon_role },
                                Part { text: rest, role: Role::Text },
                                sep,
                            ],
                        }
                    }
                } else {
                    Row { parts: vec![Part { text: " ".repeat(rw), role: Role::Text }, sep] }
                }
            }
            Tab::Overview => return,
        };
        self.draw_row(frame, &row, x, y, rw + 2);
    }

    fn footer_text(&self, width: usize) -> (String, Role) {
        if !self.notice.is_empty() {
            let text = if self.notice_error {
                format!("! {}", self.notice)
            } else {
                self.notice.clone()
            };
            let role = if self.notice_error { Role::Error } else { Role::Accent };
            return (text, role);
        }
        let wide = width >= 64;
        let mut hints: Vec<&str> = Vec::new();
        hints.push(if wide { "←→/1-3 Tab" } else { "←→/1-3" });
        if self.prs.len() > 1 {
            hints.push(if wide { "p Next PR" } else { "p PR" });
        }
        match self.tab {
            Tab::Overview => {
                hints.push(if wide { "↑↓ Scroll" } else { "↑↓" });
                hints.push(if wide { "o Open" } else { "o" });
                hints.push(if wide { "r Refresh" } else { "r" });
                if self.has_failed_checks() || self.is_conflicting() {
                    hints.push(if wide { "f Fix" } else { "f" });
                }
                if self.has_review_feedback() {
                    hints.push(if wide { "c Address" } else { "c" });
                }
            }
            Tab::Checks => {
                hints.push(if wide { "↑↓/[] Check" } else { "[]" });
                hints.push(if wide { "↵/o Open" } else { "o" });
                if self.has_failed_checks() {
                    hints.push(if wide { "f Fix" } else { "f" });
                }
                hints.push(if wide { "r Refresh" } else { "r" });
            }
            Tab::Comments => {
                hints.push(if wide { "[] Thread" } else { "[]" });
                hints.push(if wide { "↑↓ Scroll" } else { "↑↓" });
                hints.push(if self.unresolved_only {
                    if wide { "u All" } else { "u*" }
                } else if wide {
                    "u Unresolved"
                } else {
                    "u"
                });
                hints.push(if wide { "c Draft" } else { "c" });
                hints.push(if wide { "a All" } else { "a" });
                hints.push(if wide { "o Open" } else { "o" });
            }
        }
        hints.push(if wide { "Esc Close" } else { "Esc" });
        (format!(" {}", hints.join("   ")), Role::Muted)
    }

    pub fn draw(&mut self, frame: &mut Frame<'_>) {
        let area = frame.area();
        self.origin = (area.x, area.y);
        let width = usize::from(area.width.saturating_sub(1));
        let height = usize::from(area.height);
        if width == 0 || height == 0 { return; }

        if width != self.width || height != self.height {
            self.width = width;
            self.height = height;
            self.dirty = true;
        }

        frame.buffer_mut().set_style(Rect::new(area.x, area.y, width as u16, area.height), Role::Text.style());

        let header = self.build_header(width);
        let header_count = header.len().min(height);
        for (i, row) in header.iter().take(header_count).enumerate() {
            self.draw_row(frame, row, area.x, area.y + i as u16, width);
        }

        let footer = height >= HEADER_ROWS + 2;
        self.body_top = header_count;
        self.page = height.saturating_sub(self.body_top + usize::from(footer));

        let rail_items = self.rail_len();
        self.rail_width = if self.tab != Tab::Overview && width >= 76 && rail_items > 0 && self.page >= 4 {
            let cap = if width >= 96 { 34 } else { 26 };
            cap.min(width / 3)
        } else {
            0
        };
        self.rail_height = if self.rail_width > 0 { self.page } else { 0 };
        let pane = width.saturating_sub(if self.rail_width > 0 { self.rail_width + 2 } else { 0 }).max(1);

        if self.dirty || self.cached_pane != pane {
            self.cached_pane = pane;
            self.dirty = false;
            self.body_rows = match self.tab {
                Tab::Overview => self.build_overview(pane),
                Tab::Checks => self.build_check_detail(pane, self.rail_width == 0),
                Tab::Comments => self.build_comment_detail(pane, self.rail_width == 0),
            };
            if self.tab == Tab::Comments && self.pending_comment_jump {
                self.pending_comment_jump = false;
                if let Some(&off) = self.comment_offsets.get(self.comment_selected) {
                    self.comment_top = off;
                }
            }
        }

        if self.rail_height > 0 {
            match self.tab {
                Tab::Checks => {
                    if self.check_selected < self.check_rail_start {
                        self.check_rail_start = self.check_selected;
                    } else if self.check_selected >= self.check_rail_start + self.rail_height {
                        self.check_rail_start = self.check_selected - self.rail_height + 1;
                    }
                    self.check_rail_start = self.check_rail_start.min(rail_items.saturating_sub(self.rail_height));
                }
                Tab::Comments => {
                    if self.comment_selected < self.comment_rail_start {
                        self.comment_rail_start = self.comment_selected;
                    } else if self.comment_selected >= self.comment_rail_start + self.rail_height {
                        self.comment_rail_start = self.comment_selected - self.rail_height + 1;
                    }
                    self.comment_rail_start = self.comment_rail_start.min(rail_items.saturating_sub(self.rail_height));
                }
                Tab::Overview => {}
            }
        }

        let max = self.maximum();
        let top = self.current_top().min(max);
        *self.current_top_mut() = top;

        let rail_start = match self.tab {
            Tab::Checks => self.check_rail_start,
            Tab::Comments => self.comment_rail_start,
            Tab::Overview => 0,
        };

        for row_idx in 0..self.page {
            let y = area.y + (self.body_top + row_idx) as u16;
            let mut x = area.x;
            if self.rail_width > 0 {
                self.draw_rail_row(frame, rail_start + row_idx, x, y);
                x += (self.rail_width + 2) as u16;
            }
            if let Some(row) = self.body_rows.get(top + row_idx) {
                self.draw_row(frame, row, x, y, pane);
            }
        }

        if footer {
            let (text, role) = self.footer_text(width);
            self.draw_row(
                frame,
                &Row::plain(fit(&text, width).into_owned(), role),
                area.x,
                area.y + area.height - 1,
                width,
            );
        }
    }

    fn open_selected_action(&self) -> Value {
        match self.tab {
            Tab::Overview => json!({"type": "open-pr-url"}),
            Tab::Checks => {
                let items = self.check_items();
                if let Some(id) = items.get(self.check_selected).and_then(|c| c["id"].as_str()).filter(|s| !s.is_empty()) {
                    json!({"type": "open-pr-url", "target": "check", "id": id})
                } else {
                    json!({"type": "open-pr-url"})
                }
            }
            Tab::Comments => {
                let items = self.filtered_comments();
                match items.get(self.comment_selected).copied() {
                    Some(CommentSource::Thread(idx)) => {
                        if let Some(id) = self.threads().get(idx).and_then(|t| t["id"].as_str()).filter(|s| !s.is_empty()) {
                            return json!({"type": "open-pr-url", "target": "thread", "id": id});
                        }
                    }
                    Some(CommentSource::Conversation(idx)) => {
                        if let Some(id) = self.conversation().get(idx).and_then(|c| c["id"].as_str()).filter(|s| !s.is_empty()) {
                            return json!({"type": "open-pr-url", "target": "comment", "id": id});
                        }
                    }
                    None => {}
                }
                json!({"type": "open-pr-url"})
            }
        }
    }

    fn selected_comment_id(&self) -> Option<String> {
        let items = self.filtered_comments();
        match items.get(self.comment_selected).copied()? {
            CommentSource::Thread(idx) => self
                .threads()
                .get(idx)
                .and_then(|t| t["id"].as_str())
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            CommentSource::Conversation(idx) => self
                .conversation()
                .get(idx)
                .and_then(|c| c["id"].as_str())
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
        }
    }

    fn tab_at(&self, local_x: usize, local_y: usize) -> Option<Tab> {
        if local_y != 2 { return None; }
        for (i, &(start, end)) in self.tab_spans.iter().enumerate() {
            if local_x >= start && local_x < end {
                return Some(match i {
                    0 => Tab::Overview,
                    1 => Tab::Checks,
                    _ => Tab::Comments,
                });
            }
        }
        None
    }

    fn action_at(&self, local_x: usize, local_y: usize) -> Option<HeaderAction> {
        if local_y != 2 { return None; }
        for &(start, end, act) in &self.action_spans {
            if local_x >= start && local_x < end {
                return Some(act);
            }
        }
        None
    }

    fn run_header_action(&mut self, action: HeaderAction) -> Option<Value> {
        match action {
            HeaderAction::Open => Some(self.open_selected_action()),
            HeaderAction::Refresh => {
                self.notice = "Refreshing PR…".to_owned();
                self.notice_error = false;
                Some(json!({"type": "refresh-pr"}))
            }
            HeaderAction::Copy => {
                if let Some(text) = self.copy_current_tab_text() {
                    self.pending_copy = Some(text);
                    self.notice = "Copied to clipboard".to_owned();
                    self.notice_error = false;
                }
                None
            }
            HeaderAction::Fix => {
                if self.has_failed_checks() {
                    Some(json!({"type": "draft-pr", "intent": "fix-checks"}))
                } else if self.is_conflicting() {
                    Some(json!({"type": "draft-pr", "intent": "resolve-conflicts"}))
                } else {
                    None
                }
            }
            HeaderAction::Address => {
                if self.tab == Tab::Comments {
                    if let Some(id) = self.selected_comment_id() {
                        return Some(json!({"type": "draft-pr", "intent": "address-thread", "id": id}));
                    }
                }
                Some(json!({"type": "draft-pr", "intent": "address-all-comments"}))
            }
        }
    }

    pub fn event(&mut self, event: Event) -> Option<Value> {
        match event {
            Event::Key(key) if key.kind != KeyEventKind::Release => {
                let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
                if key.code == KeyCode::Esc
                    || key.code == KeyCode::Char('q')
                    || (ctrl && matches!(key.code, KeyCode::Char('c' | 'd')))
                {
                    return Some(json!({"type": "close-preview"}));
                }
                if ctrl { return None; }
                self.held_tab = None;
                self.held_rail = None;

                match key.code {
                    KeyCode::Char('1') => { self.set_tab(Tab::Overview); return None; }
                    KeyCode::Char('2') => { self.set_tab(Tab::Checks); return None; }
                    KeyCode::Char('3') => { self.set_tab(Tab::Comments); return None; }
                    KeyCode::Left | KeyCode::Char('h') => { self.set_tab(self.tab.prev()); return None; }
                    KeyCode::Right | KeyCode::Char('l') => { self.set_tab(self.tab.next()); return None; }
                    KeyCode::BackTab => { self.set_tab(self.tab.prev()); return None; }
                    KeyCode::Tab if key.modifiers.contains(KeyModifiers::SHIFT) => {
                        self.set_tab(self.tab.prev());
                        return None;
                    }
                    KeyCode::Tab => { self.set_tab(self.tab.next()); return None; }
                    KeyCode::Char('y') => {
                        if let Some(text) = self.copy_current_tab_text() {
                            self.pending_copy = Some(text);
                            self.notice = "Copied to clipboard".to_owned();
                            self.notice_error = false;
                        }
                        return None;
                    }
                    KeyCode::Char('r') => {
                        self.notice = "Refreshing PR…".to_owned();
                        self.notice_error = false;
                        return Some(json!({"type": "refresh-pr"}));
                    }
                    KeyCode::Char('p') if self.prs.len() > 1 => return self.cycle_pr(1),
                    KeyCode::Char('P') if self.prs.len() > 1 => return self.cycle_pr(-1),
                    KeyCode::Char('o') => return Some(self.open_selected_action()),
                    KeyCode::Char('f') => {
                        if self.has_failed_checks() {
                            return Some(json!({"type": "draft-pr", "intent": "fix-checks"}));
                        } else if self.tab != Tab::Checks && self.is_conflicting() {
                            return Some(json!({"type": "draft-pr", "intent": "resolve-conflicts"}));
                        }
                        return None;
                    }
                    _ => {}
                }

                match self.tab {
                    Tab::Overview => match key.code {
                        KeyCode::Char('c' | 'a' | 'C') if self.has_review_feedback() => {
                            return Some(json!({"type": "draft-pr", "intent": "address-all-comments"}));
                        }
                        KeyCode::Home | KeyCode::Char('g') => self.overview_top = 0,
                        KeyCode::End | KeyCode::Char('G') => self.overview_top = self.maximum(),
                        KeyCode::Up | KeyCode::Char('k') => self.scroll_body(-1),
                        KeyCode::Down | KeyCode::Char('j') => self.scroll_body(1),
                        KeyCode::PageUp => self.scroll_body(-(self.page.saturating_sub(1).max(1) as isize)),
                        KeyCode::PageDown => self.scroll_body(self.page.saturating_sub(1).max(1) as isize),
                        _ => {}
                    },
                    Tab::Checks => match key.code {
                        KeyCode::Enter => {
                            let items = self.check_items();
                            if let Some(id) = items
                                .get(self.check_selected)
                                .and_then(|c| c["id"].as_str())
                                .filter(|s| !s.is_empty())
                            {
                                return Some(json!({"type": "open-pr-url", "target": "check", "id": id}));
                            }
                        }
                        KeyCode::Up | KeyCode::Char('k' | '[' | 'N') => {
                            if self.check_selected > 0 {
                                self.select_check(self.check_selected - 1);
                            }
                        }
                        KeyCode::Down | KeyCode::Char('j' | ']' | 'n') => {
                            if self.check_selected + 1 < self.check_items().len() {
                                self.select_check(self.check_selected + 1);
                            }
                        }
                        KeyCode::Home | KeyCode::Char('g') => self.select_check(0),
                        KeyCode::End | KeyCode::Char('G') => {
                            let len = self.check_items().len();
                            if len > 0 { self.select_check(len - 1); }
                        }
                        KeyCode::PageUp => self.scroll_body(-(self.page.saturating_sub(1).max(1) as isize)),
                        KeyCode::PageDown => self.scroll_body(self.page.saturating_sub(1).max(1) as isize),
                        _ => {}
                    },
                    Tab::Comments => match key.code {
                        KeyCode::Char('u') => {
                            self.unresolved_only = !self.unresolved_only;
                            self.comment_selected = 0;
                            self.comment_rail_start = 0;
                            self.comment_top = 0;
                            self.dirty = true;
                        }
                        KeyCode::Char('c') => {
                            if let Some(id) = self.selected_comment_id() {
                                return Some(json!({"type": "draft-pr", "intent": "address-thread", "id": id}));
                            }
                        }
                        KeyCode::Char('a' | 'C') => {
                            return Some(json!({"type": "draft-pr", "intent": "address-all-comments"}));
                        }
                        KeyCode::Char('[' | 'N') => {
                            if self.comment_selected > 0 {
                                self.select_comment(self.comment_selected - 1);
                            }
                        }
                        KeyCode::Char(']' | 'n') => {
                            if self.comment_selected + 1 < self.filtered_comments().len() {
                                self.select_comment(self.comment_selected + 1);
                            }
                        }
                        KeyCode::Home | KeyCode::Char('g') => self.comment_top = 0,
                        KeyCode::End | KeyCode::Char('G') => self.comment_top = self.maximum(),
                        KeyCode::Up | KeyCode::Char('k') => self.scroll_body(-1),
                        KeyCode::Down | KeyCode::Char('j') => self.scroll_body(1),
                        KeyCode::PageUp => self.scroll_body(-(self.page.saturating_sub(1).max(1) as isize)),
                        KeyCode::PageDown => self.scroll_body(self.page.saturating_sub(1).max(1) as isize),
                        _ => {}
                    },
                }
            }
            Event::Mouse(mouse) => {
                if mouse.column < self.origin.0 || mouse.row < self.origin.1 {
                    self.held_tab = None;
                    self.held_rail = None;
                    return None;
                }
                let x = usize::from(mouse.column - self.origin.0);
                let y = usize::from(mouse.row - self.origin.1);
                let tab_hit = self.tab_at(x, y);
                let action_hit = self.action_at(x, y);
                let row = y.checked_sub(self.body_top);
                let in_rail = self.rail_width > 0
                    && x < self.rail_width
                    && row.is_some_and(|r| r < self.rail_height);
                let rail_start = match self.tab {
                    Tab::Checks => self.check_rail_start,
                    Tab::Comments => self.comment_rail_start,
                    Tab::Overview => 0,
                };
                let rail_index = if in_rail { row.map(|r| rail_start + r) } else { None };

                match mouse.kind {
                    MouseEventKind::Down(MouseButton::Left) => {
                        self.held_tab = tab_hit;
                        self.held_action = action_hit;
                        self.held_rail = rail_index;
                    }
                    MouseEventKind::Up(MouseButton::Left) => {
                        let held_tab = self.held_tab.take();
                        let held_action = self.held_action.take();
                        let held_rail = self.held_rail.take();
                        if let Some(tab) = tab_hit.filter(|t| Some(*t) == held_tab) {
                            self.set_tab(tab);
                            return None;
                        }
                        if let Some(act) = action_hit.filter(|a| Some(*a) == held_action) {
                            return self.run_header_action(act);
                        }
                        if y == 0 && self.prs.len() > 1 {
                            return self.cycle_pr(1);
                        }
                        if let Some(idx) = rail_index.filter(|i| Some(*i) == held_rail && *i < self.rail_len()) {
                            match self.tab {
                                Tab::Checks => self.select_check(idx),
                                Tab::Comments => self.select_comment(idx),
                                Tab::Overview => {}
                            }
                            return None;
                        }
                        // Clicking body rows in Overview jumps to check/comment; in Comments selects that card.
                        if !in_rail {
                            if let Some(r) = row.filter(|&r| r < self.page) {
                                let abs_row = self.current_top() + r;
                                match self.tab {
                                    Tab::Overview => {
                                        if let Some(&(_, target)) = self.overview_links.iter().find(|&&(lr, _)| lr == abs_row) {
                                            match target {
                                                OverviewTarget::Check(ci) => {
                                                    self.set_tab(Tab::Checks);
                                                    self.select_check(ci);
                                                }
                                                OverviewTarget::Comment(ti) => {
                                                    self.unresolved_only = false;
                                                    self.set_tab(Tab::Comments);
                                                    if let Some(pos) = self.filtered_comments().iter().position(|c| *c == CommentSource::Thread(ti)) {
                                                        self.select_comment(pos);
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    Tab::Comments => {
                                        if let Some(idx) = self.comment_offsets.iter().rposition(|&off| off <= abs_row) {
                                            if idx != self.comment_selected {
                                                self.comment_selected = idx;
                                                self.dirty = true;
                                            }
                                        }
                                    }
                                    Tab::Checks => {}
                                }
                            }
                        }
                    }
                    MouseEventKind::Drag(_) => {
                        self.held_tab = None;
                        self.held_action = None;
                        self.held_rail = None;
                    }
                    MouseEventKind::ScrollLeft | MouseEventKind::ScrollRight => {
                        self.held_tab = None;
                        self.held_rail = None;
                        let now = Instant::now();
                        if self.last_hscroll.is_none_or(|t| now.duration_since(t) >= HSCROLL_DEBOUNCE) {
                            self.last_hscroll = Some(now);
                            let target = match (mouse.kind, self.tab) {
                                (MouseEventKind::ScrollRight, Tab::Overview) => Tab::Checks,
                                (MouseEventKind::ScrollRight, Tab::Checks) => Tab::Comments,
                                (MouseEventKind::ScrollLeft, Tab::Comments) => Tab::Checks,
                                (MouseEventKind::ScrollLeft, Tab::Checks) => Tab::Overview,
                                (_, cur) => cur,
                            };
                            self.set_tab(target);
                        }
                    }
                    MouseEventKind::ScrollUp | MouseEventKind::ScrollDown => {
                        self.held_tab = None;
                        self.held_rail = None;
                        let delta = if mouse.kind == MouseEventKind::ScrollUp { -3 } else { 3 };
                        if in_rail {
                            let max_start = self.rail_len().saturating_sub(self.rail_height);
                            match self.tab {
                                Tab::Checks => {
                                    self.check_rail_start = self.check_rail_start.saturating_add_signed(delta).min(max_start);
                                }
                                Tab::Comments => {
                                    self.comment_rail_start = self.comment_rail_start.saturating_add_signed(delta).min(max_start);
                                }
                                Tab::Overview => {}
                            }
                        } else {
                            self.scroll_body(delta);
                        }
                    }
                    _ => {}
                }
            }
            _ => {}
        }
        None
    }
}
