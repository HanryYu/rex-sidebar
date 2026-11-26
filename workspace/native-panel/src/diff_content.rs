use serde_json::Value;

use crate::text::{clean, clean_with_tabs};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Kind { Hunk, Add, Remove, Context, Meta }

#[derive(Debug)]
pub(super) struct DiffLine {
    pub kind: Kind,
    pub text: String,
    pub old: Option<u64>,
    pub next: Option<u64>,
}

#[derive(Debug)]
pub(super) struct DiffFile {
    pub path: String,
    pub status: char,
    pub previous: Option<String>,
    pub added: usize,
    pub removed: usize,
    pub lines: Vec<DiffLine>,
}

#[derive(Default, Debug)]
pub(super) struct Patch {
    pub intro: String,
    pub files: Vec<DiffFile>,
    pub notes: Vec<String>,
}

struct Paths { old: String, next: String }
struct Hunk { old: u64, next: u64, old_left: u64, next_left: u64, header: String }
struct Current { file: DiffFile, header: String, seen_hunk: bool, unnumbered: bool }

// Git octal escapes encode bytes, not individual Unicode code points.
fn quoted_path(value: &str) -> Option<(String, usize)> {
    if !value.starts_with('"') { return None; }
    let bytes = value.as_bytes();
    let mut path = Vec::with_capacity(value.len());
    let mut i = 1;
    while i < bytes.len() {
        match bytes[i] {
            b'"' => return Some((clean(&String::from_utf8_lossy(&path), true), i + 1)),
            b'\\' => {
                i += 1;
                let escaped = *bytes.get(i)?;
                if (b'0'..=b'7').contains(&escaped) {
                    let mut octal = 0u16;
                    let mut count = 0;
                    while count < 3 && i < bytes.len() && (b'0'..=b'7').contains(&bytes[i]) {
                        octal = octal * 8 + u16::from(bytes[i] - b'0');
                        i += 1;
                        count += 1;
                    }
                    path.push(octal as u8);
                    continue;
                }
                match escaped {
                    b'a' => path.push(7), b'b' => path.push(8), b't' => path.push(b'\t'),
                    b'n' => path.push(b'\n'), b'v' => path.push(11), b'f' => path.push(12),
                    b'r' => path.push(b'\r'), b'"' | b'\\' => path.push(escaped),
                    _ => { path.push(b'\\'); path.push(escaped); }
                }
            }
            byte => path.push(byte),
        }
        i += 1;
    }
    None
}

fn path_value(value: &str) -> String {
    match quoted_path(value) {
        Some((path, end)) if end == value.len() => path,
        _ => clean(value, true),
    }
}

fn without_prefix(path: &str) -> &str {
    let bytes = path.as_bytes();
    if bytes.len() >= 2 && b"abciw12".contains(&bytes[0]) && bytes[1] == b'/' { &path[2..] } else { path }
}

fn header_paths(value: &str) -> Option<Paths> {
    if value.starts_with('"') {
        let (old, end) = quoted_path(value)?;
        let rest = value.get(end..)?.strip_prefix(' ')?;
        if rest.is_empty() { return None; }
        let next = if rest.starts_with('"') {
            let (path, end) = quoted_path(rest)?;
            if end != rest.len() { return None; }
            path
        } else { rest.to_owned() };
        return Some(Paths { old, next });
    }
    // Ordinary paths may contain spaces. Prefer the equal old/new pair;
    // ---/+++ and rename metadata resolve otherwise ambiguous headers.
    let mut candidate = None;
    let mut count = 0;
    for (index, _) in value.match_indices(' ') {
        let rest = &value[index + 1..];
        let next = if rest.starts_with('"') {
            match quoted_path(rest) {
                Some((path, end)) if end == rest.len() => path,
                _ => continue,
            }
        } else if without_prefix(rest) != rest { rest.to_owned() } else { continue; };
        let old = &value[..index];
        if without_prefix(old) == without_prefix(&next) {
            return Some(Paths { old: old.to_owned(), next });
        }
        count += 1;
        candidate = Some(Paths { old: old.to_owned(), next });
    }
    if count == 1 { candidate } else { None }
}

