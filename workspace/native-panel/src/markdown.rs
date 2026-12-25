use ratatui::style::{Color, Modifier, Style};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum MdStyle {
    Text,
    Bold,
    Italic,
    Code,
    Link,
    Strike,
    Heading,
    Subheading,
    Muted,
    QuoteBar,
    Good,
    Error,
    Warn,
    Accent,
}

impl MdStyle {
    pub fn style(self) -> Style {
        let base = Style::default().fg(Color::Reset).bg(Color::Reset);
        match self {
            Self::Text => base,
            Self::Bold => base.add_modifier(Modifier::BOLD),
            Self::Italic => base.add_modifier(Modifier::ITALIC),
            Self::Code => base.fg(Color::Indexed(6)),
            Self::Link => base.fg(Color::Indexed(6)).add_modifier(Modifier::UNDERLINED),
            Self::Strike => base.fg(Color::Indexed(8)).add_modifier(Modifier::CROSSED_OUT),
            Self::Heading => base.fg(Color::Indexed(6)).add_modifier(Modifier::BOLD),
            Self::Subheading => base.add_modifier(Modifier::BOLD),
            Self::Muted => base.fg(Color::Indexed(8)),
            Self::QuoteBar => base.fg(Color::Indexed(8)),
            Self::Good => base.fg(Color::Indexed(2)),
            Self::Error => base.fg(Color::Indexed(1)),
            Self::Warn => base.fg(Color::Indexed(3)),
            Self::Accent => base.fg(Color::Indexed(6)),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MdSpan {
    pub text: String,
    pub style: MdStyle,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MdLine {
    pub spans: Vec<MdSpan>,
}

impl MdLine {
    pub fn empty() -> Self {
        Self { spans: vec![MdSpan { text: String::new(), style: MdStyle::Text }] }
    }

    pub fn is_empty(&self) -> bool {
        self.spans.iter().all(|s| s.text.is_empty())
    }
}

pub fn render(input: &str, width: usize) -> Vec<MdLine> {
    let width = width.max(1);
    let normalized = preprocess_html(input);
    let mut out: Vec<MdLine> = Vec::new();
    let mut fence: Option<(char, usize, String)> = None;

    for raw_line in normalized.lines() {
        let trimmed = raw_line.trim();

        if let Some((fch, flen, ref lang)) = fence {
            if is_closing_fence(trimmed, fch, flen) {
                fence = None;
                continue;
            }
            let code_style = if matches!(lang.as_str(), "diff" | "suggestion") {
                if raw_line.starts_with("@@") {
                    MdStyle::Accent
                } else if raw_line.starts_with('+') {
                    MdStyle::Good
                } else if raw_line.starts_with('-') {
                    MdStyle::Error
                } else {
                    MdStyle::Code
                }
            } else {
                MdStyle::Code
            };
            let prefix = vec![MdSpan { text: "  │ ".into(), style: MdStyle::QuoteBar }];
            let content = vec![MdSpan { text: raw_line.to_owned(), style: code_style }];
            out.extend(wrap_spans(&prefix, &prefix, &content, width));
            continue;
        }

        if let Some((fch, flen, lang)) = parse_opening_fence(trimmed) {
            if !lang.is_empty() {
                let label = format!("  ╭─ {lang} ");
                out.push(MdLine { spans: vec![MdSpan { text: label, style: MdStyle::Muted }] });
            }
            fence = Some((fch, flen, lang));
            continue;
        }

        if trimmed.is_empty() {
            if !out.is_empty() && !out.last().is_some_and(MdLine::is_empty) {
                out.push(MdLine::empty());
            }
            continue;
        }

        if is_horizontal_rule(trimmed) {
            let rule_w = width.min(40);
            out.push(MdLine {
                spans: vec![MdSpan { text: "─".repeat(rule_w), style: MdStyle::Muted }],
            });
            continue;
        }

        // Headings: # .. ######
        if let Some((level, heading_text)) = parse_heading(trimmed) {
            if !out.is_empty() && !out.last().is_some_and(MdLine::is_empty) {
                out.push(MdLine::empty());
            }
            let base = if level <= 2 { MdStyle::Heading } else { MdStyle::Subheading };
            let spans = parse_inline(heading_text, base);
            out.extend(wrap_spans(&[], &[], &spans, width));
            continue;
        }

        // Blockquotes: > ...
        if let Some(quoted) = strip_blockquote(trimmed) {
            let (bar_style, text_style, body) = match quoted {
                "[!NOTE]" => (MdStyle::Accent, MdStyle::Heading, "Note"),
                "[!TIP]" => (MdStyle::Good, MdStyle::Good, "Tip"),
                "[!IMPORTANT]" => (MdStyle::Accent, MdStyle::Heading, "Important"),
                "[!WARNING]" => (MdStyle::Warn, MdStyle::Warn, "Warning"),
                "[!CAUTION]" => (MdStyle::Error, MdStyle::Error, "Caution"),
                other => (MdStyle::QuoteBar, MdStyle::Italic, other),
            };
            let prefix = vec![MdSpan { text: "│ ".into(), style: bar_style }];
            let spans = parse_inline(body, text_style);
            out.extend(wrap_spans(&prefix, &prefix, &spans, width));
            continue;
        }

        // Markdown table rows
        if is_table_separator(trimmed) {
            continue;
        }
        if is_table_row(trimmed) {
            let cells = split_table_cells(trimmed);
            let mut spans = Vec::new();
            for (idx, cell) in cells.iter().enumerate() {
                if idx > 0 {
                    spans.push(MdSpan { text: " │ ".into(), style: MdStyle::Muted });
                }
                spans.extend(parse_inline(cell, MdStyle::Text));
            }
            out.extend(wrap_spans(&[], &[], &spans, width));
            continue;
        }

        // Lists (task list, unordered, ordered)
        let indent_spaces = raw_line.chars().take_while(|c| *c == ' ').count().min(8);
        let indent = " ".repeat((indent_spaces / 2) * 2);
        let after_indent = raw_line.trim_start();

        if let Some((checked, rest)) = parse_task_item(after_indent) {
            let (marker, mstyle) = if checked { ("☑ ", MdStyle::Good) } else { ("☐ ", MdStyle::Muted) };
            let prefix = vec![
                MdSpan { text: format!("{indent}  "), style: MdStyle::Text },
                MdSpan { text: marker.into(), style: mstyle },
            ];
            let cont = vec![MdSpan { text: format!("{indent}    "), style: MdStyle::Text }];
            let spans = parse_inline(rest, MdStyle::Text);
            out.extend(wrap_spans(&prefix, &cont, &spans, width));
            continue;
        }

        if let Some(rest) = parse_unordered_item(after_indent) {
            let prefix = vec![
                MdSpan { text: format!("{indent}  "), style: MdStyle::Text },
                MdSpan { text: "• ".into(), style: MdStyle::Accent },
            ];
            let cont = vec![MdSpan { text: format!("{indent}    "), style: MdStyle::Text }];
            let spans = parse_inline(rest, MdStyle::Text);
            out.extend(wrap_spans(&prefix, &cont, &spans, width));
            continue;
        }

        if let Some((num_prefix, rest)) = parse_ordered_item(after_indent) {
            let lead = format!("{indent}  {num_prefix} ");
            let pad = " ".repeat(lead.width());
            let prefix = vec![
                MdSpan { text: format!("{indent}  "), style: MdStyle::Text },
                MdSpan { text: format!("{num_prefix} "), style: MdStyle::Accent },
            ];
            let cont = vec![MdSpan { text: pad, style: MdStyle::Text }];
            let spans = parse_inline(rest, MdStyle::Text);
            out.extend(wrap_spans(&prefix, &cont, &spans, width));
            continue;
        }

        // Normal paragraph line
        let spans = parse_inline(trimmed, MdStyle::Text);
        out.extend(wrap_spans(&[], &[], &spans, width));
    }

    while out.last().is_some_and(MdLine::is_empty) {
        out.pop();
    }
    out
}

fn parse_opening_fence(trimmed: &str) -> Option<(char, usize, String)> {
    let first = trimmed.chars().next()?;
    if first != '`' && first != '~' {
        return None;
    }
    let count = trimmed.chars().take_while(|&c| c == first).count();
    if count < 3 {
        return None;
    }
    let rest = trimmed[count..].trim();
    if first == '`' && rest.contains('`') {
        return None;
    }
    let lang = rest.split_whitespace().next().unwrap_or("").to_ascii_lowercase();
    Some((first, count, lang))
}

fn is_closing_fence(trimmed: &str, fch: char, flen: usize) -> bool {
    let count = trimmed.chars().take_while(|&c| c == fch).count();
    count >= flen && trimmed[count..].trim().is_empty()
}

fn is_horizontal_rule(trimmed: &str) -> bool {
    let chars: Vec<char> = trimmed.chars().filter(|c| !c.is_whitespace()).collect();
    chars.len() >= 3 && matches!(chars[0], '-' | '*' | '_') && chars.iter().all(|&c| c == chars[0])
}

fn parse_heading(trimmed: &str) -> Option<(usize, &str)> {
    let hashes = trimmed.bytes().take_while(|&b| b == b'#').count();
    if hashes == 0 || hashes > 6 {
        return None;
    }
    let rest = trimmed[hashes..].strip_prefix(' ')?.trim();
    let rest = rest.trim_end_matches('#').trim();
    (!rest.is_empty()).then_some((hashes, rest))
}

fn strip_blockquote(trimmed: &str) -> Option<&str> {
    let rest = trimmed.strip_prefix('>')?;
    Some(rest.strip_prefix(' ').unwrap_or(rest).trim())
}

fn is_table_row(trimmed: &str) -> bool {
    trimmed.starts_with('|') && trimmed.ends_with('|') && trimmed.len() >= 3
}

fn is_table_separator(trimmed: &str) -> bool {
    if !trimmed.contains('-') || !trimmed.contains('|') {
        return false;
    }
    trimmed.chars().all(|c| matches!(c, '|' | '-' | ':' | ' ' | '\t'))
}

fn split_table_cells(trimmed: &str) -> Vec<&str> {
    let inner = trimmed.strip_prefix('|').unwrap_or(trimmed);
    let inner = inner.strip_suffix('|').unwrap_or(inner);
    inner.split('|').map(str::trim).collect()
}

fn parse_task_item(s: &str) -> Option<(bool, &str)> {
    let rest = s.strip_prefix("- ").or_else(|| s.strip_prefix("* "))?;
    if let Some(body) = rest.strip_prefix("[x] ").or_else(|| rest.strip_prefix("[X] ")) {
        Some((true, body.trim()))
    } else if let Some(body) = rest.strip_prefix("[ ] ") {
        Some((false, body.trim()))
    } else {
        None
    }
}

fn parse_unordered_item(s: &str) -> Option<&str> {
    s.strip_prefix("- ")
        .or_else(|| s.strip_prefix("* "))
        .or_else(|| s.strip_prefix("+ "))
        .map(str::trim)
}

fn parse_ordered_item(s: &str) -> Option<(&str, &str)> {
    let digits = s.bytes().take_while(|b| b.is_ascii_digit()).count();
    if digits == 0 || digits > 4 {
        return None;
    }
    let after = &s[digits..];
    let rest = after.strip_prefix(". ").or_else(|| after.strip_prefix(") "))?;
    Some((&s[..digits + 1], rest.trim()))
}

// --- HTML Preprocessor ---

fn preprocess_html(input: &str) -> String {
    let unified = input.replace("\r\n", "\n").replace('\r', "\n");
    let mut out = String::with_capacity(unified.len());
    let mut fence: Option<(char, usize)> = None;
    let mut block_buf = String::new();

    for line in unified.split('\n') {
        let trimmed = line.trim();
        if let Some((fch, flen)) = fence {
            out.push_str(line);
            out.push('\n');
            if is_closing_fence(trimmed, fch, flen) {
                fence = None;
            }
            continue;
        }
        if let Some((fch, flen, _)) = parse_opening_fence(trimmed) {
            if !block_buf.is_empty() {
                out.push_str(&convert_html_fragment(&block_buf));
                block_buf.clear();
            }
            fence = Some((fch, flen));
            out.push_str(line);
            out.push('\n');
            continue;
        }
        block_buf.push_str(line);
        block_buf.push('\n');
    }
    if !block_buf.is_empty() {
        out.push_str(&convert_html_fragment(&block_buf));
    }
    out
}

fn convert_html_fragment(src: &str) -> String {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    let mut out = String::with_capacity(len);
    let mut in_pre = false;
    let mut in_inline_code = false;
    let mut link_href: Option<String> = None;
    let mut link_text = String::new();
    let mut in_summary = false;
    let mut summary_text = String::new();

    while i < len {
        // Track inline backticks so we don't strip `<T>` inside `` `Vec<T>` ``.
        if !in_pre && bytes[i] == b'`' {
            in_inline_code = !in_inline_code;
            push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, "`");
            i += 1;
            continue;
        }

        if !in_inline_code && bytes[i] == b'<' {
            // HTML comment <!-- ... -->
            if src[i..].starts_with("<!--") {
                if let Some(end) = src[i + 4..].find("-->") {
                    i += 4 + end + 3;
                    continue;
                }
                break;
            }

            // Check if this is an HTML tag (<letter or </letter)
            if let Some((end_idx, closing, tag_name, raw_attrs)) = parse_html_tag(src, i) {
                match tag_name.as_str() {
                    "br" => {
                        push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, "\n");
                    }
                    "hr" => {
                        out.push_str("\n---\n");
                    }
                    "p" | "div" | "section" | "article" | "header" | "footer" | "details" | "ul" | "ol" => {
                        out.push('\n');
                    }
                    "summary" => {
                        if !closing {
                            in_summary = true;
                            summary_text.clear();
                        } else if in_summary {
                            in_summary = false;
                            let title = summary_text.trim();
                            if !title.is_empty() {
                                out.push_str("\n**▸ ");
                                out.push_str(title);
                                out.push_str("**\n");
                            }
                            summary_text.clear();
                        }
                    }
                    "h1" | "h2" | "h3" | "h4" | "h5" | "h6" => {
                        if !closing {
                            let lvl = tag_name[1..].parse::<usize>().unwrap_or(2).min(6);
                            out.push('\n');
                            out.push_str(&"#".repeat(lvl));
                            out.push(' ');
                        } else {
                            out.push('\n');
                        }
                    }
                    "li" => {
                        if !closing {
                            out.push_str("\n- ");
                        }
                    }
                    "blockquote" => {
                        out.push('\n');
                    }
                    "pre" => {
                        if !closing {
                            in_pre = true;
                            out.push_str("\n```\n");
                        } else if in_pre {
                            in_pre = false;
                            if !out.ends_with('\n') {
                                out.push('\n');
                            }
                            out.push_str("```\n");
                        }
                    }
                    "code" => {
                        if !in_pre {
                            push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, "`");
                        }
                    }
                    "strong" | "b" => {
                        push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, "**");
                    }
                    "em" | "i" => {
                        push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, "*");
                    }
                    "del" | "s" | "strike" => {
                        push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, "~~");
                    }
                    "kbd" => {
                        push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, if closing { "]" } else { "[" });
                    }
                    "a" => {
                        if !closing {
                            link_href = extract_attr(raw_attrs, "href");
                            link_text.clear();
                        } else if let Some(href) = link_href.take() {
                            let label = link_text.trim();
                            let rendered = if label.is_empty() {
                                href
                            } else {
                                format!("[{label}]({href})")
                            };
                            push_target(&mut out, &mut link_text, &mut summary_text, false, in_summary, &rendered);
                            link_text.clear();
                        }
                    }
                    "img" => {
                        if !closing {
                            if let Some(alt) = extract_attr(raw_attrs, "alt") {
                                let alt = alt.trim();
                                let src_attr = extract_attr(raw_attrs, "src").unwrap_or_default();
                                let is_badge = src_attr.contains("shields.io")
                                    || src_attr.contains("badge")
                                    || alt.is_empty();
                                if !is_badge {
                                    let rendered = format!("[image: {alt}]");
                                    push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, &rendered);
                                }
                            }
                        }
                    }
                    "tr" => {
                        if !closing {
                            out.push_str("\n| ");
                        }
                    }
                    "th" | "td" => {
                        if closing {
                            out.push_str(" | ");
                        }
                    }
                    "table" | "thead" | "tbody" => {
                        out.push('\n');
                    }
                    "script" | "style" => {
                        // Skip entire script/style block if present
                        if !closing {
                            let close_pat = format!("</{tag_name}");
                            if let Some(pos) = src[end_idx..].to_ascii_lowercase().find(&close_pat) {
                                if let Some(gt) = src[end_idx + pos..].find('>') {
                                    i = end_idx + pos + gt + 1;
                                    continue;
                                }
                            }
                        }
                    }
                    _ => {
                        // Unknown HTML tag (span, sub, sup, picture, source, etc.) — strip tag, keep content.
                    }
                }
                i = end_idx;
                continue;
            }
        }

        // HTML entities
        if bytes[i] == b'&' {
            if let Some((decoded, consumed)) = decode_entity(&src[i..]) {
                push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, &decoded);
                i += consumed;
                continue;
            }
        }

        let ch = src[i..].chars().next().unwrap();
        let mut buf = [0u8; 4];
        let s = ch.encode_utf8(&mut buf);
        push_target(&mut out, &mut link_text, &mut summary_text, link_href.is_some(), in_summary, s);
        i += ch.len_utf8();
    }

    if let Some(href) = link_href.take() {
        let label = link_text.trim();
        if !label.is_empty() {
            out.push_str(&format!("[{label}]({href})"));
        } else {
            out.push_str(&href);
        }
    }
    out
}

