use std::borrow::Cow;
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

/// Strip terminal sequences and directional/control characters, not Unicode graphemes.
pub(super) fn clean(value: &str, single_line: bool) -> String {
    sanitize(value, single_line, false)
}

/// Git uses literal tabs as filename delimiters in unified headers.
pub(super) fn clean_with_tabs(value: &str) -> String {
    sanitize(value, false, true)
}

fn sanitize(value: &str, single_line: bool, keep_tabs: bool) -> String {
    let mut out = String::with_capacity(value.len());
    let mut chars = value.chars().peekable();
    while let Some(ch) = chars.next() {
        if matches!(ch, '\u{1b}' | '\u{9b}' | '\u{9d}' | '\u{90}' | '\u{98}' | '\u{9e}' | '\u{9f}') {
            let next = match ch {
                '\u{1b}' => chars.next(),
                '\u{9b}' => Some('['),
                '\u{9d}' => Some(']'),
                _ => Some('P'),
            };
            match next {
                Some('[') => {
                    for c in chars.by_ref() {
                        if ('\u{40}'..='\u{7e}').contains(&c) { break; }
                    }
                }
                Some(kind @ (']' | 'P' | 'X' | '^' | '_')) => {
                    while let Some(c) = chars.next() {
                        if c == '\u{9c}' || (kind == ']' && c == '\u{7}') { break; }
                        if c == '\u{1b}' && chars.peek() == Some(&'\\') {
                            chars.next();
                            break;
                        }
                    }
                }
                Some(mut c) => {
                    while (' '..='/').contains(&c) {
                        match chars.next() { Some(next) => c = next, None => break }
                    }
                }
                None => {}
            }
            continue;
        }
        if ch == '\r' && chars.peek() == Some(&'\n') { continue; }
        match ch {
            '\n' | '\r' | '\u{2028}' | '\u{2029}' => out.push(if single_line { ' ' } else { '\n' }),
            '\t' if keep_tabs => out.push(ch),
            '\t' => out.push_str(if single_line { " " } else { "    " }),
            '\u{0}'..='\u{1f}' | '\u{7f}'..='\u{9f}' | '\u{202a}'..='\u{202e}' |
            '\u{2060}'..='\u{206f}' | '\u{61c}' | '\u{200e}' | '\u{200f}' |
            '\u{feff}' | '\u{ad}' | '\u{200b}' => {},
            _ => out.push(ch),
        }
    }
    out
}

/// Input is already trusted plain text. Leave full graphemes intact at pane edges.
pub(super) fn fit(value: &str, width: usize) -> Cow<'_, str> {
    if width == 0 { return Cow::Borrowed(""); }
    if UnicodeWidthStr::width(value) <= width { return Cow::Borrowed(value); }
    let mut used = 0;
    let mut end = 0;
    for (index, grapheme) in value.grapheme_indices(true) {
        let size = UnicodeWidthStr::width(grapheme);
        if used + size > width - 1 { break; }
        used += size;
        end = index + grapheme.len();
    }
    let mut out = String::with_capacity(end + 3);
    out.push_str(&value[..end]);
    out.push('…');
    Cow::Owned(out)
}

pub(super) fn wrap(value: &str, width: usize) -> Vec<String> {
    let width = width.max(1);
    let mut out = Vec::new();
    let mut line = String::new();
    let mut used = 0;
    for grapheme in value.graphemes(true) {
        if grapheme == "\n" {
            out.push(std::mem::take(&mut line));
            used = 0;
            continue;
        }
        let size = UnicodeWidthStr::width(grapheme);
        if used + size > width && !line.is_empty() {
            out.push(std::mem::take(&mut line));
            used = 0;
        }
        if size <= width {
            line.push_str(grapheme);
            used += size;
        }
    }
    out.push(line);
    out
}

#[derive(Default)]
pub(super) struct Input {
    value: String,
    cursor: usize,
}

impl Input {
    pub(super) fn value(&self) -> &str { &self.value }

    pub(super) fn insert(&mut self, text: &str) {
        let incoming = clean(text, true);
        let room = 4096usize.saturating_sub(self.value.graphemes(true).count());
        let end = incoming.grapheme_indices(true).nth(room).map_or(incoming.len(), |(i, _)| i);
        self.value.insert_str(self.cursor, &incoming[..end]);
        let target = self.cursor + end;
        // Insertion can merge a combining mark or ZWJ with an adjacent grapheme.
        self.cursor = self.value.grapheme_indices(true).map(|(i, _)| i)
            .find(|&i| i >= target).unwrap_or(self.value.len());
    }

    pub(super) fn left(&mut self) {
        self.cursor = self.value[..self.cursor].grapheme_indices(true).next_back().map_or(0, |(i, _)| i);
    }

    pub(super) fn right(&mut self) {
        if let Some(g) = self.value[self.cursor..].graphemes(true).next() { self.cursor += g.len(); }
    }

    pub(super) fn home(&mut self) { self.cursor = 0; }
    pub(super) fn end(&mut self) { self.cursor = self.value.len(); }
    pub(super) fn clear(&mut self) { self.value.clear(); self.cursor = 0; }

    pub(super) fn backspace(&mut self) {
        let end = self.cursor;
        self.left();
        self.value.replace_range(self.cursor..end, "");
        self.normalize_cursor();
    }

    pub(super) fn delete(&mut self) {
        if let Some(g) = self.value[self.cursor..].graphemes(true).next() {
            let end = self.cursor + g.len();
            self.value.replace_range(self.cursor..end, "");
            self.normalize_cursor();
        }
    }

    fn normalize_cursor(&mut self) {
        self.cursor = self.value.grapheme_indices(true).map(|(i, _)| i)
            .find(|&i| i >= self.cursor).unwrap_or(self.value.len());
    }

    pub(super) fn display(&self, width: usize) -> String {
        if width == 0 { return String::new(); }
        let mut start = 0;
        let mut used = UnicodeWidthStr::width(&self.value[..self.cursor]);
        for (i, g) in self.value[..self.cursor].grapheme_indices(true) {
            if used < width { break; }
            used = used.saturating_sub(UnicodeWidthStr::width(g));
            start = i + g.len();
        }
        let mut out = String::new();
        let mut used = 0;
        for g in self.value[start..self.cursor].graphemes(true)
            .chain(std::iter::once("▏")).chain(self.value[self.cursor..].graphemes(true)) {
            let size = UnicodeWidthStr::width(g);
            if used + size > width { break; }
            used += size;
            out.push_str(g);
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::{clean, clean_with_tabs, fit, wrap};
    use unicode_width::UnicodeWidthStr;

    #[test]
    fn removes_terminal_commands_and_preserves_git_delimiters_and_graphemes() {
        let input = "\x1b]52;c;AAAA\x07\u{202e}📂\t路径";
        assert_eq!(clean_with_tabs(input), "📂\t路径");
        assert_eq!(clean(input, false), "📂    路径");
        assert_eq!(wrap("中文e\u{301}", 2), ["中", "文", "e\u{301}"]);
        assert!(fit("🧑‍💻中e\u{301}", 3).width() <= 3);
    }
}
