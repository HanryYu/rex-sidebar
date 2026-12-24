use crossterm::event::{Event, KeyCode, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind};
use ratatui::{style::{Color, Modifier, Style}, Frame};
use serde_json::{json, Value};
use unicode_width::UnicodeWidthStr;

use crate::text::{clean, fit, wrap};

#[cfg(test)]
#[path = "detail_tests.rs"]
mod tests;

#[derive(Clone, Copy)]
enum Role { Text, Muted, Error, Accent, Good, Heading }

impl Role {
    fn style(self) -> Style {
        let base = Style::default().fg(Color::Reset).bg(Color::Reset);
        match self {
            Self::Text => base,
            Self::Muted => base.fg(Color::Indexed(8)),
            Self::Error => base.fg(Color::Indexed(1)),
            Self::Accent => base.fg(Color::Indexed(6)),
            Self::Good => base.fg(Color::Indexed(2)),
            Self::Heading => base.add_modifier(Modifier::BOLD),
        }
    }
}

struct Row {
    text: String,
    role: Role,
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64().is_some_and(|value| value != 0.0),
        Value::String(value) => !value.is_empty(),
        _ => true,
    }
}

fn scalar(value: &Value) -> String {
    match value {
        Value::String(value) => clean(value, true),
        Value::Number(value) => value.to_string(),
        Value::Bool(value) => value.to_string(),
        _ => String::new(),
    }
}

fn field(task: &Value, name: &str, single_line: bool) -> String {
    clean(task[name].as_str().unwrap_or(""), single_line)
}

/// Invocation details and bounded log tail; closing this view never affects the task process.
pub struct Detail {
    task: Value,
    title: String,
    header_lines: Vec<Row>,
    lines: Vec<Row>,
    width: usize,
    height: usize,
    dirty: bool,
    page: usize,
    // None follows the tail. An explicit offset remains anchored when logs arrive.
    offset: Option<usize>,
    confirm_stop: bool,
    confirm_kill: bool,
    pending_copy: Option<String>,
    copy_notice: Option<String>,
    held_copy: bool,
    origin: (u16, u16),
}

impl Detail {
    pub fn new() -> Self {
        Self {
            task: Value::Null,
            title: "Task".to_owned(),
            header_lines: Vec::new(),
            lines: Vec::new(),
            width: 0,
            height: 0,
            dirty: true,
            page: 1,
            offset: None,
            confirm_stop: false,
            confirm_kill: false,
            pending_copy: None,
            copy_notice: None,
            held_copy: false,
            origin: (0, 0),
        }
    }

    pub fn take_copy(&mut self) -> Option<String> {
        self.pending_copy.take()
    }

    fn copy_button_bounds(&self, width: usize) -> Option<(usize, usize)> {
        (!self.task.is_null() && width >= 28).then(|| (width - 8, width))
    }

