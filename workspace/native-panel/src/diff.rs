use crossterm::event::{Event, KeyCode, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind};
use ratatui::{layout::Rect, style::{Color, Modifier, Style}, Frame};
use serde_json::{json, Value};
use unicode_width::UnicodeWidthStr;

use crate::diff_content::{parse_diff, DiffFile, Kind, Patch};
use crate::text::{clean, fit, wrap};

#[derive(Clone, Copy)]
enum Role { Text, Muted, Accent, Selected, Error, Good, Heading, Project }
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

#[derive(Clone, Copy)]
enum Surface { Add, Remove }
struct Part { text: String, role: Role, surface: Option<Surface> }
struct Row { parts: Vec<Part> }
impl Row {
    fn plain(text: impl Into<String>, role: Role) -> Self {
        Self { parts: vec![Part { text: text.into(), role, surface: None }] }
    }
    fn stat(label: &str, role: Role, added: usize, removed: usize, width: usize) -> Self {
        let good = format!("+{added}");
        let bad = format!("−{removed}");
        let size = good.width() + bad.width() + 2;
        if label.width() + size + 2 > width { return Self::plain(fit(label, width).into_owned(), role); }
        Self { parts: vec![
            Part { text: padded(label, width - size), role, surface: None },
            Part { text: good, role: Role::Good, surface: None },
            Part { text: "  ".into(), role: Role::Muted, surface: None },
            Part { text: bad, role: Role::Error, surface: None },
        ] }
    }
}

fn padded(value: &str, width: usize) -> String { format!("{value}{}", " ".repeat(width.saturating_sub(value.width()))) }
fn append(rows: &mut Vec<Row>, text: &str, width: usize, role: Role) {
    rows.extend(wrap(text, width).into_iter().map(|row| Row::plain(row, role)));
}

fn body_rows(file: Option<&DiffFile>, width: usize) -> (Vec<Row>, Vec<usize>) {
    let mut rows = Vec::new();
    let mut hunks = Vec::new();
    let Some(file) = file else { return (rows, hunks); };
    if let Some(previous) = file.previous.as_ref().filter(|p| **p != file.path) {
        append(&mut rows, &format!("From {previous}"), width, Role::Muted);
    }
    if file.status == '?' { append(&mut rows, "Untracked file · contents not shown", width, Role::Muted); }
    let max_number = file.lines.iter().flat_map(|line| [line.old, line.next]).flatten().max().unwrap_or(0);
    let digits = max_number.to_string().len();
    let columns = if width >= 2 * digits + 22 { 2 } else if width >= digits + 14 { 1 } else { 0 };
    let marker_width = if width >= 8 { 3 } else if width >= 4 { 2 } else { 1 };
    let gutter = if columns > 0 { digits * columns + columns + 2 } else { 0 };
    let content_width = width.saturating_sub(gutter + marker_width).max(1);
    for line in &file.lines {
        if line.kind == Kind::Hunk {
            if !hunks.is_empty() { rows.push(Row::plain("", Role::Text)); }
            hunks.push(rows.len());
            let label = if let Some((range, context)) = line.text.strip_prefix("@@").and_then(|s| s.split_once("@@")) {
                let context = context.trim();
                format!("── {}{}{}", range.trim(), if context.is_empty() { "" } else { "  " }, context)
            } else { format!("── {}", line.text) };
            append(&mut rows, &label, width, Role::Accent);
            continue;
        }
        if line.kind == Kind::Meta { append(&mut rows, &format!("  {}", line.text), width, Role::Muted); continue; }
        let surface = match line.kind { Kind::Add => Some(Surface::Add), Kind::Remove => Some(Surface::Remove), _ => None };
        let sign = match line.kind { Kind::Add => "+", Kind::Remove => "−", _ => " " };
        let role = match line.kind { Kind::Add => Role::Good, Kind::Remove => Role::Error, _ => Role::Text };
        let number = |n: Option<u64>| format!("{:>digits$}", n.map(|v| v.to_string()).unwrap_or_default());
        let nums = match columns {
            2 => format!("{} {}  │", number(line.old), number(line.next)),
            1 => format!("{}  │", number(line.next.or(line.old))),
            _ => String::new(),
        };
        for (index, code) in wrap(&line.text, content_width).into_iter().enumerate() {
            let marker = if index == 0 { sign } else { "↳" };
            let rail = if columns == 0 { String::new() } else if index == 0 { nums.clone() } else { format!("{}│", " ".repeat(gutter - 1)) };
            let prefix = match marker_width { 3 => format!(" {marker} "), 2 => format!(" {marker}"), _ => marker.into() };
            rows.push(Row { parts: vec![
                Part { text: rail, role: Role::Muted, surface: None },
                Part { text: prefix, role, surface },
                Part { text: code, role: Role::Text, surface },
            ] });
        }
    }
    (rows, hunks)
}

