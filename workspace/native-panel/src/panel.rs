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

#[derive(Clone, Copy, Default)]
enum Role {
    #[default]
    Text,
    Muted,
    Accent,
    Selected,
    Error,
    Good,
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
    identity: String,
    action: Option<Action>,
    group: Option<&'static str>,
    detail: Option<String>,
    detail_role: Role,
    selected: bool,
}
#[derive(Default)]
struct Rows(Vec<Item>);
impl Rows {
    fn add(&mut self, text: impl Into<String>, role: Role, identity: impl Into<String>, action: Option<Action>, detail: Option<String>) -> &mut Item {
        self.0.push(Item { text: text.into(), role, identity: identity.into(), action,
            group: None, detail, detail_role: Role::Muted, selected: false });
        self.0.last_mut().unwrap()
    }
    fn plain(&mut self, text: impl Into<String>, role: Role, identity: impl Into<String>) {
        self.add(text, role, identity, None, None);
    }
    fn wrapped(&mut self, value: &str, width: usize, role: Role, identity: &str) {
        for (i, line) in wrap(value, width).into_iter().enumerate() {
            self.plain(line, role, format!("{identity}:{i}"));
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
    offset: usize,
}

struct PendingCandidate {
    candidate: Value,
    token: u64,
    revision: u64,
    offset: usize,
}

fn candidate<'a>(snapshot: &'a Value, id: &str) -> Option<&'a Value> {
    records(property(snapshot, "candidates")).find(|entry| entry["id"].as_str() == Some(id))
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
    scripts: bool,
    pending_candidate: Option<PendingCandidate>,
    saving_candidate: bool,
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
    keyboard: bool,
    focus: Option<Action>,
    press: Option<Press>,
    curation_pending: bool,
    curation_before: Option<Value>,
}

impl Panel {
    pub fn new() -> Self {
        Self { settings: false, scripts: false, pending_candidate: None, saving_candidate: false,
            snapshot: Value::Null, rows: Vec::new(), dirty: true, area: Rect::new(0, 0, 80, 24),
            width: 79, height: 24, available: 23, offset: 0, notice: String::new(), notice_error: false,
            remote_notice: None, remote_error: None, input: Input::default(), input_kind: None,
            pending_script: None, collapsed: HashSet::new(), keyboard: false, focus: None,
            press: None, curation_pending: false, curation_before: None }
    }

    pub fn settings() -> Self {
        Self { settings: true, keyboard: true, ..Self::new() }
    }

    pub fn scripts() -> Self {
        Self { scripts: true, keyboard: true, ..Self::new() }
    }

    pub fn receive(&mut self, snapshot: Value) {
        if self.scripts {
            let error = snapshot["error"].as_str().filter(|error| !error.is_empty());
            let stale = self.pending_candidate.as_ref().is_some_and(|pending| {
                snapshot["token"].as_u64() != Some(pending.token)
                    || snapshot["revision"].as_u64() != Some(pending.revision)
                    || pending.candidate["id"].as_str().and_then(|id| candidate(&snapshot, id)) != Some(&pending.candidate)
            });
            if error.is_some() || stale {
                self.back_to_candidates();
                self.saving_candidate = false;
            }
            self.notice = if stale && error.is_none() { "Script list changed; select again".into() } else { String::new() };
            self.notice_error = stale && error.is_none();
            if snapshot != self.snapshot { self.press = None; }
            self.snapshot = snapshot;
            self.dirty = true;
            return;
        }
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
        self.snapshot = snapshot;
        self.dirty = true;
        // Keep a held click only while its identity remains at the same screen row.
    }

    pub fn report(&mut self, message: &str, error: bool) {
        self.notice = clean(message, true);
        self.notice_error = error;
        if error && self.scripts {
            self.back_to_candidates();
            self.saving_candidate = false;
        }
        if error && self.curation_pending {
            self.curation_pending = false;
            self.dirty = true;
        }
    }