    fn build_copy_payload(&self, latest_only: bool) -> Option<(String, &'static str)> {
        if self.task.is_null() {
            return None;
        }
        if self.is_subagent() {
            if latest_only {
                if let Some(events) = self.task["events"].as_array() {
                    for event in events.iter().rev() {
                        let kind = event["kind"].as_str().unwrap_or("");
                        if matches!(kind, "report" | "reply") {
                            let text = field(event, "text", false);
                            let body = text.trim_start();
                            let body = body.strip_prefix("▸ ").or_else(|| body.strip_prefix('▸')).unwrap_or(body).trim();
                            if !body.is_empty() {
                                return Some((body.to_owned(), "✓ Copied latest reply to clipboard"));
                            }
                        }
                    }
                }
            }
            let mut out = String::new();
            out.push_str(&self.title);
            let summary = self.subagent_summary_line();
            if !summary.is_empty() {
                out.push('\n');
                out.push_str(&summary);
            }
            for (label, key) in [
                ("Agent", "subagentId"),
                ("Type", "typeName"),
                ("Directory", "cwd"),
                ("Elapsed", "elapsed"),
                ("Transcript", "logFile"),
            ] {
                let val = field(&self.task, key, true);
                if !val.is_empty() {
                    out.push_str(&format!("\n{label}: {val}"));
                }
            }
            let prompt = field(&self.task, "command", false);
            if !prompt.is_empty() {
                out.push_str("\n\n## Prompt\n");
                out.push_str(&prompt);
            }
            if let Some(steps) = self.task["steps"].as_array().filter(|s| !s.is_empty()) {
                out.push_str("\n\n## Steps");
                for step in steps {
                    let title = field(step, "title", true);
                    if title.is_empty() { continue; }
                    let icon = match step["status"].as_str() {
                        Some("done") => "✓",
                        Some("in_progress") => "●",
                        Some("failed") => "✗",
                        Some("skipped") => "−",
                        _ => "○",
                    };
                    out.push_str(&format!("\n  {icon} {title}"));
                }
            }
            out.push_str("\n\n## Conversation");
            if let Some(events) = self.task["events"].as_array().filter(|items| !items.is_empty()) {
                for event in events {
                    let text = field(event, "text", false);
                    if text.is_empty() { continue; }
                    let time = field(event, "time", true);
                    let kind = event["kind"].as_str().unwrap_or("");
                    match kind {
                        "message" => {
                            let target = field(event, "target", true);
                            let sender_label = if target.is_empty() { "Parent" } else { target.as_str() };
                            let mut body = text.trim_start();
                            let explicit_prefix = format!("← {sender_label}:");
                            if let Some(rest) = body.strip_prefix(&explicit_prefix) {
                                body = rest.trim_start();
                            } else if let Some(rest) = body.strip_prefix("← Parent:") {
                                body = rest.trim_start();
                            } else if let Some(rest) = body.strip_prefix("← ") {
                                body = rest.trim_start();
                            } else if let Some(rest) = body.strip_prefix("←") {
                                body = rest.trim_start();
                            } else if let Some(rest) = body.strip_prefix("▸ ") {
                                body = rest.trim_start();
                            }
                            out.push_str("\n\n");
                            out.push_str(&Self::format_turn_header(&time, &format!("← {sender_label}")));
                            if !body.is_empty() {
                                out.push('\n');
                                out.push_str(body);
                            }
                        }
                        "reply" | "report" => {
                            let body = text.trim_start();
                            let body = body.strip_prefix("▸ ").or_else(|| body.strip_prefix('▸')).unwrap_or(body).trim_start();
                            let label = if kind == "report" {
                                let target = field(event, "target", true);
                                let dest = if target.is_empty() { "Parent" } else { target.as_str() };
                                format!("▸ Subagent → {dest}")
                            } else {
                                "▸ Subagent".to_owned()
                            };
                            out.push_str("\n\n");
                            out.push_str(&Self::format_turn_header(&time, &label));
                            if !body.is_empty() {
                                out.push('\n');
                                out.push_str(body);
                            }
                        }
                        "thinking" => {
                            let body = text.trim_start();
                            let body = body.strip_prefix("💭 ").or_else(|| body.strip_prefix('💭')).unwrap_or(body).trim_start();
                            if !body.is_empty() {
                                out.push_str("\n\n");
                                out.push_str(&Self::format_turn_header(&time, &format!("💭 {body}")));
                            }
                        }
                        _ => {
                            out.push('\n');
                            out.push_str(&Self::format_turn_header(&time, &text));
                        }
                    }
                }
            } else {
                let log = field(&self.task, "text", false);
                if !log.is_empty() {
                    out.push('\n');
                    out.push_str(&log);
                }
            }
            if truthy(&self.task["error"]) {
                out.push_str("\n\n## Error\n");
                out.push_str(&field(&self.task, "error", false));
            }
            return Some((out, "✓ Copied conversation to clipboard"));
        }

        let err = if truthy(&self.task["error"]) { field(&self.task, "error", false) } else { String::new() };
        let log = field(&self.task, "text", false);
        if latest_only {
            let text = if !err.is_empty() { err } else { log };
            return (!text.is_empty()).then_some((text, "✓ Copied output to clipboard"));
        }
        let mut out = Vec::new();
        let has_details = truthy(&self.task["pid"]) || !field(&self.task, "label", true).is_empty();
        if has_details {
            out.push(self.title.clone());
            for (label, key) in [
                ("Kind", "kind"),
                ("Command", "command"),
                ("Directory", "cwd"),
                ("Elapsed", "elapsed"),
                ("Log", "logFile"),
            ] {
                let val = field(&self.task, key, true);
                if !val.is_empty() {
                    out.push(format!("{label}: {val}"));
                }
            }
        }
        if !log.is_empty() {
            if !out.is_empty() { out.push(String::new()); }
            out.push(log);
        }
        if !err.is_empty() {
            if !out.is_empty() { out.push(String::new()); }
            out.push(err);
        }
        let joined = out.join("\n");
        (!joined.is_empty()).then_some((joined, "✓ Copied output to clipboard"))
    }

