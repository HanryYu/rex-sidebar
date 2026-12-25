use std::collections::HashSet;

use crossterm::event::{Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind};
use ratatui::{layout::Rect, style::{Color, Modifier, Style}, Frame};
use serde_json::{json, Value};
use unicode_width::UnicodeWidthStr;

use crate::text::{clean, fit, wrap, Input};

const NULL: Value = Value::Null;

fn property<'a>(value: &'a Value, key: &str) -> &'a Value { value.get(key).unwrap_or(&NULL) }
fn records(value: &Value) -> impl Iterator<Item = &Value> {
    value.as_array().into_iter().flatten().filter(|v| v.is_object())
}
fn field(value: &Value, key: &str, fallback: &str, limit: usize) -> String {
    match value.get(key).and_then(Value::as_str).filter(|s| !s.is_empty()) {
        Some(s) => {
            let end = s.char_indices().nth(limit).map_or(s.len(), |(i, _)| i);
            clean(&s[..end], true)
        }
        None => clean(fallback, true),
    }
}
fn scalar(value: &Value) -> String {
    match value {
        Value::String(s) => clean(s, true),
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => b.to_string(),
        Value::Null => "0".to_owned(),
        _ => String::new(),
    }
}
fn commit_id(value: &str) -> bool {
    let bytes = value.as_bytes();
    matches!(bytes.len(), 40 | 64) && bytes.iter().all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
}
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::String(s) => !s.is_empty(),
        Value::Number(n) => n.as_f64().is_some_and(|v| v != 0.0),
        _ => true,
    }
}
fn execution_cwd(script: &Value) -> Option<&Value> {
    script.get("executionCwd").filter(|v| !v.is_null()).or_else(|| script.get("cwd"))
}
fn script<'a>(snapshot: &'a Value, id: &str) -> Option<&'a Value> {
    records(property(property(snapshot, "project"), "scripts"))
        .find(|s| s.get("id").and_then(Value::as_str) == Some(id))
}
fn project_subagent<'a>(snapshot: &'a Value, id: &str) -> Option<&'a Value> {
    let project = property(snapshot, "project");
    records(property(project, "subagents"))
        .chain(records(property(project, "agentTasks")).filter(|t| t["kind"] == "subagent"))
        .find(|s| s.get("id").and_then(Value::as_str) == Some(id))
}
fn is_visible_sidebar_pr(pr: &Value, show_merged: bool) -> bool {
    pr.is_object()
        && pr["number"].as_u64().unwrap_or(0) > 0
        && (show_merged || !pr["state"].as_str().unwrap_or("").eq_ignore_ascii_case("merged"))
}
fn project_prs(project: &Value) -> Vec<&Value> {
    let show_merged = project.get("showMergedPrs").and_then(Value::as_bool).unwrap_or(false);
    if let Some(arr) = project.get("prs").and_then(Value::as_array) {
        return arr.iter().filter(|pr| is_visible_sidebar_pr(pr, show_merged)).collect();
    }
    let pr = property(project, "pr");
    if is_visible_sidebar_pr(pr, show_merged) {
        vec![pr]
    } else {
        Vec::new()
    }
}
fn draw_spans(
    buffer: &mut ratatui::buffer::Buffer,
    mut x: u16,
    y: u16,
    mut room: usize,
    spans: &[(String, Role)],
) -> usize {
    let mut drawn = 0;
    for (segment, role) in spans {
        if room == 0 {
            break;
        }
        let fitted = fit(segment, room);
        let width = UnicodeWidthStr::width(fitted.as_ref());
        if width == 0 {
            continue;
        }
        buffer.set_stringn(x, y, fitted.as_ref(), room, role.style());
        x += width as u16;
        room = room.saturating_sub(width);
        drawn += width;
    }
    drawn
}

fn concat_spans(spans: &[(String, Role)]) -> String {
    let mut out = String::new();
    for (text, _) in spans {
        out.push_str(text);
    }
    out
}