fn push_target(out: &mut String, link_text: &mut String, summary_text: &mut String, in_link: bool, in_summary: bool, s: &str) {
    if in_link {
        link_text.push_str(s);
    } else if in_summary {
        summary_text.push_str(s);
    } else {
        out.push_str(s);
    }
}

fn parse_html_tag(src: &str, start: usize) -> Option<(usize, bool, String, &str)> {
    let rest = &src[start + 1..];
    let (closing, after_slash) = match rest.strip_prefix('/') {
        Some(r) => (true, r),
        None => (false, rest),
    };
    let first = after_slash.chars().next()?;
    if !first.is_ascii_alphabetic() {
        return None;
    }
    let name_len = after_slash
        .bytes()
        .take_while(|b| b.is_ascii_alphanumeric() || *b == b'-')
        .count();
    let tag_name = after_slash[..name_len].to_ascii_lowercase();
    let after_name = &after_slash[name_len..];

    // Tag name must be followed by whitespace, '>', or '/'
    let next_ch = after_name.chars().next()?;
    if !matches!(next_ch, '>' | '/' | ' ' | '\t' | '\n') {
        return None;
    }

    // Find matching '>' respecting quoted attribute values
    let mut quote: Option<u8> = None;
    let ab = after_name.as_bytes();
    for (idx, &b) in ab.iter().enumerate() {
        if let Some(q) = quote {
            if b == q {
                quote = None;
            }
        } else if b == b'"' || b == b'\'' {
            quote = Some(b);
        } else if b == b'>' {
            let raw_attrs = after_name[..idx].trim_end_matches('/').trim();
            let offset = (after_name.as_ptr() as usize) - (src.as_ptr() as usize) + idx + 1;
            return Some((offset, closing, tag_name, raw_attrs));
        } else if b == b'<' {
            return None;
        }
    }
    None
}