    fn trigger_copy(&mut self, latest_only: bool) {
        if let Some((text, notice)) = self.build_copy_payload(latest_only) {
            self.pending_copy = Some(text);
            self.copy_notice = Some(notice.to_owned());
        }
    }

    fn is_subagent(&self) -> bool {
        self.task["kind"].as_str() == Some("subagent")
    }

    fn can_stop(&self) -> bool {
        self.task["stoppable"] == Value::Bool(true)
            && self.task["state"].as_str() == Some("running")
            && self.task["id"].as_str().is_some_and(|id| !id.is_empty())
    }

    fn can_restart(&self) -> bool {
        self.task["restartable"] == Value::Bool(true)
            && self.task["id"].as_str().is_some_and(|id| !id.is_empty())
    }

    fn can_focus_pane(&self) -> bool {
        self.task["focusable"] == Value::Bool(true)
            && self.task["id"].as_str().is_some_and(|id| !id.is_empty())
    }

    pub fn receive(&mut self, mut snapshot: Value) {
        let task = snapshot.get_mut("task").map(Value::take)
            .filter(Value::is_object).unwrap_or(Value::Null);
        if self.task == task { return; }
        let label = field(&task, "label", true);
        self.title = if truthy(&task["pid"]) {
            let state = match task["state"].as_str() {
                Some("running") => "Running".to_owned(),
                Some("stopped") => "Stopped".to_owned(),
                _ => format!("Exited {}", if task["exitCode"].is_null() { "?".to_owned() } else { scalar(&task["exitCode"]) }),
            };
            format!("{} · PID {} · {state}", if label.is_empty() { "Task" } else { &label }, scalar(&task["pid"]))
        } else if !label.is_empty() {
            let state = match task["state"].as_str() {
                Some("running") => "Running".to_owned(),
                Some("done") => "Done".to_owned(),
                Some("stopped") => "Stopped".to_owned(),
                Some("failed") => if task["exitCode"].is_null() { "Failed".to_owned() } else { format!("Exited {}", scalar(&task["exitCode"])) },
                _ => format!("Exited {}", if task["exitCode"].is_null() { "?".to_owned() } else { scalar(&task["exitCode"]) }),
            };
            let kind = field(&task, "kind", true);
            let mut title = if !kind.is_empty() {
                format!("{label} · {kind} · {state}")
            } else {
                format!("{label} · {state}")
            };
            if kind == "subagent" {
                let elapsed = field(&task, "elapsed", true);
                if !elapsed.is_empty() {
                    title.push_str(&format!(" · {elapsed}"));
                }
                let total = task["stepsTotal"].as_u64().unwrap_or(0);
                if total > 0 {
                    let done = task["stepsDone"].as_u64().unwrap_or(0);
                    title.push_str(&format!(" · {done}/{total}"));
                }
            }
            title
        } else {
            "Task".to_owned()
        };
        let prev_id = field(&self.task, "id", true);
        let new_id = field(&task, "id", true);
        if !prev_id.is_empty() && !new_id.is_empty() && prev_id != new_id {
            self.offset = None;
        }
        self.task = task;
        if !self.can_stop() {
            self.confirm_stop = false;
            self.confirm_kill = false;
        }
        self.dirty = true;
    }

    pub fn report(&mut self, message: &str, error: bool) {
        if error { self.receive(json!({"task": {"error": message}})); }
    }

    fn append_to(target: &mut Vec<Row>, width: usize, text: &str, role: Role) {
        target.extend(wrap(text, width).into_iter().map(|text| Row { text, role }));
    }

    fn append(&mut self, text: &str, role: Role) {
        Self::append_to(&mut self.lines, self.width, text, role);
    }

    fn push_blank_if_needed(target: &mut Vec<Row>) {
        if target.last().is_some_and(|row| !row.text.is_empty()) {
            target.push(Row { text: String::new(), role: Role::Text });
        }
    }

