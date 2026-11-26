use std::io::{self, Write};
use std::time::{Duration, Instant};

use ratatui::style::Color;

type Rgb = [u8; 3];

#[derive(Default)]
struct Palette {
    background: Option<Rgb>,
    green: Option<Rgb>,
    red: Option<Rgb>,
}

impl Palette {
    fn read(&mut self, bytes: &[u8]) {
        for message in bytes.split(|&byte| byte == b'\x1b' || byte == b'\x07') {
            if let Some(color) = message.strip_prefix(b"]11;") {
                self.background = rgb(color);
            } else if let Some(color) = message.strip_prefix(b"]4;1;") {
                self.red = rgb(color);
            } else if let Some(color) = message.strip_prefix(b"]4;2;") {
                self.green = rgb(color);
            }
        }
    }

    fn surfaces(&self) -> (Option<Color>, Option<Color>) {
        let tint = |tone: Option<Rgb>| {
            let base = self.background?;
            let tone = tone?;
            let channel = |i: usize| ((84 * u16::from(base[i]) + 16 * u16::from(tone[i]) + 50) / 100) as u8;
            Some(Color::Rgb(channel(0), channel(1), channel(2)))
        };
        (tint(self.green), tint(self.red))
    }
}

fn rgb(bytes: &[u8]) -> Option<Rgb> {
    let mut parts = std::str::from_utf8(bytes.strip_prefix(b"rgb:")?).ok()?.split('/');
    let mut color = [0; 3];
    for component in &mut color {
        let part = parts.next()?;
        if !(1..=4).contains(&part.len()) || !part.bytes().all(|b| b.is_ascii_hexdigit()) { return None; }
        let value = u32::from_str_radix(part, 16).ok()?;
        let max = (1 << (part.len() * 4)) - 1;
        *component = ((value * 255 + max / 2) / max) as u8;
    }
    parts.next().is_none().then_some(color)
}

/// Match the original Changes tint using the pane's actual background and ANSI
/// colors. Query on opening, before the terminal input reader starts. Terminals
/// that do not reply keep the default background and indexed markers.
pub(super) fn query() -> (Option<Color>, Option<Color>) {
    const QUERY: &[u8] = b"\x1b]11;?\x1b\\\x1b]4;1;?\x1b\\\x1b]4;2;?\x1b\\";
    let mut out = io::stdout().lock();
    if out.write_all(QUERY).and_then(|_| out.flush()).is_err() { return (None, None); }
    drop(out);
    let mut bytes = [0u8; 512];
    let mut used = 0;
    let mut palette = Palette::default();
    let end = Instant::now() + Duration::from_millis(350);
    let mut poll = libc::pollfd { fd: libc::STDIN_FILENO, events: libc::POLLIN, revents: 0 };
    while used < bytes.len() {
        let remaining = end.saturating_duration_since(Instant::now()).as_millis() as libc::c_int;
        if remaining == 0 { break; }
        // SAFETY: poll points to one initialized record; read is bounded to the
        // remaining stack buffer. No input thread is active during negotiation.
        let ready = unsafe { libc::poll(&mut poll, 1, remaining) };
        if ready < 0 && io::Error::last_os_error().kind() == io::ErrorKind::Interrupted { continue; }
        if ready <= 0 || poll.revents & libc::POLLIN == 0 { break; }
        let rest = &mut bytes[used..];
        let n = unsafe { libc::read(poll.fd, rest.as_mut_ptr().cast(), rest.len()) };
        if n <= 0 { break; }
        used += n as usize;
        // The last reply may be split between reads. Parse only complete OSCs.
        let complete = bytes[..used].iter().rposition(|&ch| ch == b'\x07').map(|i| i + 1)
            .into_iter().chain(bytes[..used].windows(2).rposition(|w| w == b"\x1b\\").map(|i| i + 2)).max();
        if let Some(end) = complete { palette.read(&bytes[..end]); }
        if palette.background.is_some() && palette.green.is_some() && palette.red.is_some() { break; }
    }
    palette.surfaces()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blends_each_theme_color_and_leaves_missing_colors_default() {
        let mut p = Palette::default();
        p.read(b"\x1b]4;2;rgb:0000/ffff/0000\x1b\\\x1b]11;rgb:00/00/00\x07");
        assert_eq!(p.surfaces(), (Some(Color::Rgb(0, 41, 0)), None));
        p.read(b"\x1b]4;1;rgb:f/0/f\x1b\\");
        assert_eq!(p.surfaces().1, Some(Color::Rgb(41, 0, 41)));
        p.read(b"\x1b]11;rgb:FF/FF/FF\x07");
        assert_eq!(p.surfaces().0, Some(Color::Rgb(214, 255, 214)));
    }
}