pub(super) struct Diff {
    patch: Patch,
    title: String,
    error: String,
    loaded: bool,
    partial: bool,
    added: usize,
    removed: usize,
    selected: usize,
    rail_start: usize,
    rail_height: usize,
    rail_width: usize,
    body_top: usize,
    held: Option<usize>,
    top: usize,
    page: usize,
    cached_width: Option<usize>,
    rows: Vec<Row>,
    hunks: Vec<usize>,
    add_surface: Option<Color>,
    remove_surface: Option<Color>,
    origin: (u16, u16),
    pending_copy: Option<String>,
    notice: String,
}

impl Diff {
    pub(super) fn new() -> Self {
        Self { patch: Patch::default(), title: "Changes".into(), error: String::new(), loaded: false,
            partial: false, added: 0, removed: 0, selected: 0, rail_start: 0, rail_height: 0, rail_width: 0,
            body_top: 0, held: None, top: 0, page: 1, cached_width: None, rows: Vec::new(), hunks: Vec::new(),
            add_surface: None, remove_surface: None, origin: (0, 0), pending_copy: None, notice: String::new() }
    }

    pub(super) fn take_copy(&mut self) -> Option<String> {
        self.pending_copy.take()
    }

    fn selected_diff_text(&self) -> Option<String> {
        if let Some(file) = self.patch.files.get(self.selected) {
            let mut out = vec![format!("{} {}", file.status, file.path)];
            if let Some(previous) = file.previous.as_ref().filter(|p| **p != file.path) {
                out.push(format!("From {previous}"));
            }
            for line in &file.lines {
                match line.kind {
                    Kind::Hunk | Kind::Meta => out.push(line.text.clone()),
                    Kind::Add => out.push(format!("+{}", line.text)),
                    Kind::Remove => out.push(format!("-{}", line.text)),
                    Kind::Context => out.push(format!(" {}", line.text)),
                }
            }
            return Some(out.join("\n"));
        }
        (!self.error.is_empty()).then(|| self.error.clone())
    }

    pub(super) fn receive(&mut self, snapshot: Value) {
        self.title = clean(snapshot.get("title").and_then(Value::as_str).unwrap_or_default(), true);
        if self.title.is_empty() { self.title.push_str("Changes"); }
        self.patch = parse_diff(snapshot.get("text").unwrap_or(&Value::Null));
        self.partial = self.patch.notes.iter().any(|note| note.contains("截断") || note.to_ascii_lowercase().contains("truncat"));
        self.added = self.patch.files.iter().map(|file| file.added).sum();
        self.removed = self.patch.files.iter().map(|file| file.removed).sum();
        self.error.clear();
        self.loaded = true;
        self.select(0);
        self.rail_start = 0;
        self.held = None;
    }

    pub(super) fn report(&mut self, message: &str, error: bool) {
        if error { self.error = clean(message, true); self.cached_width = None; }
    }

    pub(super) fn set_surface(&mut self, add: Option<Color>, remove: Option<Color>) {
        self.add_surface = add;
        self.remove_surface = remove;
    }

    fn select(&mut self, index: usize) {
        self.selected = index.min(self.patch.files.len().saturating_sub(1));
        self.top = 0;
        self.cached_width = None;
        if self.selected < self.rail_start { self.rail_start = self.selected; }
        else if self.rail_height > 0 && self.selected >= self.rail_start + self.rail_height {
            self.rail_start = self.selected - self.rail_height + 1;
        }
    }

    fn maximum(&self) -> usize { self.rows.len().saturating_sub(self.page) }
    fn move_by(&mut self, delta: isize) { self.top = self.top.saturating_add_signed(delta).min(self.maximum().max(self.top)); }