    fn append_indented_block(target: &mut Vec<Row>, width: usize, text: &str, role: Role) {
        let indent = if width > 2 { "  " } else { "" };
        let body_width = width.saturating_sub(indent.len()).max(1);
        for raw_line in text.lines() {
            if raw_line.trim().is_empty() {
                target.push(Row { text: String::new(), role });
                continue;
            }
            for wrapped in wrap(raw_line, body_width) {
                target.push(Row { text: format!("{indent}{wrapped}"), role });
            }
        }
    }

    fn format_turn_header(time: &str, label: &str) -> String {
        if time.is_empty() {
            label.to_owned()
        } else {
            format!("{time}  {label}")
        }
    }

    fn subagent_summary_line(&self) -> String {
        let mut parts = Vec::new();
        let model = field(&self.task, "model", true);
        if !model.is_empty() { parts.push(format!("Model {model}")); }
        let total = self.task["stepsTotal"].as_u64().unwrap_or(0);
        if total > 0 {
            let done = self.task["stepsDone"].as_u64().unwrap_or(0);
            parts.push(format!("Steps {done}/{total}"));
        }
        let turns = self.task["turnCount"].as_u64().unwrap_or(0);
        if turns > 0 { parts.push(format!("Turns {turns}")); }
        let tools = self.task["toolCount"].as_u64().unwrap_or(0);
        if tools > 0 { parts.push(format!("Tools {tools}")); }
        let tokens = field(&self.task, "tokens", true);
        if !tokens.is_empty() { parts.push(tokens); }
        let updated = field(&self.task, "lastUpdated", true);
        if !updated.is_empty() { parts.push(format!("Updated {updated}")); }
        parts.join(" · ")
    }

    fn subagent_step_rows(&self, width: usize, max_rows: usize) -> Vec<Row> {
        let Some(steps) = self.task["steps"].as_array().filter(|items| !items.is_empty()) else {
            return Vec::new();
        };
        let mut selected: Vec<usize> = Vec::new();
        if steps.len() <= max_rows {
            selected.extend(0..steps.len());
        } else {
            let budget = max_rows.saturating_sub(1).max(1);
            let active_idx = steps.iter().position(|s| matches!(s["status"].as_str(), Some("in_progress" | "failed")))
                .unwrap_or_else(|| steps.len().saturating_sub(1));
            let half = budget / 2;
            let start = active_idx.saturating_sub(half).min(steps.len().saturating_sub(budget));
            selected.extend(start..(start + budget).min(steps.len()));
        }
        let mut rows = Vec::new();
        for idx in &selected {
            let step = &steps[*idx];
            let title = field(step, "title", true);
            if title.is_empty() { continue; }
            let (icon, role) = match step["status"].as_str() {
                Some("done") => ("✓", Role::Good),
                Some("in_progress") => ("●", Role::Accent),
                Some("failed") => ("✗", Role::Error),
                Some("skipped") => ("−", Role::Muted),
                _ => ("○", Role::Muted),
            };
            rows.push(Row { text: fit(&format!("  {icon} {title}"), width).into_owned(), role });
        }
        let hidden = steps.len().saturating_sub(selected.len());
        if hidden > 0 {
            rows.push(Row { text: fit(&format!("  … +{hidden} more steps"), width).into_owned(), role: Role::Muted });
        }
        rows
    }