fn apply_paths(file: &mut DiffFile, paths: Paths) {
    let old = if paths.old == "/dev/null" { "" } else { without_prefix(&paths.old) };
    let next = if paths.next == "/dev/null" { "" } else { without_prefix(&paths.next) };
    file.path = if next.is_empty() { old } else { next }.to_owned();
    if old.is_empty() && !next.is_empty() { file.status = 'A'; }
    else if !old.is_empty() && next.is_empty() { file.status = 'D'; }
    else if !old.is_empty() && !next.is_empty() && old != next {
        if file.status != 'C' { file.status = 'R'; }
        file.previous = Some(old.to_owned());
    }
}

fn digits(value: &str) -> bool { !value.is_empty() && value.bytes().all(|b| b.is_ascii_digit()) }

fn hunk_range(value: &str) -> Option<(&str, &str)> {
    let (start, count) = value.split_once(',').unwrap_or((value, "1"));
    if digits(start) && digits(count) { Some((start, count)) } else { None }
}

// A syntactically valid but numerically unsafe hunk still gets a visible header.
fn hunk_numbers(row: &str) -> Option<Option<[u64; 4]>> {
    let rest = row.strip_prefix("@@ -")?;
    let (old, rest) = rest.split_once(" +")?;
    let (next, _) = rest.split_once(" @@")?;
    let (old, old_count) = hunk_range(old)?;
    let (next, next_count) = hunk_range(next)?;
    let mut values = [0u64; 4];
    for (value, text) in values.iter_mut().zip([old, next, old_count, next_count]) {
        match text.parse() {
            Ok(number) => *value = number,
            Err(_) => return Some(None),
        }
    }
    const SAFE: u64 = 9_007_199_254_740_991;
    Some(if values.iter().all(|n| *n <= SAFE) && values[0] <= SAFE - values[2] && values[1] <= SAFE - values[3] {
        Some(values)
    } else { None })
}

fn omitted(row: &str) -> bool {
    row.starts_with('[') && (row.contains("截断") || row.contains("省略") || {
        let lower = row.to_ascii_lowercase(); lower.contains("truncat") || lower.contains("omitt")
    })
}

fn bookkeeping(row: &str) -> bool {
    if let Some(rest) = row.strip_prefix("index ") {
        let (hashes, mode) = rest.split_once(' ').map_or((rest, None), |(a, b)| (a, Some(b)));
        if let Some((a, b)) = hashes.split_once("..") {
            let hex = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_hexdigit());
            if hex(a) && hex(b) && mode.is_none_or(digits) { return true; }
        }
    }
    ["similarity index ", "dissimilarity index "].iter().any(|prefix| {
        row.strip_prefix(*prefix).and_then(|s| s.strip_suffix('%')).is_some_and(digits)
    })
}

fn binary_payload(row: &str) -> bool {
    let bytes = row.as_bytes();
    let Some(first) = bytes.first().copied().filter(u8::is_ascii_alphabetic) else { return false; };
    let size = usize::from(first - if first <= b'Z' { 64 } else { 70 });
    bytes.len() == 1 + 5 * size.div_ceil(4) && bytes[1..].iter().all(|b| {
        b.is_ascii_alphanumeric() || b"!#$%&()*+-;<=>?@^_`{|}~".contains(b)
    })
}

#[derive(Default)]
struct Parser { patch: Patch, current: Option<Current>, hunk: Option<Hunk>, binary: bool }

impl Parser {
    fn end_hunk(&mut self) {
        if let Some(hunk) = self.hunk.take() {
            if hunk.old_left != 0 || hunk.next_left != 0 {
                let path = self.current.as_ref().map(|c| c.file.path.as_str()).filter(|p| !p.is_empty()).unwrap_or("补丁");
                self.patch.notes.push(format!("{path}: {}（内容不完整，缺少旧行 {} / 新行 {}）", hunk.header, hunk.old_left, hunk.next_left));
            }
        }
    }

    fn finish(&mut self) {
        self.end_hunk();
        if let Some(current) = self.current.take() {
            if !current.file.path.is_empty() { self.patch.files.push(current.file); }
            else {
                if !current.header.is_empty() { self.patch.notes.push(current.header); }
                for line in current.file.lines {
                    let prefix = match line.kind { Kind::Add => "+", Kind::Remove => "-", Kind::Context => " ", _ => "" };
                    self.patch.notes.push(format!("{prefix}{}", line.text));
                }
            }
        }
        self.binary = false;
    }