fn extract_attr(attrs: &str, name: &str) -> Option<String> {
    let lower = attrs.to_ascii_lowercase();
    let mut search_from = 0;
    while let Some(pos) = lower[search_from..].find(name) {
        let abs = search_from + pos;
        let before_ok = abs == 0 || attrs.as_bytes()[abs - 1].is_ascii_whitespace();
        let after_name = &attrs[abs + name.len()..];
        if before_ok {
            let trimmed = after_name.trim_start();
            if let Some(after_eq) = trimmed.strip_prefix('=') {
                let val_part = after_eq.trim_start();
                if let Some(stripped) = val_part.strip_prefix('"') {
                    let end = stripped.find('"')?;
                    return Some(decode_all_entities(&stripped[..end]));
                }
                if let Some(stripped) = val_part.strip_prefix('\'') {
                    let end = stripped.find('\'')?;
                    return Some(decode_all_entities(&stripped[..end]));
                }
                let end = val_part.find(|c: char| c.is_whitespace() || c == '>').unwrap_or(val_part.len());
                return Some(decode_all_entities(&val_part[..end]));
            }
        }
        search_from = abs + name.len();
    }
    None
}

fn decode_entity(s: &str) -> Option<(String, usize)> {
    let semi = s.find(';')?;
    if semi < 2 || semi > 12 {
        return None;
    }
    let body = &s[1..semi];
    let decoded = match body {
        "amp" => "&".to_owned(),
        "lt" => "<".to_owned(),
        "gt" => ">".to_owned(),
        "quot" => "\"".to_owned(),
        "apos" | "#39" | "#x27" => "'".to_owned(),
        "nbsp" => " ".to_owned(),
        "mdash" => "—".to_owned(),
        "ndash" => "–".to_owned(),
        "hellip" => "…".to_owned(),
        "copy" => "©".to_owned(),
        "rarr" => "→".to_owned(),
        "larr" => "←".to_owned(),
        _ if body.starts_with("#x") || body.starts_with("#X") => {
            let code = u32::from_str_radix(&body[2..], 16).ok()?;
            char::from_u32(code)?.to_string()
        }
        _ if body.starts_with('#') => {
            let code = body[1..].parse::<u32>().ok()?;
            char::from_u32(code)?.to_string()
        }
        _ => return None,
    };
    Some((decoded, semi + 1))
}