    fn build_subagent(&mut self, width: usize, height: usize) {
        let summary = self.subagent_summary_line();
        let activity = field(&self.task, "currentActivity", true);
        let active_tasks: Vec<String> = self.task["activeTasks"].as_array().into_iter().flatten()
            .filter_map(|item| {
                let label = field(item, "label", true);
                if label.is_empty() { None } else { Some(label) }
            }).collect();
        let has_steps = self.task["steps"].as_array().is_some_and(|s| !s.is_empty());
        let has_progress = !summary.is_empty() || !activity.is_empty() || !active_tasks.is_empty() || has_steps;

        // Pin the compact progress summary when there is room for at least 5 activity rows below.
        let pin_header = has_progress && height >= 10;
        if pin_header {
            let max_header = (height.saturating_sub(7)).min(11).max(3);
            if !summary.is_empty() && self.header_lines.len() + 1 < max_header {
                self.header_lines.push(Row { text: fit(&summary, width).into_owned(), role: Role::Muted });
            }
            if !activity.is_empty() && self.header_lines.len() + 1 < max_header {
                self.header_lines.push(Row { text: fit(&format!("Now  {activity}"), width).into_owned(), role: Role::Accent });
            }
            if let Some(bg) = active_tasks.last() {
                if !activity.contains(bg.as_str()) && self.header_lines.len() + 1 < max_header {
                    self.header_lines.push(Row { text: fit(&format!("Bg   {bg}"), width).into_owned(), role: Role::Muted });
                }
            }
            let step_budget = max_header.saturating_sub(self.header_lines.len() + 1);
            if has_steps && step_budget > 0 {
                self.header_lines.extend(self.subagent_step_rows(width, step_budget));
            }
            if !self.header_lines.is_empty() {
                self.header_lines.push(Row { text: "─".repeat(width), role: Role::Muted });
            }
        } else if !summary.is_empty() {
            self.append(&summary, Role::Muted);
        }

        // Scrollable top details (accessible with Home or p).
        let subagent_id = field(&self.task, "subagentId", true);
        if !subagent_id.is_empty() {
            self.append(&format!("Agent  {subagent_id}"), Role::Muted);
        }
        let type_name = field(&self.task, "typeName", true);
        if !type_name.is_empty() {
            self.append(&format!("Type   {type_name}"), Role::Muted);
        }
        let cwd = field(&self.task, "cwd", true);
        if !cwd.is_empty() {
            self.append(&format!("Directory  {cwd}"), Role::Muted);
        }
        let elapsed = field(&self.task, "elapsed", true);
        if !elapsed.is_empty() {
            self.append(&format!("Elapsed  {elapsed}"), Role::Muted);
        }
        let log_file = field(&self.task, "logFile", true);
        if !log_file.is_empty() {
            self.append(&format!("Transcript  {log_file}"), Role::Muted);
        }
        let prompt = field(&self.task, "command", false);
        if !prompt.is_empty() {
            self.append("", Role::Text);
            self.append("Prompt", Role::Heading);
            self.append(&prompt, Role::Text);
        }
        if !pin_header && has_steps {
            self.append("", Role::Text);
            self.append("Steps", Role::Heading);
            let rows = self.subagent_step_rows(width, 20);
            self.lines.extend(rows);
        }
        if truthy(&self.task["truncated"]) {
            self.append("", Role::Text);
            self.append("[Earlier transcript omitted · showing recent progress]", Role::Muted);
        }
        self.append("", Role::Text);
        self.append("Conversation", Role::Heading);

        if let Some(events) = self.task["events"].as_array().filter(|items| !items.is_empty()) {
            let mut had_any_event = false;
            let mut prev_was_prose = false;
            for event in events {
                let text = field(event, "text", false);
                if text.is_empty() { continue; }
                let time = field(event, "time", true);
                let kind = event["kind"].as_str().unwrap_or("");
                match kind {
                    "message" => {
                        if had_any_event {
                            Self::push_blank_if_needed(&mut self.lines);
                        }
                        let target = field(event, "target", true);
                        let sender_label = if target.is_empty() { "Parent" } else { target.as_str() };
                        let mut body = text.trim_start();
                        let explicit_prefix = format!("← {sender_label}:");
                        if let Some(rest) = body.strip_prefix(&explicit_prefix) {
                            body = rest.trim_start();
                        } else if let Some(rest) = body.strip_prefix("← Parent:") {
                            body = rest.trim_start();
                        } else if let Some(rest) = body.strip_prefix("← ") {
                            body = rest.trim_start();
                        } else if let Some(rest) = body.strip_prefix("←") {
                            body = rest.trim_start();
                        } else if let Some(rest) = body.strip_prefix("▸ ") {
                            body = rest.trim_start();
                        }
                        let header = Self::format_turn_header(&time, &format!("← {sender_label}"));
                        Self::append_to(&mut self.lines, width, &header, Role::Heading);
                        if !body.is_empty() {
                            Self::append_indented_block(&mut self.lines, width, body, Role::Text);
                        }
                        prev_was_prose = true;
                        had_any_event = true;
                    }
                    "reply" | "report" => {
                        if had_any_event {
                            Self::push_blank_if_needed(&mut self.lines);
                        }
                        let body = text.trim_start();
                        let body = body.strip_prefix("▸ ").or_else(|| body.strip_prefix('▸')).unwrap_or(body).trim_start();
                        let (label, header_role) = if kind == "report" {
                            let target = field(event, "target", true);
                            let dest = if target.is_empty() { "Parent" } else { target.as_str() };
                            (format!("▸ Subagent → {dest}"), Role::Good)
                        } else {
                            ("▸ Subagent".to_owned(), Role::Heading)
                        };
                        let header = Self::format_turn_header(&time, &label);
                        Self::append_to(&mut self.lines, width, &header, header_role);
                        if !body.is_empty() {
                            Self::append_indented_block(&mut self.lines, width, body, Role::Text);
                        }
                        prev_was_prose = true;
                        had_any_event = true;
                    }
                    "thinking" => {
                        let body = text.trim_start();
                        let body = body.strip_prefix("💭 ").or_else(|| body.strip_prefix('💭')).unwrap_or(body).trim_start();
                        if body.is_empty() {
                            continue;
                        }
                        if !body.contains('\n') && UnicodeWidthStr::width(body) + 14 <= width {
                            if prev_was_prose {
                                Self::push_blank_if_needed(&mut self.lines);
                            }
                            let line = Self::format_turn_header(&time, &format!("💭 {body}"));
                            Self::append_to(&mut self.lines, width, &line, Role::Muted);
                            prev_was_prose = false;
                        } else {
                            if had_any_event {
                                Self::push_blank_if_needed(&mut self.lines);
                            }
                            let header = Self::format_turn_header(&time, "💭 Thinking");
                            Self::append_to(&mut self.lines, width, &header, Role::Muted);
                            Self::append_indented_block(&mut self.lines, width, body, Role::Muted);
                            prev_was_prose = true;
                        }
                        had_any_event = true;
                    }
                    _ => {
                        if prev_was_prose {
                            Self::push_blank_if_needed(&mut self.lines);
                        }
                        let role = match kind {
                            "bg" => Role::Muted,
                            "tool" | "step" => Role::Accent,
                            "ok" => Role::Good,
                            "error" => Role::Error,
                            _ => Role::Text,
                        };
                        if time.is_empty() {
                            Self::append_to(&mut self.lines, width, &text, role);
                        } else {
                            let mut iter = text.lines();
                            if let Some(first) = iter.next() {
                                Self::append_to(&mut self.lines, width, &format!("{time}  {first}"), role);
                            }
                            for rest in iter {
                                Self::append_to(&mut self.lines, width, &format!("    {rest}"), role);
                            }
                        }
                        prev_was_prose = false;
                        had_any_event = true;
                    }
                }
            }
        } else {
            let log = field(&self.task, "text", false);
            if log.is_empty() {
                let placeholder = if self.task["state"].as_str() == Some("running") {
                    "[Waiting for subagent activity…]"
                } else {
                    "[No output yet]"
                };
                self.append(placeholder, Role::Muted);
            } else {
                self.append(&log, Role::Text);
            }
        }
    }