    fn start(&mut self, header: &str, paths: Option<Paths>) {
        self.finish();
        let mut file = DiffFile { path: String::new(), status: 'M', previous: None, added: 0, removed: 0, lines: Vec::new() };
        if let Some(paths) = paths { apply_paths(&mut file, paths); }
        self.current = Some(Current { file, header: header.to_owned(), seen_hunk: false, unnumbered: false });
    }

    fn meta(&mut self, text: &str) {
        self.current.as_mut().unwrap().file.lines.push(DiffLine { kind: Kind::Meta, text: text.to_owned(), old: None, next: None });
    }

    fn incomplete_numbering(&mut self) {
        let current = self.current.as_mut().unwrap();
        if !current.unnumbered {
            let path = if current.file.path.is_empty() { "补丁" } else { &current.file.path };
            self.patch.notes.push(format!("{path}: 存在无法匹配 hunk 范围的内容行；仅统计可见内容"));
            current.unnumbered = true;
        }
    }

    fn content(&mut self, row: &str) {
        let kind = match row.as_bytes()[0] { b'+' => Kind::Add, b'-' => Kind::Remove, _ => Kind::Context };
        let mut line = DiffLine { kind, text: row[1..].to_owned(), old: None, next: None };
        let mut incomplete = self.hunk.is_none();
        if let Some(hunk) = self.hunk.as_mut() {
            if kind != Kind::Add {
                if hunk.old_left > 0 { line.old = Some(hunk.old); hunk.old += 1; hunk.old_left -= 1; }
                else { incomplete = true; }
            }
            if kind != Kind::Remove {
                if hunk.next_left > 0 { line.next = Some(hunk.next); hunk.next += 1; hunk.next_left -= 1; }
                else { incomplete = true; }
            }
        }
        if incomplete { self.incomplete_numbering(); }
        let file = &mut self.current.as_mut().unwrap().file;
        if kind == Kind::Add { file.added += 1; }
        if kind == Kind::Remove { file.removed += 1; }
        file.lines.push(line);
    }
}