    fn prepare(&mut self, width: usize, height: usize) -> (Vec<Row>, bool, usize) {
        let files = &self.patch.files;
        let count = if !files.is_empty() {
            format!("  {}{} {}", files.len(), if self.partial { "+" } else { "" }, if files.len() == 1 && !self.partial { "file" } else { "files" })
        } else if self.partial { "  Partial diff".into() } else { String::new() };
        let label = format!("▌ {}{count}", self.title);
        let mut header = vec![if !files.is_empty() && !self.partial { Row::stat(&label, Role::Project, self.added, self.removed, width) }
            else { Row::plain(fit(&label, width).into_owned(), Role::Project) }];
        if height >= 7 && !self.patch.intro.is_empty() {
            let base = if self.patch.intro.starts_with("相对 HEAD") { "HEAD · staged + unstaged" }
                else if self.patch.intro.starts_with("HEAD 尚不存在") { "Empty tree · staged + unstaged" } else { &self.patch.intro };
            header.push(Row::plain(fit(&format!("  {base}"), width).into_owned(), Role::Muted));
        }
        if height >= 9 { header.push(Row::plain("─".repeat(width), Role::Muted)); }
        let footer = height.saturating_sub(header.len()) > 2;
        let old_rail_width = self.rail_width;
        self.rail_width = if width >= 96 && files.len() > 1 && height.saturating_sub(header.len()) >= 5 { 32.min(width / 3) } else { 0 };
        let pane = width.saturating_sub(if self.rail_width > 0 { self.rail_width + 2 } else { 0 });
        if height.saturating_sub(header.len()) > 1 {
            if let Some(file) = files.get(self.selected) {
                let label = format!("{}  {}", file.status, file.path);
                let titles = wrap(&label, pane);
                let max_title = height.saturating_sub(header.len() + if footer { 2 } else { 1 }).max(1);
                for (index, title) in titles.iter().take(max_title).enumerate() {
                    let row = if titles.len() == 1 && file.status != '?' {
                        Row::stat(&label, Role::Heading, file.added, file.removed, pane)
                    } else {
                        Row::plain(if index == max_title - 1 && titles.len() > max_title {
                            fit(&format!("{title}…"), pane).into_owned()
                        } else { title.clone() }, Role::Heading)
                    };
                    if self.rail_width > 0 {
                        let mut parts = vec![Part { text: padded(if index == 0 { " Files" } else { "" }, self.rail_width), role: Role::Heading, surface: None },
                            Part { text: "│ ".into(), role: Role::Muted, surface: None }];
                        parts.extend(row.parts);
                        header.push(Row { parts });
                    } else { header.push(row); }
                }
            }
        }
        self.body_top = header.len();
        self.page = height.saturating_sub(self.body_top + usize::from(footer));
        self.rail_height = if self.rail_width > 0 { self.page } else { 0 };
        if old_rail_width == 0 && self.rail_height > 0 && self.selected >= self.rail_height { self.rail_start = self.selected - self.rail_height + 1; }
        self.rail_start = self.rail_start.min(files.len().saturating_sub(self.rail_height));
        if self.cached_width != Some(pane) {
            self.cached_width = Some(pane);
            (self.rows, self.hunks) = body_rows(files.get(self.selected), pane);
            if !self.error.is_empty() || files.get(self.selected).is_none() || self.selected == files.len().saturating_sub(1) && !self.patch.notes.is_empty() {
                if !self.rows.is_empty() { self.rows.push(Row::plain("", Role::Text)); }
                if !self.error.is_empty() { append(&mut self.rows, &self.error, pane, Role::Error); }
                else if !self.patch.notes.is_empty() { for note in &self.patch.notes { append(&mut self.rows, note, pane, Role::Muted); } }
                else { append(&mut self.rows, if self.loaded { "No changes" } else { "Loading changes…" }, pane, Role::Muted); }
            }
        }
        (header, footer, pane)
    }

    fn draw_row(&self, frame: &mut Frame<'_>, row: &Row, x: u16, y: u16, width: usize) {
        let buffer = frame.buffer_mut();
        let mut used = 0;
        for part in &row.parts {
            if used >= width { break; }
            let mut style = part.role.style();
            let surface = match part.surface { Some(Surface::Add) => self.add_surface, Some(Surface::Remove) => self.remove_surface, None => None };
            if let Some(bg) = surface {
                style = style.bg(bg);
                buffer.set_style(Rect::new(x + used as u16, y, (width - used) as u16, 1), Style::default().bg(bg));
            }
            buffer.set_stringn(x + used as u16, y, &part.text, width - used, style);
            used += part.text.width().min(width - used);
        }
    }