    fn rebuild(&mut self, width: usize, height: usize) {
        if !self.dirty && self.width == width && self.height == height { return; }
        self.width = width;
        self.height = height;
        self.dirty = false;
        self.header_lines.clear();
        self.lines.clear();
        let has_details = truthy(&self.task["pid"]) || !field(&self.task, "label", true).is_empty();
        if has_details {
            if self.is_subagent() {
                self.build_subagent(width, height);
            } else {
                let kind = field(&self.task, "kind", true);
                if !kind.is_empty() {
                    self.append(&format!("Kind  {kind}"), Role::Muted);
                }
                let command = field(&self.task, "command", true);
                if !command.is_empty() {
                    self.append(&format!("Command  {command}"), Role::Text);
                }
                let cwd = field(&self.task, "cwd", true);
                if !cwd.is_empty() {
                    self.append(&format!("Directory  {cwd}"), Role::Text);
                }
                let elapsed = field(&self.task, "elapsed", true);
                if !elapsed.is_empty() {
                    self.append(&format!("Elapsed  {elapsed}"), Role::Muted);
                }
                let log_file = field(&self.task, "logFile", true);
                if !log_file.is_empty() {
                    self.append(&format!("Log  {log_file}"), Role::Muted);
                }
                if truthy(&self.task["truncated"]) {
                    self.append("[Earlier output omitted · showing recent log tail]", Role::Muted);
                }
                self.append("", Role::Text);
                let log = field(&self.task, "text", false);
                if log.is_empty() {
                    self.append("[No output yet]", Role::Muted);
                } else {
                    self.append(&log, Role::Text);
                }
            }
        }
        if truthy(&self.task["error"]) {
            self.append(&field(&self.task, "error", false), Role::Error);
        }
    }