pub(super) fn parse_diff(value: &Value) -> Patch {
    let scalar;
    let raw = match value {
        Value::String(s) => s.as_str(), Value::Null => "",
        Value::Bool(_) | Value::Number(_) => { scalar = value.to_string(); &scalar }
        Value::Array(_) | Value::Object(_) => "",
    };
    let text = clean_with_tabs(raw);
    let rows: Vec<&str> = text.split('\n').collect();
    let mut parser = Parser::default();
    let mut untracked = false;
    let mut i = 0;
    while i < rows.len() {
        let row = rows[i];
        i += 1;
        if row == "相对 HEAD（暂存 + 未暂存）" || row == "HEAD 尚不存在；相对空树（暂存 + 未暂存）" {
            parser.finish();
            if !parser.patch.intro.is_empty() { parser.patch.intro.push('\n'); }
            parser.patch.intro.push_str(row);
            continue;
        }
        let untracked_header = row.strip_prefix("未跟踪文件").and_then(|s| s.strip_suffix(':').or_else(|| s.strip_suffix('：')))
            .is_some_and(|s| s.is_empty() || s.starts_with('（') && s.ends_with('）'));
        if untracked_header { parser.finish(); untracked = true; continue; }
        if untracked && row.starts_with("  ") && row.len() > 2 {
            parser.patch.files.push(DiffFile { path: row[2..].to_owned(), status: '?', previous: None, added: 0, removed: 0, lines: Vec::new() });
            continue;
        }
        if omitted(row) { parser.end_hunk(); parser.patch.notes.push(row.to_owned()); continue; }
        if let Some(header) = row.strip_prefix("diff --git ") {
            untracked = false;
            parser.start(row, header_paths(header));
            continue;
        }
        if untracked { if !row.is_empty() { parser.patch.notes.push(row.to_owned()); } continue; }
        if let Some(numbers) = hunk_numbers(row).filter(|_| parser.current.is_some()) {
            parser.end_hunk();
            parser.current.as_mut().unwrap().seen_hunk = true;
            parser.current.as_mut().unwrap().file.lines.push(DiffLine { kind: Kind::Hunk, text: row.to_owned(), old: None, next: None });
            if let Some([old, next, old_left, next_left]) = numbers {
                parser.hunk = Some(Hunk { old, next, old_left, next_left, header: row.to_owned() });
            } else { parser.incomplete_numbering(); }
            parser.binary = false;
            continue;
        }
        if parser.current.is_some() && row.starts_with("\\ No newline at end of file") { parser.meta(&row[2..]); continue; }
        if row.starts_with("--- ") && rows.get(i).is_some_and(|r| r.starts_with("+++ ")) &&
            (parser.current.as_ref().is_none_or(|c| !c.seen_hunk) || parser.hunk.as_ref().is_some_and(|h| h.old_left == 0 && h.next_left == 0)) {
            let paths = Paths {
                old: path_value(row[4..].split('\t').next().unwrap_or_default()),
                next: path_value(rows[i][4..].split('\t').next().unwrap_or_default()),
            };
            i += 1;
            if parser.current.as_ref().is_none_or(|c| c.seen_hunk) { parser.start("", Some(paths)); }
            else { apply_paths(&mut parser.current.as_mut().unwrap().file, paths); }
            continue;
        }
        let prefixed = row.starts_with([' ', '+', '-']);
        if parser.current.is_some() && parser.hunk.is_some() && prefixed { parser.content(row); continue; }
        if parser.current.is_none() { if !row.is_empty() { parser.patch.notes.push(row.to_owned()); } continue; }
        let mode = ["new file mode ", "deleted file mode ", "old mode ", "new mode "].iter()
            .any(|prefix| row.strip_prefix(*prefix).is_some_and(digits));
        if mode {
            parser.end_hunk();
            if row.starts_with("new file") { parser.current.as_mut().unwrap().file.status = 'A'; }
            if row.starts_with("deleted file") { parser.current.as_mut().unwrap().file.status = 'D'; }
            parser.meta(row);
        } else if let Some((operation, rest)) = row.split_once(' ').filter(|(op, _)| *op == "rename" || *op == "copy")
            .filter(|(_, rest)| rest.starts_with("from ") || rest.starts_with("to ")) {
            parser.end_hunk();
            let (direction, value) = rest.split_once(' ').unwrap();
            let path = path_value(value);
            let current = parser.current.as_mut().unwrap();
            current.file.status = if operation == "copy" { 'C' } else { 'R' };
            if direction == "from" { current.file.previous = Some(path.clone()); } else { current.file.path = path.clone(); }
            parser.meta(&format!("{operation} {direction} {path}"));
        } else if bookkeeping(row) {
            // Hashes and similarity bookkeeping are not readable patch content.
        } else if row == "GIT binary patch" || row.starts_with("Binary files ") && row.ends_with(" differ") {
            parser.end_hunk();
            parser.meta(if row == "GIT binary patch" { "二进制补丁（不展开正文）" } else { row });
            parser.binary = row == "GIT binary patch";
        } else if parser.binary && (row.is_empty() || binary_payload(row) || ["literal ", "delta "].iter().any(|p| row.strip_prefix(*p).is_some_and(digits))) {
            // The base85 body is machine data, never source text.
        } else if row.starts_with("@@") {
            parser.end_hunk();
            parser.current.as_mut().unwrap().seen_hunk = true;
            parser.meta(row);
            parser.incomplete_numbering();
        } else if parser.current.as_ref().unwrap().seen_hunk && prefixed {
            parser.content(row);
        } else {
            parser.end_hunk();
            if !row.is_empty() { parser.patch.notes.push(row.to_owned()); }
        }
    }
    parser.finish();
    for file in &mut parser.patch.files {
        file.path = clean(&file.path, true);
        if let Some(previous) = &mut file.previous { *previous = clean(previous, true); }
        for line in &mut file.lines { line.text = clean(&line.text, false); }
    }
    for note in &mut parser.patch.notes { *note = clean(note, false); }
    parser.patch
}