    pub(super) fn draw(&mut self, frame: &mut Frame<'_>) {
        let area = frame.area();
        self.origin = (area.x, area.y);
        let width = usize::from(area.width.saturating_sub(1));
        let height = usize::from(area.height);
        if height == 0 || width == 0 { return; }
        frame.buffer_mut().set_style(Rect::new(area.x, area.y, width as u16, area.height), Role::Text.style());
        let (header, footer, pane) = self.prepare(width, height);
        for (index, row) in header.iter().enumerate().take(height) { self.draw_row(frame, row, area.x, area.y + index as u16, width); }
        let start = self.top.min(self.rows.len().saturating_sub(1));
        for index in 0..self.page {
            let y = area.y + (self.body_top + index) as u16;
            let mut x = area.x;
            if self.rail_width > 0 {
                let file_index = self.rail_start + index;
                let label = self.patch.files.get(file_index).map(|file| format!("{} {} {}", if file_index == self.selected { '›' } else { ' ' }, file.status, file.path)).unwrap_or_default();
                let rail = Row { parts: vec![
                    Part { text: padded(&fit(&label, self.rail_width - 1), self.rail_width), role: if file_index == self.selected { Role::Selected } else { Role::Text }, surface: None },
                    Part { text: "│ ".into(), role: Role::Muted, surface: None },
                ] };
                self.draw_row(frame, &rail, x, y, self.rail_width + 2);
                x += (self.rail_width + 2) as u16;
            }
            if let Some(row) = self.rows.get(start + index) { self.draw_row(frame, row, x, y, pane); }
        }
        if footer {
            if !self.notice.is_empty() {
                self.draw_row(frame, &Row::plain(fit(&format!(" {}", self.notice), width).into_owned(), Role::Good), area.x, area.y + area.height - 1, width);
            } else {
                let wide = width >= 56;
                let mut hints = vec![if wide { "↑↓ Scroll" } else { "↑↓" }];
                if !self.hunks.is_empty() { hints.push(if wide { "n/N Hunk" } else { "n/N" }); }
                if self.patch.files.len() > 1 { hints.push(if wide { "[ ] File" } else { "[ ]" }); }
                hints.push(if wide { "Esc Close" } else { "Esc" });
                self.draw_row(frame, &Row::plain(fit(&format!(" {}", hints.join("   ")), width).into_owned(), Role::Muted), area.x, area.y + area.height - 1, width);
            }
        }
    }

    pub(super) fn event(&mut self, event: Event) -> Option<Value> {
        match event {
            Event::Key(key) if key.kind != KeyEventKind::Release => {
                let control = key.modifiers.contains(KeyModifiers::CONTROL);
                if key.code == KeyCode::Esc || key.code == KeyCode::Char('q') || control && matches!(key.code, KeyCode::Char('c' | 'd')) {
                    return Some(json!({"type":"close-preview"}));
                }
                if control { return None; }
                self.held = None;
                if key.code == KeyCode::Char('y') {
                    if let Some(text) = self.selected_diff_text() {
                        self.pending_copy = Some(text);
                        self.notice = "✓ Copied file diff to clipboard".into();
                    }
                    return None;
                }
                self.notice.clear();
                match key.code {
                    KeyCode::Home | KeyCode::Char('g') => self.top = 0,
                    KeyCode::End | KeyCode::Char('G') => self.top = self.maximum(),
                    KeyCode::Up | KeyCode::Char('k') => self.move_by(-1),
                    KeyCode::Down | KeyCode::Char('j') => self.move_by(1),
                    KeyCode::PageUp => self.move_by(-(self.page.saturating_sub(1).max(1) as isize)),
                    KeyCode::PageDown => self.move_by(self.page.saturating_sub(1).max(1) as isize),
                    KeyCode::Char('[') if self.selected > 0 => self.select(self.selected - 1),
                    KeyCode::Char(']') if self.selected + 1 < self.patch.files.len() => self.select(self.selected + 1),
                    KeyCode::Char('n') => { if let Some(row) = self.hunks.iter().find(|row| **row > self.top) { self.top = *row; } }
                    KeyCode::Char('N') => { if let Some(row) = self.hunks.iter().rev().find(|row| **row < self.top) { self.top = *row; } }
                    _ => {}
                }
            }
            Event::Mouse(mouse) => {
                self.notice.clear();
                let x = usize::from(mouse.column.saturating_sub(self.origin.0));
                let y = usize::from(mouse.row.saturating_sub(self.origin.1));
                let row = y.checked_sub(self.body_top);
                let in_rail = mouse.column >= self.origin.0 && mouse.row >= self.origin.1 && x < self.rail_width && row.is_some_and(|row| row < self.rail_height);
                let index = if in_rail { row.map(|row| self.rail_start + row) } else { None };
                match mouse.kind {
                    MouseEventKind::Down(MouseButton::Left) => self.held = index,
                    MouseEventKind::Up(MouseButton::Left) => {
                        if let Some(index) = index.filter(|index| Some(*index) == self.held && *index < self.patch.files.len() && *index != self.selected) { self.select(index); }
                        self.held = None;
                    }
                    MouseEventKind::Drag(_) => self.held = None,
                    MouseEventKind::ScrollUp | MouseEventKind::ScrollDown => {
                        self.held = None;
                        let delta = if mouse.kind == MouseEventKind::ScrollUp { -3 } else { 3 };
                        if in_rail { self.rail_start = self.rail_start.saturating_add_signed(delta).min(self.patch.files.len().saturating_sub(self.rail_height)); }
                        else { self.move_by(delta); }
                    }
                    _ => {}
                }
            }
            _ => {}
        }
        None
    }
}