fn add_pr_rows(
    rows: &mut Rows,
    pr: &Value,
    label_prefix: &str,
    identity: String,
    title_identity: String,
    status_identity: String,
    content_width: usize,
) {
    let pr_number = pr["number"].as_u64().unwrap_or(0);
    let state_raw = pr["state"].as_str().unwrap_or("open").to_ascii_lowercase();
    let (state_icon, state_label, state_role) = match state_raw.as_str() {
        "merged" => ("◆", "Merged", Role::Merged),
        "closed" => ("○", "Closed", Role::Muted),
        "draft" => ("◌", "Draft", Role::Warn),
        _ if pr["isDraft"] == true => ("◌", "Draft", Role::Warn),
        _ => ("●", "Open", Role::Good),
    };
    let checks = property(pr, "checks");
    let checks_total = checks["total"].as_u64().unwrap_or(0);
    let checks_passed = checks["passed"].as_u64().unwrap_or(0);
    let checks_failed = checks["failed"].as_u64().unwrap_or(0);
    let checks_pending = checks["pending"].as_u64().unwrap_or(0);
    let mergeable = pr["mergeable"].as_str().unwrap_or("");
    let review = pr["reviewDecision"].as_str().unwrap_or("");
    let comments = property(pr, "comments");
    let unresolved = comments["unresolved"].as_u64().unwrap_or(0);
    let total_comments = comments["total"].as_u64().unwrap_or(0);
    let base = field(pr, "baseRefName", "", 128);
    let additions = pr["additions"].as_u64().unwrap_or(0);
    let deletions = pr["deletions"].as_u64().unwrap_or(0);
    let has_diff_stats = additions > 0 || deletions > 0;

    let mut detail_spans: Vec<(String, Role)> = Vec::new();
    let mut used_diff_stats = false;
    let mut used_base = false;
    let (detail, detail_role) = if mergeable == "CONFLICTING" {
        (Some("! conflicts".to_owned()), Role::Error)
    } else if checks_failed > 0 {
        (Some(format!("✗ {checks_passed}/{checks_total}")), Role::Error)
    } else if checks_pending > 0 {
        (Some(format!("◐ {checks_passed}/{checks_total}")), Role::Warn)
    } else if checks_total > 0 {
        (Some(format!("✓ {checks_passed}/{checks_total}")), Role::Good)
    } else if has_diff_stats {
        used_diff_stats = true;
        detail_spans = vec![
            (format!("+{additions}"), Role::Good),
            (" ".to_owned(), Role::Muted),
            (format!("-{deletions}"), Role::Error),
        ];
        (Some(concat_spans(&detail_spans)), Role::Muted)
    } else if review == "CHANGES_REQUESTED" {
        (Some("changes req".to_owned()), Role::Error)
    } else if review == "APPROVED" {
        (Some("✓ approved".to_owned()), Role::Good)
    } else if unresolved > 0 {
        (Some(format!("{unresolved} open")), Role::Warn)
    } else if !base.is_empty() {
        used_base = true;
        (Some(format!("→ {base}")), Role::Muted)
    } else {
        (None, Role::Muted)
    };

    let action = pr["key"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map_or_else(|| Action::new("open-pr"), |key| Action::id("open-pr", key));

    let primary_spans = vec![
        (format!("{state_icon} "), state_role),
        (format!("{label_prefix} #{pr_number}"), Role::Heading),
        (" · ".to_owned(), Role::Muted),
        (state_label.to_owned(), state_role),
    ];
    let item = rows.add(
        concat_spans(&primary_spans),
        state_role,
        identity,
        Some(action.clone()),
        detail,
    );
    item.spans = primary_spans;
    item.detail_role = detail_role;
    item.detail_spans = detail_spans;

    let title = field(pr, "title", "", 256);
    if !title.is_empty() {
        let title_spans = vec![
            ("  │ ".to_owned(), Role::Muted),
            (title, Role::Text),
        ];
        let title_detail_spans = if !used_diff_stats && has_diff_stats {
            vec![
                (format!("+{additions}"), Role::Good),
                (" ".to_owned(), Role::Muted),
                (format!("-{deletions}"), Role::Error),
            ]
        } else {
            Vec::new()
        };
        let title_detail = (!title_detail_spans.is_empty()).then(|| concat_spans(&title_detail_spans));
        let item = rows.add(
            concat_spans(&title_spans),
            Role::Text,
            title_identity,
            None,
            title_detail,
        );
        item.spans = title_spans;
        item.detail_spans = title_detail_spans;
        item.click_action = Some(action.clone());
    }

    let mut pills: Vec<(String, Role)> = Vec::new();
    if mergeable == "CONFLICTING" {
        pills.push(("Conflicts".to_owned(), Role::Error));
    }
    match review {
        "CHANGES_REQUESTED" => pills.push(("Changes requested".to_owned(), Role::Error)),
        "APPROVED" => pills.push(("Approved".to_owned(), Role::Good)),
        "REVIEW_REQUIRED" => pills.push(("Review required".to_owned(), Role::Warn)),
        _ => {}
    }
    if unresolved > 0 {
        pills.push((format!("{unresolved} unresolved"), Role::Warn));
    } else if total_comments > 0 {
        pills.push((
            format!(
                "{total_comments} {}",
                if total_comments == 1 { "comment" } else { "comments" }
            ),
            Role::Muted,
        ));
    }

    let core_empty = pills.is_empty();
    let mut current_width: usize = 4 + pills.iter().map(|(s, _)| UnicodeWidthStr::width(s.as_str())).sum::<usize>()
        + pills.len().saturating_sub(1) * 3;

    let checks_pill = if checks_failed > 0 {
        Some((
            if core_empty { "Checks failing".to_owned() } else { format!("{checks_failed} failed") },
            Role::Error,
        ))
    } else if checks_pending > 0 {
        Some(("Checks pending".to_owned(), Role::Warn))
    } else if checks_total > 0 {
        Some(("Checks passing".to_owned(), Role::Good))
    } else {
        None
    };
    if let Some((text, role)) = checks_pill {
        let extra = UnicodeWidthStr::width(text.as_str()) + if pills.is_empty() { 0 } else { 3 };
        if core_empty || current_width + extra <= content_width {
            pills.push((text, role));
            current_width += extra;
        }
    }
    if !used_base && !base.is_empty() {
        let base_pill = format!("→ {base}");
        let extra = UnicodeWidthStr::width(base_pill.as_str()) + if pills.is_empty() { 0 } else { 3 };
        if pills.is_empty() || current_width + extra <= content_width {
            pills.push((base_pill, Role::Muted));
        }
    }

    if !pills.is_empty() {
        let mut status_spans = vec![("  │ ".to_owned(), Role::Muted)];
        for (idx, (text, role)) in pills.into_iter().enumerate() {
            if idx > 0 {
                status_spans.push((" · ".to_owned(), Role::Muted));
            }
            status_spans.push((text, role));
        }
        let item = rows.add(
            concat_spans(&status_spans),
            Role::Muted,
            status_identity,
            None,
            None,
        );
        item.spans = status_spans;
        item.click_action = Some(action);
    }
}

#[derive(Clone, Copy, Default)]
enum Role {
    #[default]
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
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Action {
    kind: &'static str,
    id: Option<String>,
    key: Option<String>,
}
impl Action {
    fn new(kind: &'static str) -> Self { Self { kind, id: None, key: None } }
    fn id(kind: &'static str, id: &str) -> Self { Self { kind, id: Some(id.to_owned()), key: None } }
    fn key(kind: &'static str, key: &str) -> Self { Self { kind, id: None, key: Some(key.to_owned()) } }
    fn json(self) -> Value {
        let mut value = json!({ "type": self.kind });
        if let Some(id) = self.id { value["id"] = Value::String(id); }
        if let Some(key) = self.key { value["key"] = Value::String(key); }
        value
    }
}

struct Item {
    text: String,
    role: Role,
    spans: Vec<(String, Role)>,
    identity: String,
    action: Option<Action>,
    click_action: Option<Action>,
    group: Option<&'static str>,
    detail: Option<String>,
    detail_role: Role,
    detail_spans: Vec<(String, Role)>,
    selected: bool,
}
impl Item {
    fn click_action(&self) -> Option<&Action> {
        self.action.as_ref().or(self.click_action.as_ref())
    }
}
#[derive(Default)]
struct Rows(Vec<Item>);
impl Rows {
    fn add(&mut self, text: impl Into<String>, role: Role, identity: impl Into<String>, action: Option<Action>, detail: Option<String>) -> &mut Item {
        self.0.push(Item { text: text.into(), role, spans: Vec::new(), identity: identity.into(), action,
            click_action: None, group: None, detail, detail_role: Role::Muted, detail_spans: Vec::new(), selected: false });
        self.0.last_mut().unwrap()
    }
    fn plain(&mut self, text: impl Into<String>, role: Role, identity: impl Into<String>) -> &mut Item {
        self.add(text, role, identity, None, None)
    }
    fn wrapped(&mut self, value: &str, width: usize, role: Role, identity: &str) {
        for (i, line) in wrap(value, width).into_iter().enumerate() {
            self.plain(line, role, format!("{identity}:{i}"));
        }
    }
    fn wrapped_clickable(&mut self, value: &str, width: usize, role: Role, identity: &str, click: Action) {
        for (i, line) in wrap(value, width).into_iter().enumerate() {
            self.plain(line, role, format!("{identity}:{i}")).click_action = Some(click.clone());
        }
    }
    fn group(&mut self, id: &'static str, label: &str, count: Option<usize>, collapsed: &HashSet<String>) -> bool {
        if !self.0.is_empty() { self.plain("", Role::Text, format!("gap:{id}")); }
        self.add(label, Role::Heading, format!("group:{id}"), Some(Action::id("toggle", id)), count.map(|n| n.to_string())).group = Some(id);
        !collapsed.contains(id)
    }
}

struct PendingScript {
    id: String,
    label: String,
    command: Option<Value>,
    cwd: Option<Value>,
    source: Option<Value>,
    interactive: bool,
    offset: usize,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum InputKind { RunScript, Commit }
struct Press {
    action: Action,
    identity: String,
    x: u16,
    y: u16,
}

/// UI-only state. The observer remains the sole owner of processes and workspace state.
pub struct Panel {
    settings: bool,
    snapshot: Value,
    rows: Vec<Item>,
    dirty: bool,
    area: Rect,
    width: usize,
    height: usize,
    available: usize,
    offset: usize,
    notice: String,
    notice_error: bool,
    remote_notice: Option<String>,
    remote_error: Option<bool>,
    input: Input,
    input_kind: Option<InputKind>,
    pending_script: Option<PendingScript>,
    collapsed: HashSet<String>,
    applied_default_expanded: Option<Vec<String>>,
    open_menu: bool,
    available_editors: Vec<(String, String)>,
    native_ui_supported: bool,
    native_ui_reason: String,
    keyboard: bool,
    focus: Option<Action>,
    press: Option<Press>,
    curation_pending: bool,
    curation_before: Option<Value>,
    pending_copy: Option<String>,
}

impl Panel {
    pub fn new() -> Self {
        Self { settings: false,
            snapshot: Value::Null, rows: Vec::new(), dirty: true, area: Rect::new(0, 0, 80, 24),
            width: 79, height: 24, available: 23, offset: 0, notice: String::new(), notice_error: false,
            remote_notice: None, remote_error: None, input: Input::default(), input_kind: None,
            pending_script: None, collapsed: HashSet::from(["history".to_owned()]), applied_default_expanded: None, open_menu: false, available_editors: Vec::new(), native_ui_supported: true, native_ui_reason: String::new(), keyboard: false, focus: None,
            press: None, curation_pending: false, curation_before: None, pending_copy: None }
    }

    pub fn take_copy(&mut self) -> Option<String> {
        self.pending_copy.take()
    }

    fn copy_text(&mut self, text: String, is_error: bool) {
        if text.is_empty() { return; }
        self.pending_copy = Some(text);
        self.notice = if is_error { "Copied error to clipboard" } else { "Copied to clipboard" }.to_owned();
        self.notice_error = false;
    }

    fn focused_copy_text(&self) -> Option<String> {
        let project = property(&self.snapshot, "project");
        let main = property(&self.snapshot, "main");
        let cwd = field(project, "cwd", &field(main, "cwd", "", 4096), 4096);
        let action = self.focus.as_ref()?;
        match action.kind {
            "open-pr" => {
                let prs = project_prs(project);
                let pr = match action.id.as_deref() {
                    Some(key) => prs.iter().copied().find(|p| p["key"].as_str() == Some(key)).or_else(|| prs.first().copied()),
                    None => prs.first().copied(),
                }?;
                let url = field(pr, "url", "", 2048);
                if !url.is_empty() { return Some(url); }
                let title = field(pr, "title", "", 512);
                (!title.is_empty()).then_some(title)
            }
            "open-agent-task" => {
                let id = action.id.as_deref()?;
                let item = project_subagent(&self.snapshot, id)
                    .or_else(|| records(property(project, "agentTasks")).find(|t| t["id"].as_str() == Some(id)))?;
                let label = field(item, "label", id, 256);
                let cmd = field(item, "command", "", 2048);
                let activity = field(item, "activity", "", 512);
                if !cmd.is_empty() { Some(format!("{label}\n{cmd}")) }
                else if !activity.is_empty() { Some(format!("{label}: {activity}")) }
                else { Some(label) }
            }
            "run-script" | "open-task" => {
                let id = action.id.as_deref()?;
                let entry = script(&self.snapshot, id)?;
                let cmd = field(entry, "command", "", 4096);
                (!cmd.is_empty()).then_some(cmd)
            }
            "open-url" => {
                let id = action.id.as_deref()?;
                let server = records(property(project, "servers")).find(|s| s["id"].as_str() == Some(id))?;
                let url = field(server, "url", "", 2048);
                (!url.is_empty()).then_some(url)
            }
            "show-commit" => action.id.as_deref().filter(|id| !id.is_empty()).map(str::to_owned),
            "diff" | "commit" => {
                let branch = field(project, "branch", "", 256);
                if !branch.is_empty() { Some(branch) } else if !cwd.is_empty() { Some(cwd) } else { None }
            }
            "open-editor" | "toggle-open-menu" => (!cwd.is_empty()).then_some(cwd),
            _ => (!cwd.is_empty()).then_some(cwd),
        }
    }

    pub fn settings() -> Self {
        let available_editors = std::env::var("REX_SIDEBAR_EDITORS").ok()
            .and_then(|raw| serde_json::from_str::<Value>(&raw).ok())
            .map(|value| records(&value)
                .filter_map(|item| Some((item["id"].as_str()?.to_owned(), item["label"].as_str()?.to_owned())))
                .collect())
            .unwrap_or_default();
        let native_ui_supported = std::env::var("REX_SIDEBAR_NATIVE_UI_SUPPORTED")
            .ok()
            .map_or(true, |v| v != "0" && !v.eq_ignore_ascii_case("false"));
        let native_ui_reason = std::env::var("REX_SIDEBAR_NATIVE_UI_REASON")
            .ok()
            .map(|v| clean(&v, true))
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "Requires Rex 1.1+".to_owned());
        Self { settings: true, keyboard: true, available_editors, native_ui_supported, native_ui_reason, ..Self::new() }
    }

    #[cfg(test)]
    pub(crate) fn settings_with_editors(editors: Vec<(&str, &str)>) -> Self {
        let available_editors = editors.into_iter().map(|(id, label)| (id.to_owned(), label.to_owned())).collect();
        Self { settings: true, keyboard: true, available_editors, ..Self::new() }
    }

    pub fn receive(&mut self, snapshot: Value) {
        let notice = field(&snapshot, "notice", "", 1000);
        let error = snapshot.get("noticeError") == Some(&Value::Bool(true));
        let curation = property(&snapshot, "scriptCuration");
        let changed = self.remote_notice.as_ref() != Some(&notice) || self.remote_error != Some(error);
        let phase = curation.get("phase").and_then(Value::as_str);
        if self.curation_pending && ((matches!(phase, Some("done" | "error")) && curation.get("id") != self.curation_before.as_ref()) || (error && changed)) {
            self.curation_pending = false;
        }
        if changed {
            if !notice.is_empty() || self.input_kind.is_none() {
                self.notice.clone_from(&notice);
                self.notice_error = error;
            }
            self.remote_notice = Some(notice);
            self.remote_error = Some(error);
        }
        if let Some(arr) = property(&snapshot, "project")["defaultExpanded"].as_array() {
            let mut next: Vec<String> = arr.iter().filter_map(Value::as_str).map(str::to_owned).collect();
            next.sort();
            if self.applied_default_expanded.as_ref() != Some(&next) {
                let expanded_set: HashSet<&str> = next.iter().map(String::as_str).collect();
                for (pref_key, group_key) in [
                    ("pr", "prs"), ("history", "history"), ("agents", "agents"),
                    ("scripts", "scripts"), ("servers", "servers"), ("views", "views"),
                ] {
                    if expanded_set.contains(pref_key) {
                        self.collapsed.remove(group_key);
                    } else {
                        self.collapsed.insert(group_key.to_owned());
                    }
                }
                self.applied_default_expanded = Some(next);
            }
        }
        self.snapshot = snapshot;
        self.dirty = true;
        // Keep a held click only while its identity remains at the same screen row.
    }

    pub fn report(&mut self, message: &str, error: bool) {
        self.notice = clean(message, true);
        self.notice_error = error;
        if error && self.curation_pending {
            self.curation_pending = false;
            self.dirty = true;
        }
    }

    fn editor_label(id: &str) -> String {
        let known = match id {
            "auto" => "Automatic",
            "cursor" => "Cursor",
            "code" => "VS Code",
            "code-insiders" => "VS Code Insiders",
            "antigravity" => "Antigravity",
            "grok-build" => "Grok Build",
            "zed" => "Zed",
            "windsurf" => "Windsurf",
            "trae" => "Trae",
            "kiro" => "Kiro",
            "xcode" => "Xcode",
            "sublime" => "Sublime Text",
            "nova" => "Nova",
            "fleet" => "Fleet",
            "coteditor" => "CotEditor",
            "webstorm" => "WebStorm",
            "idea" => "IntelliJ IDEA",
            "pycharm" => "PyCharm",
            "goland" => "GoLand",
            "rustrover" => "RustRover",
            "clion" => "CLion",
            "rider" => "Rider",
            "android-studio" => "Android Studio",
            "finder" => "Finder",
            "iterm" => "iTerm",
            "warp" => "Warp",
            "terminal-app" => "Terminal.app",
            _ => "",
        };
        if !known.is_empty() {
            return known.to_owned();
        }
        if let Some(rest) = id.strip_prefix("app:") {
            let trimmed = rest.trim();
            return clean(trimmed.strip_suffix(".app").unwrap_or(trimmed), true);
        }
        if let Some(rest) = id.strip_prefix("cmd:") {
            let trimmed = rest.trim();
            let base = trimmed.rsplit('/').next().unwrap_or(trimmed);
            return clean(base, true);
        }
        String::new()
    }

    fn settings_rows(&self) -> Vec<Item> {
        let mut rows = Rows::default();
        rows.plain("▌ Sidebar settings", Role::Project, "settings");
        let mut editor_choices: Vec<(String, String)> = vec![("auto".to_owned(), "Automatic".to_owned())];
        if self.available_editors.is_empty() {
            for &(id, label) in &[("cursor", "Cursor"), ("code", "VS Code"), ("zed", "Zed")] {
                editor_choices.push((id.to_owned(), label.to_owned()));
            }
        } else {
            for (id, label) in &self.available_editors {
                if !editor_choices.iter().any(|(existing, _)| existing == id) {
                    editor_choices.push((id.clone(), label.clone()));
                }
            }
        }
        if let Some(current) = self.snapshot["editor"].as_str().filter(|id| !id.is_empty()) {
            if !editor_choices.iter().any(|(existing, _)| existing == current) {
                let known = Self::editor_label(current);
                let label = if known.is_empty() { clean(current, true) } else { known };
                editor_choices.push((current.to_owned(), label));
            }
        }
        let auto_choices: Vec<(String, String)> = [
            ("claude", "Claude Code"), ("codex", "Codex"), ("opencode", "OpenCode"), ("pi", "Pi"),
            ("omp", "oh-my-pi"), ("agy", "Antigravity"),
        ].into_iter().map(|(id, label)| (id.to_owned(), label.to_owned())).collect();
        let entry_choices: Vec<(String, String)> = [
            ("editor", "Open in editor"), ("terminal", "Terminal"), ("changes", "Changes"),
            ("commit", "Commit staged"), ("history", "History"), ("pr", "Pull request"), ("subagents", "Subagents"),
            ("scripts", "Scripts"), ("servers", "Servers"), ("tasks", "Running tasks"),
        ].into_iter().map(|(id, label)| (id.to_owned(), label.to_owned())).collect();
        for (section, heading, action, choices) in [
            ("autoShow", "Show automatically", "toggle-auto", auto_choices.as_slice()),
            ("editor", "Default editor", "set-editor", editor_choices.as_slice()),
            ("entries", "Sidebar entries", "toggle-entry", entry_choices.as_slice()),
        ] {
            rows.plain("", Role::Text, format!("gap:{section}"));
            let value = &self.snapshot[section];
            let summary = if section == "editor" {
                let current_id = value.as_str().unwrap_or("auto");
                choices.iter().find(|(id, _)| id == current_id)
                    .map(|(_, label)| label.clone())
                    .unwrap_or_else(|| clean(current_id, true))
            } else {
                let count = choices.iter().filter(|(id, _)| value.as_array().is_some_and(|vals| vals.iter().any(|v| v == id.as_str()))).count();
                format!("{count}/{}", choices.len())
            };
            let hdr = rows.add(heading, Role::Heading, section, None, Some(summary));
            hdr.detail_role = Role::Accent;
            for (id, label) in choices {
                let checked = value.as_array().map_or_else(|| value == id.as_str(), |values| values.iter().any(|v| v == id.as_str()));
                let marker = if section == "editor" { if checked { "●" } else { "○" } }
                    else if checked { "☑" } else { "☐" };
                let role = if checked { Role::Accent } else { Role::Text };
                rows.add(format!("{marker} {label}"), role, format!("{section}:{id}"),
                    Some(Action::id(action, id)), None);
            }
        }
        rows.plain("", Role::Text, "gap:historyLimit");
        let selected = self.snapshot.get("historyLimit").and_then(Value::as_str).unwrap_or("30");
        let hdr = rows.add("History length", Role::Heading, "historyLimit", None, Some(format!("{selected} commits")));
        hdr.detail_role = Role::Accent;
        for id in ["15", "30", "60", "100"] {
            let checked = selected == id;
            let marker = if checked { "●" } else { "○" };
            rows.add(format!("{marker} {id} commits"), if checked { Role::Accent } else { Role::Text }, format!("historyLimit:{id}"),
                Some(Action::id("set-history-limit", id)), None);
        }
        rows.plain("", Role::Text, "gap:uiMode");
        let raw_ui_mode = self.snapshot.get("uiMode").and_then(Value::as_str).unwrap_or("native");
        let ui_mode = if self.native_ui_supported { raw_ui_mode } else { "tui" };
        let ui_summary = if ui_mode == "tui" { "Custom TUI" } else { "Rex native UI" };
        let hdr = rows.add("Sidebar UI mode", Role::Heading, "uiMode", None, Some(ui_summary.to_owned()));
        hdr.detail_role = Role::Accent;
        if self.native_ui_supported {
            let checked = ui_mode == "native";
            let marker = if checked { "●" } else { "○" };
            rows.add(format!("{marker} Rex native UI (recommended, no click)"), if checked { Role::Accent } else { Role::Text }, "uiMode:native",
                Some(Action::id("set-ui-mode", "native")), None);
        } else {
            let item = rows.add("  ○ Rex native UI (unsupported)", Role::Muted, "uiMode:native", None, Some("Rex 1.1+".to_owned()));
            item.detail_role = Role::Muted;
            rows.plain(format!("    {}", self.native_ui_reason), Role::Muted, "uiMode:native:reason");
        }
        let tui_checked = ui_mode == "tui";
        let tui_marker = if tui_checked { "●" } else { "○" };
        rows.add(format!("{tui_marker} Custom TUI (mouse click)"), if tui_checked { Role::Accent } else { Role::Text }, "uiMode:tui",
            Some(Action::id("set-ui-mode", "tui")), None);
        rows.plain("", Role::Text, "gap:defaultExpanded");
        let expanded_val = &self.snapshot["defaultExpanded"];
        let default_expanded_fallback = ["pr", "agents", "scripts", "servers", "views"];
        let exp_choices = [
            ("pr", "Pull requests"),
            ("history", "History"),
            ("agents", "Subagents"),
            ("scripts", "Scripts"),
            ("servers", "Servers"),
            ("views", "Views"),
        ];
        let exp_count = exp_choices.iter().filter(|(id, _)| expanded_val.as_array().map_or_else(
            || default_expanded_fallback.contains(id),
            |values| values.iter().any(|v| v == *id),
        )).count();
        let hdr = rows.add("Default expanded", Role::Heading, "defaultExpanded", None, Some(format!("{exp_count}/{}", exp_choices.len())));
        hdr.detail_role = Role::Accent;
        for (id, label) in exp_choices {
            let checked = expanded_val.as_array().map_or_else(
                || default_expanded_fallback.contains(&id),
                |values| values.iter().any(|v| v == id),
            );
            let marker = if checked { "☑" } else { "☐" };
            rows.add(format!("{marker} {label}"), if checked { Role::Accent } else { Role::Text }, format!("defaultExpanded:{id}"),
                Some(Action::id("toggle-expanded", id)), None);
        }
        rows.plain("", Role::Text, "gap:pullRequests");
        let show_merged = self.snapshot.get("showMergedPrs").and_then(Value::as_bool).unwrap_or(false);
        let hdr = rows.add("Pull requests", Role::Heading, "pullRequests", None, Some(if show_merged { "Show merged".to_owned() } else { "Open only".to_owned() }));
        hdr.detail_role = Role::Accent;
        let merged_marker = if show_merged { "☑" } else { "☐" };
        rows.add(format!("{merged_marker} Show merged PRs"), if show_merged { Role::Accent } else { Role::Text }, "pullRequests:showMergedPrs",
            Some(Action::id("toggle-show-merged-prs", "showMergedPrs")), None);
        rows.0
    }

    fn project_rows(&self) -> Vec<Item> {
        if self.settings { return self.settings_rows(); }
        let s = &self.snapshot;
        let project = property(s, "project");
        let main = property(s, "main");
        let show = |id| project["entries"].as_array().map_or(true, |entries| entries.iter().any(|entry| entry == id));
        let mut rows = Rows::default();
        if self.input_kind == Some(InputKind::RunScript) {
            if let Some(pending) = &self.pending_script {
                rows.plain(&pending.label, Role::Heading, "run:title");
                let current = script(s, &pending.id).unwrap_or(&NULL);
                if truthy(property(current, "state")) {
                    let mut state = field(current, "state", "", 256);
                    if truthy(property(current, "pid")) { state.push_str(&format!(" · PID {}", scalar(property(current, "pid")))); }
                    rows.plain(state, if current["state"] == "failed" { Role::Error } else { Role::Muted }, "run:state");
                }
                if pending.interactive {
                    rows.plain("Mode  interactive pane", Role::Accent, "run:mode");
                }
                for (name, raw) in [("cwd", &pending.cwd), ("source", &pending.source), ("command", &pending.command)] {
                    if let Some(value) = raw.as_ref().and_then(Value::as_str).filter(|v| !v.is_empty()) {
                        let end = value.char_indices().nth(1_048_576).map_or(value.len(), |(i, _)| i);
                        let value = clean(&value[..end], true);
                        rows.plain("", Role::Text, format!("run:gap:{name}"));
                        rows.wrapped(&value, self.width, if name == "command" { Role::Text } else { Role::Muted }, &format!("run:{name}"));
                    }
                }
                if truthy(property(current, "logFile")) {
                    rows.plain("", Role::Text, "run:gap:log");
                    rows.wrapped(&field(current, "logFile", "", 4096), self.width, Role::Muted, "run:log");
                }
                return rows.0;
            }
        }
        if !s.as_object().is_some_and(|s| !s.is_empty()) {
            rows.plain("Connecting to workspace…", Role::Muted, "connecting");
            return rows.0;
        }
        let cwd = field(project, "cwd", &field(main, "cwd", "", 4096), 4096);
        let cwd = cwd.trim_end_matches('/');
        let cwd_name = cwd.rsplit('/').next().filter(|s| !s.is_empty()).unwrap_or("/");
        rows.plain(format!("▌ {cwd_name}"), Role::Project, "project");
        let git = project["git"] == true;
        if git {
            let branch = field(project, "branch", &field(project, "head", "No commits", 256), 256);
            let branch_spans = vec![("  ⎇ ".to_owned(), Role::Muted), (branch, Role::Text)];
            let item = rows.add(concat_spans(&branch_spans), Role::Text, "branch", None, None);
            item.spans = branch_spans;
        }
        let editor = property(project, "editor");
        let editors: Vec<&Value> = records(property(project, "editors"))
            .filter(|e| e["id"].is_string() && e["available"] == true).collect();
        let has_picker = editors.len() > 1 || (editor["available"] != true && !editors.is_empty());
        let menu_open = self.open_menu && has_picker;
        let chevron = has_picker.then(|| if menu_open { "▴".to_owned() } else { "▾".to_owned() });
        if show("editor") {
            if editor["available"] == true {
                let action = editor["id"].as_str().map_or_else(|| Action::new("open-editor"), |id| Action::id("open-editor", id));
                let item = rows.add(format!("Open in {}", field(editor, "label", "editor", 256)), Role::Accent, "editor", Some(action), chevron);
                item.detail_role = Role::Muted;
            } else if editor["available"] == false {
                if has_picker {
                    let item = rows.add(format!("{} unavailable", field(editor, "label", "Editor", 256)), Role::Muted, "editor", Some(Action::new("toggle-open-menu")), chevron);
                    item.detail_role = Role::Muted;
                } else {
                    rows.plain(format!("  {} unavailable", field(editor, "label", "Editor", 256)), Role::Muted, "editor");
                }
            } else if has_picker {
                let item = rows.add("Open with", Role::Accent, "editor", Some(Action::new("toggle-open-menu")), chevron);
                item.detail_role = Role::Muted;
            }
            if menu_open {
                let current_id = editor["id"].as_str();
                for entry in &editors {
                    let id = entry["id"].as_str().unwrap();
                    let label = field(entry, "label", id, 256);
                    let selected = current_id == Some(id);
                    let marker = if selected { "● " } else { "  " };
                    let tag = match entry["category"].as_str() {
                        Some("files") => Some("files".to_owned()),
                        Some("terminal") => Some("terminal".to_owned()),
                        Some("editor") => Some("IDE".to_owned()),
                        _ => None,
                    };
                    let item = rows.add(
                        format!("  {marker}{label}"),
                        if selected { Role::Accent } else { Role::Text },
                        format!("open-choice:{id}"),
                        Some(Action::id("open-editor-choice", id)),
                        tag,
                    );
                    item.detail_role = Role::Muted;
                }
            }
        }
        if show("terminal") {
            rows.add("Terminal", Role::Accent, "terminal", Some(Action::new("open-terminal")), None);
        }
        let prs = project_prs(project);
        let has_pr = show("pr") && !prs.is_empty();
        let commits: Vec<&Value> = records(property(project, "history"))
            .filter(|commit| commit.get("id").and_then(Value::as_str).is_some_and(commit_id))
            .collect();
        let show_history = show("history") && !commits.is_empty();
        let has_local_git = git && (show("changes") || show("commit") || show_history);
        if has_pr || has_local_git {
            rows.plain(format!("  {}", "─".repeat(self.width.saturating_sub(2))), Role::Muted, "gap:git");
            if has_pr {
                if prs.len() == 1 {
                    rows.plain("  Pull request", Role::Heading, "pr:heading");
                    let pr = prs[0];
                    let repo = field(pr, "repo", "", 128);
                    let prefix = if !repo.is_empty() && repo != cwd_name { repo.as_str() } else { "PR" };
                    add_pr_rows(
                        &mut rows,
                        pr,
                        prefix,
                        "pr".to_owned(),
                        "pr:title".to_owned(),
                        "pr:status".to_owned(),
                        self.width,
                    );
                } else if rows.group("prs", "Pull requests", Some(prs.len()), &self.collapsed) {
                    for (idx, pr) in prs.iter().enumerate() {
                        let id_part = pr["key"]
                            .as_str()
                            .filter(|s| !s.is_empty())
                            .map_or_else(|| idx.to_string(), str::to_owned);
                        let repo = field(pr, "repo", "", 128);
                        let prefix = if !repo.is_empty() { repo.as_str() } else { "PR" };
                        add_pr_rows(
                            &mut rows,
                            pr,
                            prefix,
                            format!("pr:{id_part}"),
                            format!("pr:{id_part}:title"),
                            format!("pr:{id_part}:status"),
                            self.width,
                        );
                    }
                }
            }
            if has_local_git {
                let changes = property(project, "changes");
                let files = match property(changes, "files") {
                    Value::Number(n) => n.as_f64().unwrap_or(0.0),
                    Value::String(s) => s.trim().parse::<f64>().unwrap_or(0.0),
                    _ => 0.0,
                };
                let files = if files.is_finite() { files } else { 0.0 };
                let added_str = scalar(property(changes, "added"));
                let removed_str = scalar(property(changes, "removed"));
                let incomplete = truthy(property(changes, "incomplete"));
                let empty_tree = changes["headExists"] == false;
                let (summary, summary_spans) = if incomplete {
                    ("Changes".to_owned(), Vec::new())
                } else if empty_tree {
                    let spans = vec![("Changes".to_owned(), Role::Text), (" · empty tree".to_owned(), Role::Muted)];
                    (concat_spans(&spans), spans)
                } else {
                    let suffix = format!(" · {files} {}", if files == 1.0 { "file" } else { "files" });
                    let spans = vec![("Changes".to_owned(), Role::Text), (suffix, Role::Muted)];
                    (concat_spans(&spans), spans)
                };
                let (detail, detail_spans) = if incomplete {
                    ("incomplete".to_owned(), Vec::new())
                } else {
                    let d_spans = vec![
                        (format!("+{added_str}"), Role::Good),
                        (" ".to_owned(), Role::Muted),
                        (format!("-{removed_str}"), Role::Error),
                    ];
                    (concat_spans(&d_spans), d_spans)
                };
                if show("changes") {
                    let item = rows.add(summary, Role::Text, "changes", Some(Action::new("diff")), Some(detail));
                    item.spans = summary_spans;
                    item.detail_spans = detail_spans;
                }
                if show("commit") {
                    let staged_count = changes["staged"].as_u64().unwrap_or(0);
                    let detail = if staged_count > 0 {
                        Some(format!("{staged_count} staged"))
                    } else {
                        changes.get("staged").map(scalar)
                    };
                    let item = rows.add(
                        "Commit staged",
                        if staged_count > 0 { Role::Accent } else { Role::Muted },
                        "commit",
                        Some(Action::new("commit")),
                        detail,
                    );
                    item.detail_role = if staged_count > 0 { Role::Good } else { Role::Muted };
                }
                if show_history && rows.group("history", "History", Some(commits.len()), &self.collapsed) {
                    for commit in &commits {
                        let id = commit["id"].as_str().unwrap();
                        let subject = field(commit, "subject", id, 160);
                        let short = field(commit, "short", &id[..7], 16);
                        rows.add(format!("  {subject}"), Role::Text, format!("history:{id}"),
                            Some(Action::id("show-commit", id)), Some(short));
                    }
                }
            }
        }
        let omp_agents: Vec<&Value> = records(property(s, "agents")).filter(|a| a["key"].is_string()).collect();
        let mut seen_subagents: HashSet<&str> = HashSet::new();
        let mut project_subagents: Vec<&Value> = Vec::new();
        for sub in records(property(project, "subagents"))
            .chain(records(property(project, "agentTasks")).filter(|t| t["kind"] == "subagent"))
        {
            if let Some(id) = sub["id"].as_str() {
                if seen_subagents.insert(id) {
                    project_subagents.push(sub);
                }
            }
        }
        let subagent_total = omp_agents.len() + project_subagents.len();
        if show("subagents") && subagent_total > 0 && rows.group("agents", "Subagents", Some(subagent_total), &self.collapsed) {
            for agent in omp_agents {
                let key = agent["key"].as_str().unwrap();
                let status = field(agent, "status", "unknown", 64);
                let (detail, detail_role) = match status.as_str() {
                    "working" => ("running", Role::Warn),
                    "idle" | "completed" | "done" => ("done", Role::Good),
                    "failed" | "error" => (status.as_str(), Role::Error),
                    "awaiting_input" => ("waiting", Role::Warn),
                    _ => (status.as_str(), Role::Muted),
                };
                let selected = s["selected"].as_str() == Some(key);
                let role = if selected { Role::Accent } else if matches!(status.as_str(), "failed" | "error") { Role::Error } else { Role::Text };
                let item = rows.add(field(agent, "name", &field(agent, "id", key, 256), 256), role, format!("agent:{key}"), Some(Action::key("select", key)), Some(detail.to_owned()));
                item.selected = selected;
                item.detail_role = detail_role;
            }
            for sub in project_subagents {
                let id = sub["id"].as_str().unwrap();
                let state = field(sub, "state", "running", 32);
                let steps_total = sub["stepsTotal"].as_u64().unwrap_or(0);
                let steps_done = sub["stepsDone"].as_u64().unwrap_or(0);
                let (detail, detail_role) = match state.as_str() {
                    "running" | "working" => {
                        if steps_total > 0 {
                            (format!("{steps_done}/{steps_total}"), Role::Warn)
                        } else {
                            let label = sub.get("detail").and_then(Value::as_str).filter(|d| !d.is_empty() && *d != "agent")
                                .or_else(|| sub.get("elapsed").and_then(Value::as_str).filter(|e| !e.is_empty()))
                                .unwrap_or("running");
                            (clean(label, true), Role::Warn)
                        }
                    }
                    "done" | "completed" | "idle" => ("done".to_owned(), Role::Good),
                    "failed" | "error" => ("failed".to_owned(), Role::Error),
                    "stopped" => ("stopped".to_owned(), Role::Muted),
                    other => (other.to_owned(), Role::Muted),
                };
                let (glyph, glyph_role, role) = match state.as_str() {
                    "running" | "working" => ("● ", Role::Warn, Role::Text),
                    "done" | "completed" | "idle" => ("✓ ", Role::Good, Role::Text),
                    "failed" | "error" => ("✗ ", Role::Error, Role::Error),
                    "stopped" => ("○ ", Role::Muted, Role::Muted),
                    _ => ("○ ", Role::Muted, Role::Text),
                };
                let sub_spans = vec![
                    (glyph.to_owned(), glyph_role),
                    (field(sub, "label", id, 256), role),
                ];
                let item = rows.add(
                    concat_spans(&sub_spans),
                    role,
                    format!("subagent:{id}"),
                    Some(Action::id("open-agent-task", id)),
                    Some(detail),
                );
                item.spans = sub_spans;
                item.detail_role = detail_role;
            }
        }
        let explicit_tasks = project.get("tasks").filter(|v| !v.is_null());
        let tasks: Vec<&Value> = records(explicit_tasks.unwrap_or_else(|| property(project, "scripts")))
            .filter(|t| t["id"].is_string() && (explicit_tasks.is_some() || t["state"] == "running")).collect();
        let script_panes: Vec<&Value> = records(property(s, "scriptPanes"))
            .filter(|p| p["id"].is_string() && p["blockId"].is_string()).collect();
        let agent_tasks: Vec<&Value> = records(property(project, "agentTasks"))
            .filter(|t| t["id"].is_string() && t["kind"] != "subagent").collect();
        let task_ids: HashSet<&str> = tasks.iter().chain(script_panes.iter())
            .filter_map(|t| t["id"].as_str()).collect();
        let is_script = |v: &&Value| v["id"].as_str().is_some_and(|id| !task_ids.contains(id));
        let script_count = records(property(project, "scripts")).filter(is_script).count();
        if show("scripts") && rows.group("scripts", "Scripts", (script_count > 0).then_some(script_count), &self.collapsed) {
            for entry in records(property(project, "scripts")).filter(is_script) {
                let id = entry["id"].as_str().unwrap();
                let detail = if truthy(property(entry, "state")) {
                    Some(field(entry, "state", "", 256))
                } else if entry["interactive"] == true {
                    Some("tty".to_owned())
                } else {
                    None
                };
                rows.add(format!("Run {}", field(entry, "label", id, 256)), if entry["state"] == "failed" { Role::Error } else { Role::Text }, format!("script:{id}"), Some(Action::id("run-script", id)), detail);
            }
            let curation = property(s, "scriptCuration");
            if s["capabilities"]["scriptCuration"] == true {
                if self.curation_pending || matches!(curation["phase"].as_str(), Some("queued" | "running")) {
                    rows.plain("Selecting scripts…", Role::Muted, "curate-scripts");
                } else {
                    rows.add("Add script", Role::Accent, "curate-scripts", Some(Action::new("curate-scripts")), None);
                }
            } else {
                rows.add("Add script", Role::Accent, "draft-scripts", Some(Action::new("draft-scripts")), None);
            }
            if curation["phase"] == "error" {
                if let Some(error) = curation["error"].as_str() {
                    rows.wrapped_clickable(&clean(error, true), self.width, Role::Error, "curation-error", Action::new("copy-curation-error"));
                }
            }
        }
        let server_count = records(property(project, "servers")).filter(|s| s["id"].is_string()).count();
        if show("servers") && server_count > 0 && rows.group("servers", "Servers", Some(server_count), &self.collapsed) {
            for server in records(property(project, "servers")) {
                let Some(id) = server["id"].as_str() else { continue; };
                rows.add(field(server, "label", &field(server, "url", id, 256), 256), Role::Accent, format!("server:{id}"), Some(Action::id("open-url", id)), truthy(property(server, "port")).then(|| format!(":{}", scalar(property(server, "port")))));
            }
        }
        let companion_count = records(property(s, "companions")).filter(|c| c["id"].is_string()).count();
        if show("servers") && companion_count > 0 && rows.group("views", "Views", Some(companion_count), &self.collapsed) {
            for companion in records(property(s, "companions")) {
                let Some(id) = companion["id"].as_str() else { continue; };
                let detail = companion.get("detail").and_then(Value::as_str).map(|d| clean(d, true));
                rows.add(field(companion, "label", id, 256), Role::Accent, format!("companion:{id}"), Some(Action::id("focus-companion", id)), detail);
            }
        }
        if show("subagents") {
            if let Some(diagnostics) = s["diagnostics"].as_array().filter(|d| !d.is_empty()) {
                rows.add("Unlinked agents", Role::Error, "diagnostics", Some(Action::new("diagnostics")), Some(diagnostics.len().to_string()));
            }
        }
        if let Some(error) = project["error"].as_str().filter(|e| !e.is_empty()) {
            rows.plain("", Role::Text, "gap:error");
            for (i, line) in wrap(&format!("! {}", clean(error, true)), self.width.saturating_sub(2)).into_iter().enumerate() {
                rows.plain(format!("  {line}"), Role::Error, format!("error:{i}")).click_action = Some(Action::new("copy-project-error"));
            }
        }
        let running_total = tasks.len() + script_panes.len() + agent_tasks.len();
        if show("tasks") && running_total > 0 {
            let gap = self.available.saturating_sub(rows.0.len() + running_total + 1).max(1);
            for i in 0..gap { rows.plain("", Role::Text, format!("gap:running:{i}")); }
            rows.plain(format!("Running · {running_total}"), Role::Heading, "running");
            for task in tasks {
                let id = task["id"].as_str().unwrap();
                let spans = vec![("● ".to_owned(), Role::Good), (field(task, "label", id, 256), Role::Text)];
                let item = rows.add(concat_spans(&spans), Role::Text, format!("task:{id}"), Some(Action::id("open-task", id)), None);
                item.spans = spans;
            }
            for pane in script_panes {
                let id = pane["id"].as_str().unwrap();
                let spans = vec![("● ".to_owned(), Role::Good), (field(pane, "label", id, 256), Role::Text)];
                let item = rows.add(concat_spans(&spans), Role::Text, format!("script-pane:{id}"), Some(Action::id("open-script-pane", id)), Some("pane".to_owned()));
                item.spans = spans;
            }
            for task in agent_tasks {
                let id = task["id"].as_str().unwrap();
                let detail = task.get("detail").and_then(Value::as_str).filter(|d| !d.is_empty()).map(|d| clean(d, true))
                    .or_else(|| task.get("elapsed").and_then(Value::as_str).filter(|e| !e.is_empty()).map(|e| clean(e, true)))
                    .or_else(|| truthy(property(task, "pid")).then(|| format!("pid {}", scalar(property(task, "pid")))));
                let spans = vec![("● ".to_owned(), Role::Warn), (field(task, "label", id, 256), Role::Text)];
                let item = rows.add(concat_spans(&spans), Role::Text, format!("agent-task:{id}"), Some(Action::id("open-agent-task", id)), detail);
                item.spans = spans;
                item.detail_role = Role::Warn;
            }
        }
        rows.0
    }

    fn has_open_picker(&self) -> bool {
        let project = property(&self.snapshot, "project");
        let editor = property(project, "editor");
        let count = records(property(project, "editors"))
            .filter(|e| e["id"].is_string() && e["available"] == true)
            .count();
        count > 1 || (editor["available"] != true && count > 0)
    }

    fn editor_chevron_hit(&self, item: &Item, local_x: usize) -> bool {
        item.identity == "editor"
            && item.detail.as_deref().is_some_and(|d| d == "▾" || d == "▴")
            && local_x >= self.width.saturating_sub(4)
            && local_x < self.width
    }

    fn footer_settings_slot(&self) -> Option<(&'static str, usize, usize)> {
        if self.settings || self.input_kind.is_some() || self.height == 0 { return None; }
        let label = if self.width >= 24 { ", Settings" } else if self.width >= 6 { "," } else { return None; };
        let label_width = UnicodeWidthStr::width(label);
        Some((label, self.width.saturating_sub(label_width), self.width))
    }

    fn layout(&mut self) {
        let input_rows = usize::from(self.input_kind.is_some() && self.height > 0);
        let footer_rows = usize::from(self.height > input_rows);
        let available = self.height.saturating_sub(input_rows + footer_rows);
        if self.available != available { self.available = available; self.dirty = true; }
        if self.dirty {
            let anchor = self.rows.get(self.offset).map(|r| r.identity.clone());
            let old_focus = self.rows.iter().position(|r| r.action.is_some() && r.action == self.focus).unwrap_or(0);
            let rows = self.project_rows();
            if let Some(index) = anchor.and_then(|id| rows.iter().position(|r| r.identity == id)) { self.offset = index; }
            if !rows.iter().any(|r| r.action.is_some() && r.action == self.focus) {
                self.focus = rows.iter().enumerate().filter(|(_, r)| r.action.is_some())
                    .min_by_key(|(i, _)| i.abs_diff(old_focus)).and_then(|(_, r)| r.action.clone());
            }
            self.rows = rows;
            self.dirty = false;
        }
        self.offset = self.offset.min(self.rows.len().saturating_sub(self.available));
        if let Some(press) = &self.press {
            let local_y = press.y.checked_sub(self.area.y).map(usize::from);
            let local_x = press.x.checked_sub(self.area.x).map(usize::from);
            let footer_hit = (press.identity == "footer:open-settings"
                && local_y == Some(self.available)
                && self.footer_settings_slot().is_some_and(|(_, start, end)| local_x.is_some_and(|x| x >= start && x < end)))
                || (press.identity == "footer:copy-notice"
                    && local_y == Some(self.available)
                    && local_x.is_some_and(|x| x < self.width)
                    && !self.notice.is_empty()
                    && !self.notice.starts_with("Copied "));
            let hit = local_y.filter(|y| *y < self.available).and_then(|y| self.rows.get(self.offset + y));
            let chevron_hit = press.identity == "editor:chevron"
                && hit.is_some_and(|r| local_x.is_some_and(|x| self.editor_chevron_hit(r, x)));
            if !footer_hit && !chevron_hit && !hit.is_some_and(|r| r.identity == press.identity && r.click_action() == Some(&press.action)) {
                self.press = None;
            }
        }
    }

    pub fn draw(&mut self, frame: &mut Frame<'_>) {
        let area = frame.area();
        let width = usize::from(area.width.saturating_sub(1));
        let height = usize::from(area.height);
        if width != self.width || height != self.height || area != self.area {
            self.area = area;
            self.width = width;
            self.height = height;
            self.dirty = true;
            self.press = None;
        }
        self.layout();
        if self.width == 0 || self.height == 0 { return; }
        let buffer = frame.buffer_mut();
        for (y, item) in self.rows.iter().skip(self.offset).take(self.available).enumerate() {
            let y = area.y + y as u16;
            let mut x = area.x;
            let focused = self.keyboard && item.action.is_some() && item.action == self.focus && self.input_kind.is_none();
            let held = self.press.as_ref().is_some_and(|p| p.y == y
                && ((p.identity == item.identity && item.click_action() == Some(&p.action))
                    || (p.identity == "editor:chevron" && item.identity == "editor")));
            let selected = focused || held;
            let role = if selected { Role::Selected } else { item.role };
            let mut room = self.width;
            if item.action.is_some() {
                let marker = if self.width <= 2 { "" } else if let Some(group) = item.group {
                    if self.collapsed.contains(group) { "▸ " } else { "▾ " }
                } else if focused { "› " } else if item.selected { "● " } else { "  " };
                buffer.set_stringn(x, y, marker, room, role.style());
                let marker_width = UnicodeWidthStr::width(marker);
                room = room.saturating_sub(marker_width);
                x += marker_width as u16;
            }
            let budget = (room / 2).min(room.saturating_sub(9));
            if let Some(detail) = item.detail.as_deref().filter(|d| !d.is_empty()) {
                let suffix_width = UnicodeWidthStr::width(detail);
                if suffix_width > 0 && suffix_width <= budget {
                    let label_budget = room - suffix_width - 1;
                    let label_width = if !selected && !item.spans.is_empty() {
                        draw_spans(buffer, x, y, label_budget, &item.spans)
                    } else {
                        let label = fit(&item.text, label_budget);
                        buffer.set_stringn(x, y, label.as_ref(), label_budget, role.style());
                        UnicodeWidthStr::width(label.as_ref())
                    };
                    // Inverse selection includes the spacer, not the unused final column.
                    for col in label_width..room - suffix_width {
                        buffer[(x + col as u16, y)].set_symbol(" ").set_style(role.style());
                    }
                    let detail_x = x + (room - suffix_width) as u16;
                    if !selected && !item.detail_spans.is_empty() {
                        draw_spans(buffer, detail_x, y, suffix_width, &item.detail_spans);
                    } else {
                        buffer.set_stringn(
                            detail_x,
                            y,
                            detail,
                            suffix_width,
                            if selected { role.style() } else { item.detail_role.style() },
                        );
                    }
                    continue;
                }
            }
            if !selected && !item.spans.is_empty() {
                draw_spans(buffer, x, y, room, &item.spans);
            } else {
                buffer.set_stringn(x, y, fit(&item.text, room).as_ref(), room, role.style());
            }
        }
        let input_rows = usize::from(self.input_kind.is_some() && self.height > 0);
        if self.height > input_rows {
            let footer_y = area.y + self.available as u16;
            let footer = self.footer();
            let footer = if self.notice_error && !footer.is_empty() { format!("! {footer}") } else { footer };
            if let Some((settings_label, start, end)) = self.footer_settings_slot() {
                let left_room = start.saturating_sub(1);
                if left_room > 0 && !footer.is_empty() {
                    buffer.set_stringn(area.x, footer_y, fit(&footer, left_room).as_ref(), left_room,
                        if self.notice_error { Role::Error.style() } else { Role::Muted.style() });
                }
                let held = self.press.as_ref().is_some_and(|p| p.identity == "footer:open-settings" && p.y == footer_y);
                let style = if held { Role::Selected.style() } else { Role::Muted.style() };
                buffer.set_stringn(area.x + start as u16, footer_y, settings_label, end - start, style);
            } else {
                buffer.set_stringn(area.x, footer_y, fit(&footer, self.width).as_ref(), self.width,
                    if self.notice_error { Role::Error.style() } else { Role::Muted.style() });
            }
        }
        if input_rows != 0 {
            let line = if self.input_kind == Some(InputKind::RunScript) {
                let pending = self.pending_script.as_ref();
                let running = pending.and_then(|p| script(&self.snapshot, &p.id)).is_some_and(|s| s["state"] == "running");
                let interactive = pending.is_some_and(|p| p.interactive);
                if running {
                    "Esc Back".to_owned()
                } else if interactive {
                    if self.width >= 29 { "↵ Pane   b Background   Esc".to_owned() }
                    else if self.width >= 18 { "↵ Pane  b Bg  Esc".to_owned() }
                    else { "↵  b  Esc".to_owned() }
                } else if self.width >= 30 {
                    "↵ Run   t In pane   Esc Cancel".to_owned()
                } else if self.width >= 20 {
                    "↵ Run  t Pane  Esc".to_owned()
                } else {
                    "↵ Run  Esc".to_owned()
                }
            } else {
                let prompt = if self.width >= 30 { "Commit message › " } else if self.width >= 12 { "Message › " } else { "" };
                format!("{prompt}{}", self.input.display(self.width.saturating_sub(UnicodeWidthStr::width(prompt))))
            };
            buffer.set_stringn(area.x, area.y + area.height - 1, fit(&line, self.width).as_ref(), self.width, Role::Accent.style());
        }
    }

    fn footer(&self) -> String {
        if !self.notice.is_empty() { return self.notice.clone(); }
        if self.input_kind.is_some() { return String::new(); }
        if self.settings { return "↑↓ Move · Tab Section · ↵ Toggle · Esc Close".into(); }
        if self.focus.as_ref().is_some_and(|a| a.kind == "open-editor-choice") {
            let room = self.footer_settings_slot().map_or(self.width, |(_, start, _)| start.saturating_sub(1));
            return if room >= 31 { "↵ Open  d Set default  Esc Close" }
                else if room >= 17 { "↵ Open  d Default" }
                else { "↵  d  Esc" }.to_owned();
        }
        if self.focus.as_ref().is_some_and(|a| a.kind == "open-editor") && self.has_open_picker() && !self.open_menu {
            let room = self.footer_settings_slot().map_or(self.width, |(_, start, _)| start.saturating_sub(1));
            return if room >= 20 { "↵ Open  → Other apps" }
                else if room >= 14 { "↵ Open  → Apps" }
                else { "↵  →" }.to_owned();
        }
        if let Some(action) = self.focus.as_ref().filter(|a| a.kind == "open-pr") {
            let project = property(&self.snapshot, "project");
            let main = property(&self.snapshot, "main");
            let cwd = field(project, "cwd", &field(main, "cwd", "", 4096), 4096);
            let cwd_name = cwd.trim_end_matches('/').rsplit('/').next().filter(|s| !s.is_empty()).unwrap_or("/");
            let prs = project_prs(project);
            let pr = match action.id.as_deref() {
                Some(key) => prs.iter().copied().find(|p| p["key"].as_str() == Some(key)).or_else(|| prs.first().copied()),
                None => prs.first().copied(),
            };
            if let Some(pr) = pr {
                let title = field(pr, "title", "", 256);
                let repo = field(pr, "repo", "", 128);
                let repo_full = field(pr, "repoFullName", "", 256);
                if !repo_full.is_empty() && !title.is_empty() && (prs.len() > 1 || repo != cwd_name) {
                    return format!("{repo_full}: {title}");
                }
                if !title.is_empty() {
                    return title;
                }
            }
            return "↵ PR details  r Refresh".to_owned();
        }
        if let Some(sub) = self.focus.as_ref().filter(|a| a.kind == "open-agent-task")
            .and_then(|a| a.id.as_deref()).and_then(|id| project_subagent(&self.snapshot, id))
        {
            let activity = field(sub, "activity", "", 256);
            if !activity.is_empty() { return activity; }
            let model = field(sub, "model", "", 128);
            if !model.is_empty() { return model; }
        }
        let script = self.focus.as_ref().filter(|a| a.kind == "run-script")
            .and_then(|a| a.id.as_deref()).and_then(|id| script(&self.snapshot, id));
        let main = property(&self.snapshot, "main");
        let text = match script {
            Some(s) => field(s, "command", "", 4096),
            None => field(main, "intent", &field(main, "state", "", 512), 512),
        };
        if !text.is_empty() { return text; }
        if self.rows.iter().any(|r| r.action.is_some()) {
            let room = self.footer_settings_slot().map_or(self.width, |(_, start, _)| start.saturating_sub(1));
            if room >= 23 { "↑↓ Move  ↵ Open  q Hide" }
            else if room >= 9 { "↑↓  ↵  q" }
            else { "" }.to_owned()
        } else { String::new() }
    }

    fn activate(&mut self, action: Action) -> Option<Value> {
        if !self.rows.iter().any(|r| r.click_action() == Some(&action)) { return None; }
        self.notice.clear();
        self.notice_error = false;
        self.press = None;
        match action.kind {
            "toggle" => {
                if let Some(id) = &action.id {
                    if !self.collapsed.remove(id) { self.collapsed.insert(id.clone()); }
                }
                self.focus = Some(action);
                self.dirty = true;
                self.layout();
                self.move_focus(0);
                None
            }
            "toggle-open-menu" => {
                if self.has_open_picker() {
                    self.open_menu = !self.open_menu;
                    self.dirty = true;
                    self.layout();
                }
                None
            }
            "open-editor-choice" => {
                let id = action.id?;
                self.open_menu = false;
                self.dirty = true;
                self.layout();
                Some(Action::id("open-editor", &id).json())
            }
            "copy-project-error" => {
                if let Some(error) = property(&self.snapshot, "project")["error"].as_str().filter(|e| !e.is_empty()) {
                    self.copy_text(clean(error, false), true);
                }
                None
            }
            "copy-curation-error" => {
                if let Some(error) = property(&self.snapshot, "scriptCuration")["error"].as_str().filter(|e| !e.is_empty()) {
                    self.copy_text(clean(error, false), true);
                }
                None
            }
            "diagnostics" => { self.report("Use rex-omp to include eval agents", true); None }
            "run-script" => {
                let id = action.id?;
                let entry = script(&self.snapshot, &id)?;
                self.pending_script = Some(PendingScript { label: field(entry, "label", &id, 256),
                    command: entry.get("command").cloned(), cwd: execution_cwd(entry).cloned(),
                    source: entry.get("source").cloned(), interactive: entry["interactive"] == true, id, offset: self.offset });
                self.input_kind = Some(InputKind::RunScript);
                self.offset = 0;
                self.focus = None;
                self.dirty = true;
                None
            }
            "curate-scripts" => {
                self.curation_pending = true;
                self.curation_before = property(&self.snapshot, "scriptCuration").get("id").cloned();
                self.dirty = true;
                Some(action.json())
            }
            "commit" => {
                self.input_kind = Some(InputKind::Commit);
                self.input.clear();
                self.dirty = true;
                None
            }
            _ => Some(action.json()),
        }
    }

    fn submit_script(&mut self, in_terminal: bool) -> Option<Value> {
        let pending = self.pending_script.as_ref()?;
        let current = script(&self.snapshot, &pending.id);
        if current.is_some_and(|s| s["state"] == "running") { return None; }
        // Consent applies to raw execution data, never its cleaned display form.
        let valid = current.is_some_and(|s| s["command"].as_str().is_some_and(|c| !c.trim().is_empty())
            && s.get("command") == pending.command.as_ref()
            && execution_cwd(s) == pending.cwd.as_ref()
            && s.get("source") == pending.source.as_ref());
        let pending = self.pending_script.take().unwrap();
        self.input_kind = None;
        self.focus = Some(Action::id("run-script", &pending.id));
        self.offset = pending.offset;
        self.dirty = true;
        if !valid { self.report("Command changed; select it again", true); return None; }
        let kind = if in_terminal { "run-script-terminal" } else { "run-script" };
        Some(Action::id(kind, &pending.id).json())
    }

    fn submit(&mut self) -> Option<Value> {
        if self.input_kind == Some(InputKind::RunScript) {
            let interactive = self.pending_script.as_ref().is_some_and(|p| p.interactive);
            return self.submit_script(interactive);
        }
        let value = self.input.value().trim();
        if value.is_empty() { self.report("Enter a commit message", true); return None; }
        let action = json!({ "type": "commit", "message": value });
        self.input_kind = None;
        self.input.clear();
        self.notice.clear();
        self.notice_error = false;
        self.dirty = true;
        Some(action)
    }

    fn move_focus(&mut self, amount: isize) {
        let count = self.rows.iter().filter(|r| r.action.is_some()).count();
        if count == 0 { return; }
        let current = self.rows.iter().filter(|r| r.action.is_some()).position(|r| r.action == self.focus).unwrap_or(0);
        let target = current.saturating_add_signed(amount).min(count - 1);
        if let Some((index, row)) = self.rows.iter().enumerate().filter(|(_, r)| r.action.is_some()).nth(target) {
            self.focus.clone_from(&row.action);
            if index < self.offset { self.offset = index; }
            else if index >= self.offset + self.available.max(1) { self.offset = index - self.available.max(1) + 1; }
        }
    }

    fn cancel_input(&mut self) {
        self.input_kind = None;
        self.input.clear();
        self.notice.clear();
        self.notice_error = false;
        if let Some(pending) = self.pending_script.take() {
            self.offset = pending.offset;
            self.focus = Some(Action::id("run-script", &pending.id));
        }
        self.dirty = true;
    }

    fn close_action(&self) -> Option<Value> {
        Some(Action::new(if self.settings { "close-settings" } else { "hide" }).json())
    }

    fn key(&mut self, event: KeyEvent) -> Option<Value> {
        if event.kind == KeyEventKind::Release { return None; }
        let ctrl = event.modifiers.contains(KeyModifiers::CONTROL);
        let foreign = event.modifiers.intersects(KeyModifiers::ALT | KeyModifiers::SUPER | KeyModifiers::HYPER | KeyModifiers::META);
        self.press = None;
        if ctrl && matches!(event.code, KeyCode::Char('c' | 'd')) { return self.close_action(); }
        if event.kind == KeyEventKind::Repeat && matches!(event.code, KeyCode::Enter) { return None; }
        if let Some(kind) = self.input_kind {
            match event.code {
                KeyCode::Esc => self.cancel_input(),
                KeyCode::Enter => return self.submit(),
                KeyCode::Char('t') if kind == InputKind::RunScript && !ctrl && !foreign => return self.submit_script(true),
                KeyCode::Char('b') if kind == InputKind::RunScript && !ctrl && !foreign => return self.submit_script(false),
                KeyCode::Up if kind == InputKind::RunScript => self.offset = self.offset.saturating_sub(1),
                KeyCode::Down if kind == InputKind::RunScript => self.offset = self.offset.saturating_add(1),
                KeyCode::PageUp if kind == InputKind::RunScript => self.offset = self.offset.saturating_sub(self.available.max(1)),
                KeyCode::PageDown if kind == InputKind::RunScript => self.offset = self.offset.saturating_add(self.available.max(1)),
                _ if kind == InputKind::RunScript => {},
                KeyCode::Char('u') if ctrl => self.input.clear(),
                KeyCode::Backspace => self.input.backspace(),
                KeyCode::Delete => self.input.delete(),
                KeyCode::Left => self.input.left(),
                KeyCode::Right => self.input.right(),
                KeyCode::Home => self.input.home(),
                KeyCode::End => self.input.end(),
                KeyCode::Char(c) if !ctrl && !foreign => self.input.insert(c.encode_utf8(&mut [0; 4])),
                _ => {},
            }
            return None;
        }
        if ctrl || foreign { return None; }
        self.keyboard = true;
        match event.code {
            KeyCode::Char('q') => return self.close_action(),
            KeyCode::Tab | KeyCode::Char(']') if self.settings => {
                let sections = ["autoShow", "editor", "entries", "historyLimit", "uiMode", "defaultExpanded", "pullRequests"];
                let cur_idx = self.rows.iter().position(|r| r.action == self.focus).unwrap_or(0);
                let mut target_hdr = None;
                for s in sections {
                    if let Some(hdr_idx) = self.rows.iter().position(|r| r.identity == s) {
                        if hdr_idx > cur_idx {
                            target_hdr = Some(hdr_idx);
                            break;
                        }
                    }
                }
                let hdr_idx = target_hdr.or_else(|| self.rows.iter().position(|r| r.identity == sections[0]));
                if let Some(hdr_idx) = hdr_idx {
                    if let Some((item_idx, row)) = self.rows.iter().enumerate().skip(hdr_idx + 1).find(|(_, r)| r.action.is_some()) {
                        self.focus.clone_from(&row.action);
                        self.offset = hdr_idx.min(item_idx);
                    }
                }
            }
            KeyCode::BackTab | KeyCode::Char('[') if self.settings => {
                let sections = ["autoShow", "editor", "entries", "historyLimit", "uiMode", "defaultExpanded", "pullRequests"];
                let cur_idx = self.rows.iter().position(|r| r.action == self.focus).unwrap_or(0);
                let mut hdr_indices: Vec<usize> = sections
                    .iter()
                    .filter_map(|s| self.rows.iter().position(|r| r.identity == *s))
                    .collect();
                hdr_indices.sort_unstable();
                let prev_hdr = hdr_indices
                    .iter()
                    .rev()
                    .copied()
                    .find(|&idx| {
                        let first_item = self.rows.iter().enumerate().skip(idx + 1).find(|(_, r)| r.action.is_some()).map(|(i, _)| i);
                        first_item.is_some_and(|i| i < cur_idx)
                    })
                    .or_else(|| hdr_indices.last().copied());
                if let Some(hdr_idx) = prev_hdr {
                    if let Some((item_idx, row)) = self.rows.iter().enumerate().skip(hdr_idx + 1).find(|(_, r)| r.action.is_some()) {
                        self.focus.clone_from(&row.action);
                        self.offset = hdr_idx.min(item_idx);
                    }
                }
            }
            KeyCode::Char(c @ '1'..='7') if self.settings => {
                let target_id = match c {
                    '1' => "autoShow",
                    '2' => "editor",
                    '3' => "entries",
                    '4' => "historyLimit",
                    '5' => "uiMode",
                    '6' => "defaultExpanded",
                    _ => "pullRequests",
                };
                if let Some(hdr_idx) = self.rows.iter().position(|r| r.identity == target_id) {
                    if let Some((item_idx, row)) = self.rows.iter().enumerate().skip(hdr_idx + 1).find(|(_, r)| r.action.is_some()) {
                        self.focus.clone_from(&row.action);
                        self.offset = hdr_idx.min(item_idx);
                    }
                }
            }
            KeyCode::Char(',') if !self.settings => return Some(Action::new("open-settings").json()),
            KeyCode::Char('o') if !self.settings && self.has_open_picker() => {
                self.open_menu = !self.open_menu;
                self.dirty = true;
                self.layout();
                if self.open_menu {
                    if let Some(row) = self.rows.iter().find(|r| r.identity.starts_with("open-choice:")) {
                        self.focus.clone_from(&row.action);
                    }
                } else if let Some(row) = self.rows.iter().find(|r| r.identity == "editor") {
                    self.focus.clone_from(&row.action);
                }
            }
            KeyCode::Char('y' | 'Y') if !self.settings => {
                let project_err = property(&self.snapshot, "project")["error"]
                    .as_str()
                    .filter(|e| !e.is_empty())
                    .map(|e| clean(e, false));
                let curation = property(&self.snapshot, "scriptCuration");
                let curation_err = (curation["phase"] == "error")
                    .then(|| curation["error"].as_str().filter(|e| !e.is_empty()).map(|e| clean(e, false)))
                    .flatten();
                if self.notice_error && !self.notice.is_empty() {
                    let msg = self.notice.clone();
                    self.copy_text(msg, true);
                } else if let Some(err) = project_err {
                    self.copy_text(err, true);
                } else if let Some(err) = curation_err {
                    self.copy_text(err, true);
                } else if let Some(text) = self.focused_copy_text() {
                    self.copy_text(text, false);
                }
            }
            KeyCode::Char('r') if !self.settings => {
                if self.focus.as_ref().is_some_and(|a| a.kind == "open-pr") {
                    self.notice = "Refreshing PR…".to_owned();
                    self.notice_error = false;
                    return Some(Action::new("refresh-pr").json());
                }
            }
            KeyCode::Char('d') if !self.settings => {
                if let Some(id) = self.focus.as_ref().filter(|a| a.kind == "open-editor-choice").and_then(|a| a.id.clone()) {
                    self.open_menu = false;
                    self.notice.clear();
                    self.notice_error = false;
                    self.dirty = true;
                    self.layout();
                    if let Some(row) = self.rows.iter().find(|r| r.identity == "editor") {
                        self.focus.clone_from(&row.action);
                    }
                    return Some(Action::id("set-editor", &id).json());
                }
            }
            KeyCode::Esc if self.settings => return self.close_action(),
            KeyCode::Esc if !self.settings && self.open_menu => {
                self.open_menu = false;
                self.dirty = true;
                self.layout();
                if let Some(row) = self.rows.iter().find(|r| r.identity == "editor") {
                    self.focus.clone_from(&row.action);
                }
            }
            KeyCode::Up | KeyCode::Char('k') | KeyCode::BackTab => self.move_focus(-1),
            KeyCode::Tab if event.modifiers.contains(KeyModifiers::SHIFT) => self.move_focus(-1),
            KeyCode::Down | KeyCode::Char('j') | KeyCode::Tab => self.move_focus(1),
            KeyCode::PageUp => self.move_focus(-(self.available.max(1) as isize)),
            KeyCode::PageDown => self.move_focus(self.available.max(1) as isize),
            KeyCode::Home => self.move_focus(-(self.rows.len() as isize)),
            KeyCode::End => self.move_focus(self.rows.len() as isize),
            KeyCode::Enter | KeyCode::Char(' ') if event.kind != KeyEventKind::Repeat => {
                if let Some(action) = self.focus.clone() { return self.activate(action); }
            }
            KeyCode::Left | KeyCode::Right => {
                let left = event.code == KeyCode::Left;
                if let Some(action) = self.focus.as_ref().filter(|a| a.kind == "toggle") {
                    if let Some(id) = &action.id {
                        if left { self.collapsed.insert(id.clone()); } else { self.collapsed.remove(id); }
                    }
                } else if self.focus.as_ref().is_some_and(|a| matches!(a.kind, "open-editor" | "toggle-open-menu")) && self.has_open_picker() {
                    self.open_menu = !left;
                    self.dirty = true;
                    self.layout();
                    if self.open_menu {
                        if let Some(row) = self.rows.iter().find(|r| r.identity.starts_with("open-choice:")) {
                            self.focus.clone_from(&row.action);
                        }
                    }
                    return None;
                } else if left && self.focus.as_ref().is_some_and(|a| a.kind == "open-editor-choice") {
                    self.open_menu = false;
                    self.dirty = true;
                    self.layout();
                    if let Some(row) = self.rows.iter().find(|r| r.identity == "editor") {
                        self.focus.clone_from(&row.action);
                    }
                    return None;
                } else if left {
                    if let Some(index) = self.rows.iter().position(|r| r.action.is_some() && r.action == self.focus) {
                        if let Some(row) = self.rows[..index].iter().rev().find(|r| r.group.is_some()) {
                            self.focus.clone_from(&row.action);
                            self.collapsed.insert(row.group.unwrap().to_owned());
                        }
                    }
                }
                self.dirty = true;
                self.layout();
                self.move_focus(0);
            }
            _ => {},
        }
        None
    }

    pub fn event(&mut self, event: Event) -> Option<Value> {
        self.layout();
        match event {
            Event::Key(event) => self.key(event),
            Event::Paste(value) => {
                self.press = None;
                if self.input_kind == Some(InputKind::Commit) { self.input.insert(&value); }
                None
            }
            Event::Resize(_, _) | Event::FocusLost => { self.press = None; None }
            Event::Mouse(event) => {
                self.keyboard = false;
                match event.kind {
                    MouseEventKind::ScrollUp | MouseEventKind::ScrollDown => {
                        self.press = None;
                        if event.kind == MouseEventKind::ScrollUp { self.offset = self.offset.saturating_sub(3); }
                        else { self.offset = self.offset.saturating_add(3); }
                        return None;
                    }
                    MouseEventKind::Drag(_) => { self.press = None; return None; }
                    _ => {},
                }
                if self.input_kind.is_some() { self.press = None; return None; }
                let x = event.column.checked_sub(self.area.x).map(usize::from);
                let y = event.row.checked_sub(self.area.y).map(usize::from);
                let footer_settings = match (x, y) {
                    (Some(x), Some(y)) if y == self.available => self.footer_settings_slot()
                        .is_some_and(|(_, start, end)| x >= start && x < end),
                    _ => false,
                };
                let footer_notice = !footer_settings
                    && !self.notice.is_empty()
                    && !self.notice.starts_with("Copied ")
                    && matches!((x, y), (Some(x), Some(y)) if x < self.width && y == self.available);
                let item = match (x, y) {
                    (Some(x), Some(y)) if x < self.width && y < self.available => self.rows.get(self.offset + y),
                    _ => None,
                };
                let chevron_hit = match (x, item) {
                    (Some(x), Some(item)) => self.editor_chevron_hit(item, x),
                    _ => false,
                };
                match event.kind {
                    MouseEventKind::Down(MouseButton::Left) => {
                        self.press = if footer_settings {
                            Some(Press { action: Action::new("open-settings"), identity: "footer:open-settings".to_owned(),
                                x: event.column, y: event.row })
                        } else if footer_notice {
                            Some(Press { action: Action::new("copy-notice"), identity: "footer:copy-notice".to_owned(),
                                x: event.column, y: event.row })
                        } else if chevron_hit {
                            Some(Press { action: Action::new("toggle-open-menu"), identity: "editor:chevron".to_owned(),
                                x: event.column, y: event.row })
                        } else {
                            item.and_then(|r| r.click_action().cloned().map(|action| Press { action,
                                identity: r.identity.clone(), x: event.column, y: event.row }))
                        };
                    }
                    MouseEventKind::Up(MouseButton::Left) => {
                        let press = self.press.take();
                        if let Some(press) = press {
                            if press.x == event.column && press.y == event.row {
                                if footer_settings && press.identity == "footer:open-settings" {
                                    self.notice.clear();
                                    self.notice_error = false;
                                    return Some(Action::new("open-settings").json());
                                }
                                if footer_notice && press.identity == "footer:copy-notice" {
                                    let msg = self.notice.clone();
                                    let is_err = self.notice_error;
                                    self.copy_text(msg, is_err);
                                    return None;
                                }
                                if chevron_hit && press.identity == "editor:chevron" {
                                    self.open_menu = !self.open_menu;
                                    self.notice.clear();
                                    self.notice_error = false;
                                    self.dirty = true;
                                    self.layout();
                                    return None;
                                }
                                if let Some(item) = item {
                                    if press.identity == item.identity && item.click_action() == Some(&press.action) {
                                        let action = press.action;
                                        if self.rows.iter().any(|r| r.action.as_ref() == Some(&action)) {
                                            self.focus = Some(action.clone());
                                        }
                                        return self.activate(action);
                                    }
                                }
                            }
                        }
                    }
                    MouseEventKind::Down(_) | MouseEventKind::Up(_) => self.press = None,
                    _ => {},
                }
                None
            }
            _ => None,
        }
    }
}
