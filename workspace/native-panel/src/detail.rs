use crossterm::event::{Event, KeyCode, KeyEventKind, KeyModifiers, MouseEventKind};
use ratatui::{style::{Color, Modifier, Style}, Frame};
use serde_json::{json, Value};

use crate::text::{clean, fit, wrap};

#[cfg(test)]
#[path = "detail_tests.rs"]
mod tests;

#[derive(Clone, Copy)]
enum Role { Text, Muted, Error }

impl Role {
    fn style(self) -> Style {
        let base = Style::default().fg(Color::Reset).bg(Color::Reset);
        match self {
            Self::Text => base,
            Self::Muted => base.fg(Color::Indexed(8)),
            Self::Error => base.fg(Color::Indexed(1)),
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
    lines: Vec<Row>,
    width: usize,
    dirty: bool,
    page: usize,
    // None follows the tail. An explicit offset remains anchored when logs arrive.
    offset: Option<usize>,
    confirm_stop: bool,
}

impl Detail {
    pub fn new() -> Self {
        Self {
            task: Value::Null,
            title: "Task".to_owned(),
            lines: Vec::new(),
            width: 0,
            dirty: true,
            page: 1,
            offset: None,
            confirm_stop: false,
        }
    }

    fn can_stop(&self) -> bool {
        self.task["stoppable"] == Value::Bool(true)
            && self.task["state"].as_str() == Some("running")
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
            if !kind.is_empty() {
                format!("{label} · {kind} · {state}")
            } else {
                format!("{label} · {state}")
            }
        } else {
            "Task".to_owned()
        };
        self.task = task;
        if !self.can_stop() {
            self.confirm_stop = false;
        }
        self.dirty = true;
    }

    pub fn report(&mut self, message: &str, error: bool) {
        if error { self.receive(json!({"task": {"error": message}})); }
    }

    fn append(&mut self, text: &str, role: Role) {
        self.lines.extend(wrap(text, self.width).into_iter().map(|text| Row { text, role }));
    }

    fn rebuild(&mut self, width: usize) {
        if !self.dirty && self.width == width { return; }
        self.width = width;
        self.dirty = false;
        self.lines.clear();
        let has_details = truthy(&self.task["pid"]) || !field(&self.task, "label", true).is_empty();
        if has_details {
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
        self.page = usize::from(area.height.saturating_sub(2));
        let width = usize::from(area.width.saturating_sub(1));
        self.rebuild(width);
        if area.height == 0 || width == 0 { return; }
        let buffer = frame.buffer_mut();
        let heading = Role::Text.style().add_modifier(Modifier::BOLD);
        buffer.set_stringn(area.x, area.y, fit(&self.title, width).as_ref(), width, heading);
        let start = self.offset.unwrap_or_else(|| self.maximum()).min(self.maximum());
        for (index, line) in self.lines.iter().skip(start).take(self.page).enumerate() {
            buffer.set_stringn(area.x, area.y + 1 + index as u16, &line.text, width, line.role.style());
        }
        if area.height >= 2 {
            let (hint, role) = if self.confirm_stop && self.can_stop() {
                ("Press x again to stop task · Esc Cancel", Role::Error)
            } else if self.can_stop() {
                ("↑↓ Scroll · End Follow · x Stop · Esc Close", Role::Muted)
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
                if key.code == KeyCode::Esc && self.confirm_stop {
                    self.confirm_stop = false;
                    return None;
                }
                if key.code == KeyCode::Esc || key.code == KeyCode::Char('q') ||
                    (key.modifiers.contains(KeyModifiers::CONTROL) && matches!(key.code, KeyCode::Char('c' | 'd'))) {
                    return Some(json!({"type": "close-preview"}));
                }
                if key.code == KeyCode::Char('x') && key.modifiers.is_empty() && self.can_stop() {
                    if self.confirm_stop {
                        self.confirm_stop = false;
                        if let Some(id) = self.task["id"].as_str() {
                            return Some(json!({"type": "stop-task", "id": id}));
                        }
                    } else {
                        self.confirm_stop = true;
                    }
                    return None;
                }
                self.confirm_stop = false;
                match key.code {
                    KeyCode::Home => self.offset = Some(0),
                    KeyCode::End | KeyCode::Char('G') => self.offset = None,
                    KeyCode::Up | KeyCode::Char('k') => self.move_by(-1),
                    KeyCode::Down | KeyCode::Char('j') => self.move_by(1),
                    KeyCode::PageUp => self.move_by(-(self.page.saturating_sub(1).max(1) as isize)),
                    KeyCode::PageDown => self.move_by(self.page.saturating_sub(1).max(1) as isize),
                    _ => {}
                }
            }
            Event::Mouse(mouse) => match mouse.kind {
                MouseEventKind::ScrollUp => self.move_by(-3),
                MouseEventKind::ScrollDown => self.move_by(3),
                _ => {}
            },
            _ => {}
        }
        None
    }
}