    fn maximum(&self) -> usize { self.lines.len().saturating_sub(self.page) }

    fn move_by(&mut self, delta: isize) {
        let current = self.offset.unwrap_or_else(|| self.maximum());
        self.offset = Some(current.saturating_add_signed(delta).min(self.maximum()));
    }

    pub fn draw(&mut self, frame: &mut Frame<'_>) {
        let area = frame.area();
        self.origin = (area.x, area.y);
        let width = usize::from(area.width.saturating_sub(1));
        let height = usize::from(area.height);
        self.rebuild(width, height);
        let body_total = height.saturating_sub(2);
        let header_count = self.header_lines.len().min(body_total);
        self.page = body_total.saturating_sub(header_count);
        if area.height == 0 || width == 0 { return; }
        let buffer = frame.buffer_mut();
        let heading = Role::Text.style().add_modifier(Modifier::BOLD);
        if let Some((btn_start, btn_end)) = self.copy_button_bounds(width) {
            let title_budget = btn_start.saturating_sub(2);
            buffer.set_stringn(area.x, area.y, fit(&self.title, title_budget).as_ref(), title_budget, heading);
            let btn_style = if self.held_copy {
                Role::Heading.style().add_modifier(Modifier::REVERSED)
            } else {
                Role::Accent.style()
            };
            buffer.set_stringn(area.x + btn_start as u16, area.y, "[y Copy]", btn_end - btn_start, btn_style);
        } else {
            buffer.set_stringn(area.x, area.y, fit(&self.title, width).as_ref(), width, heading);
        }
        for (index, line) in self.header_lines.iter().take(header_count).enumerate() {
            buffer.set_stringn(area.x, area.y + 1 + index as u16, &line.text, width, line.role.style());
        }
        let body_y = area.y + 1 + header_count as u16;
        let start = self.offset.unwrap_or_else(|| self.maximum()).min(self.maximum());
        for (index, line) in self.lines.iter().skip(start).take(self.page).enumerate() {
            buffer.set_stringn(area.x, body_y + index as u16, &line.text, width, line.role.style());
        }
        if area.height >= 2 {
            let (hint, role) = if let Some(ref msg) = self.copy_notice {
                (msg.as_str(), Role::Good)
            } else if self.confirm_stop && self.can_stop() {
                ("Press x again to stop task · Esc Cancel", Role::Error)
            } else if self.confirm_kill && self.can_stop() {
                ("Press X again to force kill (SIGKILL) · Esc Cancel", Role::Error)
            } else if self.can_focus_pane() && self.can_stop() {
                ("↑↓ Scroll · f Focus · x Stop · X Kill · r Restart · Esc Close", Role::Muted)
            } else if self.can_stop() && self.can_restart() {
                ("↑↓ Scroll · y Copy · x Stop · X Kill · r Restart · Esc Close", Role::Muted)
            } else if self.can_stop() {
                ("↑↓ Scroll · y Copy · x Stop · X Kill · End Follow · Esc Close", Role::Muted)
            } else if self.can_restart() {
                ("↑↓ Scroll · y Copy · r Restart · End Follow · Esc Close", Role::Muted)
            } else if self.is_subagent() {
                ("↑↓ Scroll · p Prompt · y Copy · Y Reply · End Follow · Esc Close", Role::Muted)
            } else {
                ("↑↓ Scroll · Home Details · End Follow · Esc Close", Role::Muted)
            };
            buffer.set_stringn(area.x, area.y + area.height - 1,
                fit(hint, width).as_ref(), width, role.style());
        }
    }