    fn settings_rows(&self) -> Vec<Item> {
        let mut rows = Rows::default();
        rows.plain("▌ Sidebar settings", Role::Project, "settings");
        for (section, heading, action, choices) in [
            ("autoShow", "Show automatically", "toggle-auto",
                &[("claude", "Claude Code"), ("codex", "Codex"), ("opencode", "OpenCode"), ("pi", "Pi"),
                  ("omp", "oh-my-pi"), ("agy", "Antigravity")][..]),
            ("editor", "Default editor", "set-editor",
                &[("auto", "Automatic"), ("cursor", "Cursor"), ("code", "VS Code"), ("zed", "Zed")][..]),
            ("entries", "Sidebar entries", "toggle-entry",
                &[("editor", "Open in editor"), ("terminal", "Terminal"), ("changes", "Changes"),
                  ("commit", "Commit staged"), ("subagents", "Subagents"), ("scripts", "Scripts"),
                  ("servers", "Servers"), ("tasks", "Running tasks")][..]),
        ] {
            rows.plain("", Role::Text, format!("gap:{section}"));
            rows.plain(heading, Role::Heading, section);
            let value = &self.snapshot[section];
            for &(id, label) in choices {
                let checked = value.as_array().map_or_else(|| value == id, |values| values.iter().any(|v| v == id));
                let marker = if section == "editor" { if checked { "●" } else { "○" } }
                    else if checked { "☑" } else { "☐" };
                rows.add(format!("{marker} {label}"), Role::Text, format!("{section}:{id}"),
                    Some(Action::id(action, id)), None);
            }
        }
        rows.0
    }

    fn scripts_rows(&self) -> Vec<Item> {
        let mut rows = Rows::default();
        if let Some(pending) = &self.pending_candidate {
            rows.plain(field(&pending.candidate, "label", "Add script", 256), Role::Heading, "scripts:confirm");
            if self.saving_candidate {
                rows.plain("Adding script…", Role::Muted, "scripts:saving");
            } else {
                let id = pending.candidate["id"].as_str().unwrap();
                rows.add("Add script", Role::Accent, "scripts:add", Some(Action::id("add-script", id)), None);
                rows.add("Back", Role::Muted, "scripts:back", Some(Action::new("back-scripts")), None);
            }
            for (key, heading) in [("command", "Command · not run"), ("cwd", "Working directory")] {
                rows.plain("", Role::Text, format!("scripts:gap:{key}"));
                rows.plain(heading, Role::Heading, format!("scripts:heading:{key}"));
                let value = clean(pending.candidate[key].as_str().unwrap_or(""), false);
                for (index, line) in value.split('\n').enumerate() {
                    rows.wrapped(line, self.width, Role::Text, &format!("scripts:{key}:{index}"));
                }
            }
            return rows.0;
        }
        rows.plain("▌ Add script", Role::Project, "scripts:title");
        if self.snapshot.is_null() {
            rows.plain("Loading scripts…", Role::Muted, "scripts:loading");
            return rows.0;
        }
        if let Some(error) = self.snapshot["error"].as_str().filter(|error| !error.is_empty()) {
            rows.wrapped(&format!("! {}", clean(error, true)), self.width, Role::Error, "scripts:error");
        }
        if self.saving_candidate {
            rows.plain("Adding script…", Role::Muted, "scripts:saving");
            return rows.0;
        }
        if self.snapshot["token"].as_u64().is_none() || self.snapshot["revision"].as_u64().is_none() {
            rows.plain("Script list unavailable", Role::Error, "scripts:invalid");
            return rows.0;
        }
        let mut count = 0;
        for entry in records(property(&self.snapshot, "candidates")) {
            let Some(id) = entry["id"].as_str().filter(|id| !id.is_empty()) else { continue; };
            if !entry["command"].as_str().is_some_and(|command| !command.trim().is_empty()) || !entry["cwd"].is_string() { continue; }
            let identity = format!("candidate:{id}");
            rows.add(field(entry, "label", id, 256), Role::Text, &identity,
                Some(Action::id("select-script", id)), None);
            let cwd = entry["cwd"].as_str().unwrap();
            if !cwd.is_empty() && cwd != "." {
                for (index, line) in wrap(&clean(cwd, true), self.width.saturating_sub(2)).into_iter().enumerate() {
                    rows.plain(format!("  {line}"), Role::Muted, format!("{identity}:cwd:{index}"));
                }
            }
            count += 1;
        }
        if count == 0 {
            rows.wrapped("No scripts available to add.", self.width, Role::Muted, "scripts:empty");
        }
        if self.snapshot["truncated"] == true {
            rows.wrapped("Discovery limit reached; some scripts are not shown.", self.width, Role::Muted, "scripts:truncated");
        }
        rows.0
    }