fn decode_all_entities(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < s.len() {
        if s.as_bytes()[i] == b'&' {
            if let Some((dec, n)) = decode_entity(&s[i..]) {
                out.push_str(&dec);
                i += n;
                continue;
            }
        }
        let ch = s[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

// --- Inline Markdown Parser ---

fn parse_inline(text: &str, base: MdStyle) -> Vec<MdSpan> {
    let mut spans: Vec<MdSpan> = Vec::new();
    let mut buf = String::new();
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut i = 0;

    let flush = |buf: &mut String, spans: &mut Vec<MdSpan>, style: MdStyle| {
        if !buf.is_empty() {
            push_span(spans, std::mem::take(buf), style);
        }
    };

    while i < len {
        let b = bytes[i];

        // Backslash escape
        if b == b'\\' && i + 1 < len && matches!(bytes[i + 1], b'*' | b'_' | b'`' | b'[' | b']' | b'~' | b'\\' | b'<' | b'>') {
            buf.push(bytes[i + 1] as char);
            i += 2;
            continue;
        }

        // Inline code: `...`
        if b == b'`' {
            let tick_count = bytes[i..].iter().take_while(|&&c| c == b'`').count();
            let delim = &text[i..i + tick_count];
            if let Some(end) = text[i + tick_count..].find(delim) {
                flush(&mut buf, &mut spans, base);
                let code = text[i + tick_count..i + tick_count + end].trim();
                if !code.is_empty() {
                    push_span(&mut spans, code.to_owned(), MdStyle::Code);
                }
                i += tick_count + end + tick_count;
                continue;
            }
        }

        // Image: ![alt](url)
        if b == b'!' && i + 1 < len && bytes[i + 1] == b'[' {
            if let Some((alt, _url, consumed)) = parse_md_link(&text[i + 1..]) {
                flush(&mut buf, &mut spans, base);
                let alt = alt.trim();
                if !alt.is_empty() {
                    push_span(&mut spans, format!("[image: {alt}]"), MdStyle::Muted);
                }
                i += 1 + consumed;
                continue;
            }
        }

        // Link: [label](url)
        if b == b'[' {
            if let Some((label, url, consumed)) = parse_md_link(&text[i..]) {
                flush(&mut buf, &mut spans, base);
                let display = if label.trim().is_empty() { url.trim() } else { label.trim() };
                if !display.is_empty() {
                    push_span(&mut spans, display.to_owned(), MdStyle::Link);
                }
                i += consumed;
                continue;
            }
        }

        // Strikethrough: ~~...~~
        if b == b'~' && i + 1 < len && bytes[i + 1] == b'~' {
            if let Some(end) = text[i + 2..].find("~~") {
                if end > 0 {
                    flush(&mut buf, &mut spans, base);
                    push_span(&mut spans, text[i + 2..i + 2 + end].to_owned(), MdStyle::Strike);
                    i += 2 + end + 2;
                    continue;
                }
            }
        }

        // Bold: **...** or __...__
        if (b == b'*' || b == b'_') && i + 1 < len && bytes[i + 1] == b {
            let delim = if b == b'*' { "**" } else { "__" };
            let boundary_ok = b == b'*' || i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
            if boundary_ok {
                if let Some(end) = text[i + 2..].find(delim) {
                    if end > 0 && !text[i + 2..].starts_with(' ') {
                        flush(&mut buf, &mut spans, base);
                        let inner = &text[i + 2..i + 2 + end];
                        let bold_style = if base == MdStyle::Heading { MdStyle::Heading } else { MdStyle::Bold };
                        spans.extend(parse_inline(inner, bold_style));
                        i += 2 + end + 2;
                        continue;
                    }
                }
            }
        }

        // Italic: *...* or _..._ (word-boundary guarded for '_')
        if b == b'*' || b == b'_' {
            let boundary_ok = b == b'*' || i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
            if boundary_ok && i + 1 < len && bytes[i + 1] != b && !bytes[i + 1].is_ascii_whitespace() {
                if let Some(end) = find_closing_single(&text[i + 1..], b) {
                    if end > 0 {
                        let after_close = i + 1 + end + 1;
                        let end_boundary_ok = b == b'*'
                            || after_close >= len
                            || !bytes[after_close].is_ascii_alphanumeric();
                        if end_boundary_ok {
                            flush(&mut buf, &mut spans, base);
                            let inner = &text[i + 1..i + 1 + end];
                            spans.extend(parse_inline(inner, MdStyle::Italic));
                            i = after_close;
                            continue;
                        }
                    }
                }
            }
        }

        let ch = text[i..].chars().next().unwrap();
        buf.push(ch);
        i += ch.len_utf8();
    }

    flush(&mut buf, &mut spans, base);
    if spans.is_empty() {
        spans.push(MdSpan { text: String::new(), style: base });
    }
    spans
}

fn find_closing_single(s: &str, delim: u8) -> Option<usize> {
    let bytes = s.as_bytes();
    for (idx, &b) in bytes.iter().enumerate() {
        if b == delim {
            if idx > 0 && bytes[idx - 1].is_ascii_whitespace() {
                continue;
            }
            if idx + 1 < bytes.len() && bytes[idx + 1] == delim {
                continue;
            }
            return Some(idx);
        }
    }
    None
}

fn parse_md_link(s: &str) -> Option<(&str, &str, usize)> {
    if !s.starts_with('[') {
        return None;
    }
    let mut depth = 0usize;
    let mut close_bracket = None;
    for (idx, ch) in s.char_indices() {
        match ch {
            '[' => depth += 1,
            ']' => {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    close_bracket = Some(idx);
                    break;
                }
            }
            _ => {}
        }
    }
    let cb = close_bracket?;
    let after = &s[cb + 1..];
    if !after.starts_with('(') {
        return None;
    }
    let mut pdepth = 0usize;
    let mut close_paren = None;
    for (idx, ch) in after.char_indices() {
        match ch {
            '(' => pdepth += 1,
            ')' => {
                pdepth = pdepth.saturating_sub(1);
                if pdepth == 0 {
                    close_paren = Some(idx);
                    break;
                }
            }
            _ => {}
        }
    }
    let cp = close_paren?;
    let label = &s[1..cb];
    let url = &after[1..cp];
    Some((label, url, cb + 1 + cp + 1))
}

fn push_span(spans: &mut Vec<MdSpan>, text: String, style: MdStyle) {
    if text.is_empty() {
        return;
    }
    if let Some(last) = spans.last_mut() {
        if last.style == style {
            last.text.push_str(&text);
            return;
        }
    }
    spans.push(MdSpan { text, style });
}

// --- Unicode-width-aware Styled Span Wrapper ---

fn spans_width(spans: &[MdSpan]) -> usize {
    spans.iter().map(|s| s.text.width()).sum()
}

fn wrap_spans(prefix: &[MdSpan], cont_prefix: &[MdSpan], spans: &[MdSpan], width: usize) -> Vec<MdLine> {
    let width = width.max(1);
    let mut lines: Vec<MdLine> = Vec::new();
    let mut cur: Vec<MdSpan> = prefix.to_vec();
    let mut cur_w = spans_width(&cur);

    for span in spans {
        for g in span.text.graphemes(true) {
            let gw = g.width();
            if cur_w + gw > width && cur_w > spans_width(if lines.is_empty() { prefix } else { cont_prefix }) {
                lines.push(MdLine { spans: cur });
                cur = cont_prefix.to_vec();
                cur_w = spans_width(&cur);
                if g == " " {
                    continue;
                }
            }
            push_span(&mut cur, g.to_owned(), span.style);
            cur_w += gw;
        }
    }

    lines.push(MdLine { spans: cur });
    lines
}