    pub fn event(&mut self, event: Event) -> Option<Value> {
        match event {
            Event::Key(key) if key.kind != KeyEventKind::Release => {
                if key.code == KeyCode::Esc && (self.confirm_stop || self.confirm_kill) {
                    self.confirm_stop = false;
                    self.confirm_kill = false;
                    return None;
                }
                if key.code == KeyCode::Esc || key.code == KeyCode::Char('q') ||
                    (key.modifiers.contains(KeyModifiers::CONTROL) && matches!(key.code, KeyCode::Char('c' | 'd'))) {
                    return Some(json!({"type": "close-preview"}));
                }
                if key.code == KeyCode::Char('x') && key.modifiers.is_empty() && self.can_stop() {
                    self.confirm_kill = false;
                    if self.confirm_stop {
                        self.confirm_stop = false;
                        if let Some(id) = self.task["id"].as_str() {
                            return Some(json!({"type": "stop-task", "id": id}));
                        }
                    } else {
                        self.confirm_stop = true;
                    }
                    self.copy_notice = None;
                    return None;
                }
                if key.code == KeyCode::Char('X')
                    && !key.modifiers.contains(KeyModifiers::CONTROL)
                    && !key.modifiers.intersects(KeyModifiers::ALT | KeyModifiers::SUPER | KeyModifiers::HYPER | KeyModifiers::META)
                    && self.can_stop()
                {
                    self.confirm_stop = false;
                    if self.confirm_kill {
                        self.confirm_kill = false;
                        if let Some(id) = self.task["id"].as_str() {
                            return Some(json!({"type": "stop-task", "id": id, "force": true}));
                        }
                    } else {
                        self.confirm_kill = true;
                    }
                    self.copy_notice = None;
                    return None;
                }
                if key.code == KeyCode::Char('r') && key.modifiers.is_empty() && self.can_restart() {
                    self.confirm_stop = false;
                    self.confirm_kill = false;
                    self.copy_notice = None;
                    if let Some(id) = self.task["id"].as_str() {
                        return Some(json!({"type": "restart-task", "id": id}));
                    }
                }
                if key.code == KeyCode::Char('f') && key.modifiers.is_empty() && self.can_focus_pane() {
                    self.confirm_stop = false;
                    self.confirm_kill = false;
                    self.copy_notice = None;
                    if let Some(id) = self.task["id"].as_str() {
                        return Some(json!({"type": "focus-script-pane", "id": id}));
                    }
                }
                if !key.modifiers.contains(KeyModifiers::CONTROL)
                    && !key.modifiers.intersects(KeyModifiers::ALT | KeyModifiers::SUPER | KeyModifiers::HYPER | KeyModifiers::META)
                {
                    match key.code {
                        KeyCode::Char('y') => {
                            self.confirm_stop = false;
                            self.confirm_kill = false;
                            self.held_copy = false;
                            self.trigger_copy(false);
                            return None;
                        }
                        KeyCode::Char('Y') => {
                            self.confirm_stop = false;
                            self.confirm_kill = false;
                            self.held_copy = false;
                            self.trigger_copy(true);
                            return None;
                        }
                        _ => {}
                    }
                }
                self.confirm_stop = false;
                self.confirm_kill = false;
                self.copy_notice = None;
                self.held_copy = false;
                match key.code {
                    KeyCode::Char('p') if key.modifiers.is_empty() && self.is_subagent() => {
                        self.offset = if self.offset == Some(0) { None } else { Some(0) };
                    }
                    KeyCode::Home => self.offset = Some(0),
                    KeyCode::End | KeyCode::Char('G') => self.offset = None,
                    KeyCode::Up | KeyCode::Char('k') => self.move_by(-1),
                    KeyCode::Down | KeyCode::Char('j') => self.move_by(1),
                    KeyCode::PageUp => self.move_by(-(self.page.saturating_sub(1).max(1) as isize)),
                    KeyCode::PageDown => self.move_by(self.page.saturating_sub(1).max(1) as isize),
                    _ => {}
                }
            }
            Event::Mouse(mouse) => {
                let local_x = mouse.column.checked_sub(self.origin.0).map(usize::from);
                let local_y = mouse.row.checked_sub(self.origin.1).map(usize::from);
                let in_copy_btn = local_y == Some(0)
                    && local_x.zip(self.copy_button_bounds(self.width))
                        .is_some_and(|(col, (start, end))| col >= start && col < end);
                match mouse.kind {
                    MouseEventKind::Down(MouseButton::Left) => {
                        self.held_copy = in_copy_btn;
                    }
                    MouseEventKind::Up(MouseButton::Left) => {
                        if self.held_copy && in_copy_btn {
                            self.trigger_copy(false);
                        }
                        self.held_copy = false;
                    }
                    MouseEventKind::Drag(_) => {
                        self.held_copy = false;
                    }
                    MouseEventKind::ScrollUp => {
                        self.copy_notice = None;
                        self.held_copy = false;
                        self.move_by(-3);
                    }
                    MouseEventKind::ScrollDown => {
                        self.copy_notice = None;
                        self.held_copy = false;
                        self.move_by(3);
                    }
                    _ => {}
                }
            }
            _ => {}
        }
        None
    }
}