    fn project_rows(&self) -> Vec<Item> {
        if self.settings { return self.settings_rows(); }
        if self.scripts { return self.scripts_rows(); }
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
        rows.plain(format!("▌ {}", cwd.rsplit('/').next().filter(|s| !s.is_empty()).unwrap_or("/")), Role::Project, "project");
        let git = project["git"] == true;
        if git {
            rows.plain(format!("  ⎇ {}", field(project, "branch", &field(project, "head", "No commits", 256), 256)), Role::Muted, "branch");
        }
        let editor = property(project, "editor");
        if show("editor") {
            if editor["available"] == true {
                let action = editor["id"].as_str().map_or_else(|| Action::new("open-editor"), |id| Action::id("open-editor", id));
                rows.add(format!("Open in {}", field(editor, "label", "editor", 256)), Role::Accent, "editor", Some(action), None);
            } else if editor["available"] == false {
                rows.plain(format!("  {} unavailable", field(editor, "label", "Editor", 256)), Role::Muted, "editor");
            }
        }
        if show("terminal") {
            rows.add("Terminal", Role::Accent, "terminal", Some(Action::new("open-terminal")), None);
        }
        if git && (show("changes") || show("commit")) {
            rows.plain(format!("  {}", "─".repeat(self.width.saturating_sub(2))), Role::Muted, "gap:git");
            let changes = property(project, "changes");
            let files = match property(changes, "files") {
                Value::Number(n) => n.as_f64().unwrap_or(0.0),
                Value::String(s) => s.trim().parse::<f64>().unwrap_or(0.0),
                _ => 0.0,
            };
            let files = if files.is_finite() { files } else { 0.0 };
            let mut summary = format!("Changes · {files} {}", if files == 1.0 { "file" } else { "files" });
            let mut detail = format!("+{} -{}", scalar(property(changes, "added")), scalar(property(changes, "removed")));
            if truthy(property(changes, "incomplete")) { summary = "Changes".to_owned(); detail = "incomplete".to_owned(); }
            else if changes["headExists"] == false { summary = "Changes · empty tree".to_owned(); }
            if show("changes") {
                rows.add(summary, Role::Text, "changes", Some(Action::new("diff")), Some(detail));
            }
            if show("commit") {
                rows.add("Commit staged", Role::Accent, "commit", Some(Action::new("commit")), changes.get("staged").map(scalar));
            }
        }
        let agent_count = records(property(s, "agents")).filter(|a| a["key"].is_string()).count();
        if show("subagents") && agent_count > 0 && rows.group("agents", "Subagents", Some(agent_count), &self.collapsed) {
            for agent in records(property(s, "agents")) {
                let Some(key) = agent["key"].as_str() else { continue; };
                let status = field(agent, "status", "unknown", 64);
                let (detail, detail_role) = match status.as_str() {
                    "working" => ("running", Role::Muted),
                    "idle" | "completed" | "done" => ("done", Role::Good),
                    "failed" | "error" => (status.as_str(), Role::Error),
                    "awaiting_input" => ("waiting", Role::Muted),
                    _ => (status.as_str(), Role::Muted),
                };
                let selected = s["selected"].as_str() == Some(key);
                let role = if selected { Role::Accent } else if matches!(status.as_str(), "failed" | "error") { Role::Error } else { Role::Text };
                let item = rows.add(field(agent, "name", &field(agent, "id", key, 256), 256), role, format!("agent:{key}"), Some(Action::key("select", key)), Some(detail.to_owned()));
                item.selected = selected;
                item.detail_role = detail_role;
            }
        }
        let explicit_tasks = project.get("tasks").filter(|v| !v.is_null());
        let tasks: Vec<&Value> = records(explicit_tasks.unwrap_or_else(|| property(project, "scripts")))
            .filter(|t| t["id"].is_string() && (explicit_tasks.is_some() || t["state"] == "running")).collect();
        let task_ids: HashSet<&str> = tasks.iter().filter_map(|t| t["id"].as_str()).collect();
        let is_script = |v: &&Value| v["id"].as_str().is_some_and(|id| !task_ids.contains(id));
        let script_count = records(property(project, "scripts")).filter(is_script).count();
        if show("scripts") && rows.group("scripts", "Scripts", (script_count > 0).then_some(script_count), &self.collapsed) {
            for entry in records(property(project, "scripts")).filter(is_script) {
                let id = entry["id"].as_str().unwrap();
                rows.add(format!("Run {}", field(entry, "label", id, 256)), if entry["state"] == "failed" { Role::Error } else { Role::Text }, format!("script:{id}"), Some(Action::id("run-script", id)), truthy(property(entry, "state")).then(|| field(entry, "state", "", 256)));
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
            rows.add("Pick existing script", Role::Text, "open-scripts", Some(Action::new("open-scripts")), None);
            if curation["phase"] == "error" {
                if let Some(error) = curation["error"].as_str() {
                    rows.wrapped(&clean(error, true), self.width, Role::Error, "curation-error");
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
        if show("subagents") {
            if let Some(diagnostics) = s["diagnostics"].as_array().filter(|d| !d.is_empty()) {
                rows.add("Unlinked agents", Role::Error, "diagnostics", Some(Action::new("diagnostics")), Some(diagnostics.len().to_string()));
            }
        }
        if let Some(error) = project["error"].as_str().filter(|e| !e.is_empty()) {
            rows.plain("", Role::Text, "gap:error");
            for (i, line) in wrap(&format!("! {}", clean(error, true)), self.width.saturating_sub(2)).into_iter().enumerate() {
                rows.plain(format!("  {line}"), Role::Error, format!("error:{i}"));
            }
        }
        if show("tasks") && !tasks.is_empty() {
            let gap = self.available.saturating_sub(rows.0.len() + tasks.len() + 1).max(1);
            for i in 0..gap { rows.plain("", Role::Text, format!("gap:running:{i}")); }
            rows.plain(format!("Running · {}", tasks.len()), Role::Heading, "running");
            for task in tasks {
                let id = task["id"].as_str().unwrap();
                rows.add(field(task, "label", id, 256), Role::Accent, format!("task:{id}"), Some(Action::id("open-task", id)), None);
            }
        }
        rows.0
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
            let hit = local_y.filter(|y| *y < self.available).and_then(|y| self.rows.get(self.offset + y));
            if !hit.is_some_and(|r| r.identity == press.identity && r.action.as_ref() == Some(&press.action)) { self.press = None; }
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
            let held = self.press.as_ref().is_some_and(|p| p.y == y && p.identity == item.identity && item.action.as_ref() == Some(&p.action));
            let role = if focused || held { Role::Selected } else { item.role };
            let mut room = self.width;
            if item.action.is_some() {
                let marker = if self.width <= 2 { "" } else if let Some(group) = item.group {
                    if self.collapsed.contains(group) { "▸ " } else { "▾ " }
                } else if focused { "› " } else if item.selected { "● " } else { "  " };
                buffer.set_stringn(x, y, marker, room, role.style());
                let marker_width = UnicodeWidthStr::width(marker);
                room = room.saturating_sub(marker_width);
                x += marker_width as u16;
                let budget = (room / 2).min(room.saturating_sub(9));
                if let Some(detail) = item.detail.as_deref().filter(|d| !d.is_empty()) {
                    let suffix_width = UnicodeWidthStr::width(detail);
                    if suffix_width > 0 && suffix_width <= budget {
                        let label = fit(&item.text, room - suffix_width - 1);
                        buffer.set_stringn(x, y, label.as_ref(), room - suffix_width - 1, role.style());
                        let label_width = UnicodeWidthStr::width(label.as_ref());
                        // Inverse selection includes the spacer, not the unused final column.
                        for col in label_width..room - suffix_width {
                            buffer[(x + col as u16, y)].set_symbol(" ").set_style(role.style());
                        }
                        buffer.set_stringn(x + (room - suffix_width) as u16, y, detail, suffix_width,
                            if focused || held { role.style() } else { item.detail_role.style() });
                        continue;
                    }
                }
            }
            buffer.set_stringn(x, y, fit(&item.text, room).as_ref(), room, role.style());
        }
        let input_rows = usize::from(self.input_kind.is_some() && self.height > 0);
        if self.height > input_rows {
            let footer = self.footer();
            let footer = if self.notice_error && !footer.is_empty() { format!("! {footer}") } else { footer };
            buffer.set_stringn(area.x, area.y + self.available as u16, fit(&footer, self.width).as_ref(), self.width,
                if self.notice_error { Role::Error.style() } else { Role::Muted.style() });
        }
        if input_rows != 0 {
            let line = if self.input_kind == Some(InputKind::RunScript) {
                let running = self.pending_script.as_ref().and_then(|p| script(&self.snapshot, &p.id)).is_some_and(|s| s["state"] == "running");
                if running { "Esc Back".to_owned() } else if self.width >= 20 { "↵ Run   Esc Cancel".to_owned() } else { "↵ Run  Esc".to_owned() }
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
        if self.settings { return "↑↓ Move   ↵ Change   Esc Close".into(); }
        if self.scripts {
            return if self.pending_candidate.is_some() {
                if self.saving_candidate { "Adding script…   Esc Back" }
                else if self.focus.as_ref().is_some_and(|action| action.kind == "add-script") {
                    if self.width < 40 { "↵ Add script  PgUp/Dn  Esc" }
                    else { "↵ Add script   PgUp/PgDn Scroll   Esc Back" }
                } else { "↵ Back   PgUp/PgDn Scroll   Esc Back" }
            } else { "↑↓ Move   ↵ Review   Esc/q Close" }.into();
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
            if self.width >= 27 { "↑↓ Move   ↵ Open   q Hide" } else { "↑↓  ↵  q" }.to_owned()
        } else { String::new() }
    }

    fn activate(&mut self, action: Action) -> Option<Value> {
        if !self.rows.iter().any(|r| r.action.as_ref() == Some(&action)) { return None; }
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
            "diagnostics" => { self.report("Use rex-omp to include eval agents", true); None }
            "select-script" => {
                if self.saving_candidate { return None; }
                let id = action.id?;
                let entry = candidate(&self.snapshot, &id)?;
                self.pending_candidate = Some(PendingCandidate {
                    candidate: entry.clone(), token: self.snapshot["token"].as_u64()?,
                    revision: self.snapshot["revision"].as_u64()?, offset: self.offset,
                });
                self.offset = 0;
                self.focus = Some(Action::id("add-script", &id));
                self.dirty = true;
                None
            }
            "add-script" => {
                if self.saving_candidate { return None; }
                let pending = self.pending_candidate.as_ref()?;
                let id = pending.candidate["id"].as_str()?;
                if action.id.as_deref() != Some(id) || candidate(&self.snapshot, id) != Some(&pending.candidate)
                    || self.snapshot["token"].as_u64() != Some(pending.token)
                    || self.snapshot["revision"].as_u64() != Some(pending.revision) { return None; }
                let request = json!({"type":"add-script", "id":id, "token":pending.token, "revision":pending.revision});
                self.saving_candidate = true;
                self.dirty = true;
                Some(request)
            }
            "back-scripts" => { self.back_to_candidates(); None }
            "run-script" => {
                let id = action.id?;
                let entry = script(&self.snapshot, &id)?;
                self.pending_script = Some(PendingScript { label: field(entry, "label", &id, 256),
                    command: entry.get("command").cloned(), cwd: execution_cwd(entry).cloned(),
                    source: entry.get("source").cloned(), id, offset: self.offset });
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

    fn submit(&mut self) -> Option<Value> {
        if self.input_kind == Some(InputKind::RunScript) {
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
            return Some(Action::id("run-script", &pending.id).json());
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

    fn back_to_candidates(&mut self) {
        if let Some(pending) = self.pending_candidate.take() {
            self.offset = pending.offset;
            self.focus = pending.candidate["id"].as_str().map(|id| Action::id("select-script", id));
        }
        self.press = None;
        self.dirty = true;
    }

    fn close_action(&self) -> Option<Value> {
        Some(Action::new(if self.scripts { "close-preview" } else if self.settings { "close-settings" } else { "hide" }).json())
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
            KeyCode::Esc if self.settings => return self.close_action(),
            KeyCode::Esc if self.scripts => {
                if self.pending_candidate.is_some() { self.back_to_candidates(); }
                else { return self.close_action(); }
            }
            KeyCode::PageUp if self.pending_candidate.is_some() => self.offset = self.offset.saturating_sub(self.available.max(1)),
            KeyCode::PageDown if self.pending_candidate.is_some() => self.offset = self.offset.saturating_add(self.available.max(1)),
            KeyCode::Home if self.pending_candidate.is_some() => self.offset = 0,
            KeyCode::End if self.pending_candidate.is_some() => self.offset = self.rows.len(),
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
                let item = match (x, y) {
                    (Some(x), Some(y)) if x < self.width && y < self.available => self.rows.get(self.offset + y),
                    _ => None,
                };
                match event.kind {
                    MouseEventKind::Down(MouseButton::Left) => {
                        self.press = item.and_then(|r| r.action.clone().map(|action| Press { action,
                            identity: r.identity.clone(), x: event.column, y: event.row }));
                    }
                    MouseEventKind::Up(MouseButton::Left) => {
                        let press = self.press.take();
                        if let (Some(press), Some(item)) = (press, item) {
                            if press.x == event.column && press.y == event.row && press.identity == item.identity && item.action.as_ref() == Some(&press.action) {
                                let action = press.action;
                                self.focus = Some(action.clone());
                                return self.activate(action);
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
