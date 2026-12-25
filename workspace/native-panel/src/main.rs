mod clipboard;
mod detail;
mod diff;
mod diff_content;
#[cfg(test)]
mod diff_tests;
mod markdown;
mod palette;
mod panel;
#[cfg(test)]
mod panel_tests;
mod pr;
#[cfg(test)]
mod pr_tests;
mod text;

use std::env;
use std::ffi::OsString;
use std::fs::OpenOptions;
use std::io::{self, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

use crossterm::event::{self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyEventKind, MouseEventKind};
use crossterm::execute;
use crossterm::style::Print;
use crossterm::terminal::{self, EnterAlternateScreen, LeaveAlternateScreen};
use notify::{Event as FileEvent, RecursiveMode, Watcher};
use ratatui::{backend::CrosstermBackend, Terminal};
use serde_json::Value;
use signal_hook::consts::signal::{SIGHUP, SIGINT, SIGTERM};
use signal_hook::iterator::Signals;
use wait_timeout::ChildExt;

const USAGE: &str = "Usage: rex-workspace-panel panel|diff|task|pr|settings /snapshot/root [request|observer /command …]";
const SNAPSHOT_LIMIT: u64 = 1024 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(4);
const SNAPSHOT_INTERVAL: Duration = Duration::from_secs(2);

#[derive(Clone, Copy)]
enum Mode { Request, Observer }

#[derive(Clone, Copy)]
enum Kind { Panel, Diff, Task, Pr, Settings }

impl Kind {
    fn snapshot(self) -> &'static str {
        match self {
            Self::Panel => "view.json",
            Self::Diff => "preview.json",
            Self::Task => "task.json",
            Self::Pr => "pr.json",
            Self::Settings => "preferences.json",
        }
    }
}

enum View {
    Panel(panel::Panel),
    Diff(diff::Diff),
    Task(detail::Detail),
    Pr(pr::PrView),
}

impl View {
    fn receive(&mut self, snapshot: Value) {
        match self {
            Self::Panel(view) => view.receive(snapshot),
            Self::Diff(view) => view.receive(snapshot),
            Self::Task(view) => view.receive(snapshot),
            Self::Pr(view) => view.receive(snapshot),
        }
    }

    fn report(&mut self, message: &str) {
        match self {
            Self::Panel(view) => view.report(message, true),
            Self::Diff(view) => view.report(message, true),
            Self::Task(view) => view.report(message, true),
            Self::Pr(view) => view.report(message, true),
        }
    }

    fn event(&mut self, event: Event) -> Option<Value> {
        match self {
            Self::Panel(view) => view.event(event),
            Self::Diff(view) => view.event(event),
            Self::Task(view) => view.event(event),
            Self::Pr(view) => view.event(event),
        }
    }

    fn take_copy(&mut self) -> Option<String> {
        match self {
            Self::Panel(view) => view.take_copy(),
            Self::Diff(view) => view.take_copy(),
            Self::Task(view) => view.take_copy(),
            Self::Pr(view) => view.take_copy(),
        }
    }

    fn draw(&mut self, frame: &mut ratatui::Frame<'_>) {
        match self {
            Self::Panel(view) => view.draw(frame),
            Self::Diff(view) => view.draw(frame),
            Self::Task(view) => view.draw(frame),
            Self::Pr(view) => view.draw(frame),
        }
    }
}

enum Message {
    Input(Event),
    Snapshot,
    Request(Result<(), String>, bool),
    Observer(String),
    Exit,
}

type Sender = mpsc::Sender<Message>;
type Version = (u64, u64, i64, i64, u64);

struct Snapshot {
    path: PathBuf,
    version: Option<Version>,
}

impl Snapshot {
    fn update(&mut self) -> io::Result<Option<Value>> {
        let file = match OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(&self.path) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error),
        };
        let meta = file.metadata()?;
        let version = (meta.dev(), meta.ino(), meta.mtime(), meta.mtime_nsec(), meta.len());
        if self.version == Some(version) { return Ok(None); }
        if !meta.is_file() || meta.len() > SNAPSHOT_LIMIT {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "Invalid workspace snapshot size or type"));
        }
        let mut bytes = Vec::with_capacity(meta.len() as usize);
        file.take(SNAPSHOT_LIMIT + 1).read_to_end(&mut bytes)?;
        if bytes.len() as u64 > SNAPSHOT_LIMIT {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "Workspace snapshot exceeds 1 MiB"));
        }
        let value = serde_json::from_slice(&bytes)?;
        self.version = Some(version);
        Ok(Some(value))
    }
}

struct Screen(Terminal<CrosstermBackend<io::Stdout>>);

impl Screen {
    fn open() -> io::Result<Self> {
        terminal::enable_raw_mode()?;
        let result = (|| {
            let mut out = io::stdout();
            // Select button-event tracking directly. On Ghostty, resetting 1003 after
            // Crossterm enables every tracking mode disables mouse input altogether.
            execute!(out, EnterAlternateScreen, EnableBracketedPaste, Print("\x1b[?1002h\x1b[?1006h"))?;
            Terminal::new(CrosstermBackend::new(out)).map(Self)
        })();
        if result.is_err() { restore(); }
        result
    }
}

fn restore() {
    let _ = execute!(io::stdout(), Print("\x1b[?1006l\x1b[?1002l"), DisableBracketedPaste,
                     LeaveAlternateScreen, crossterm::cursor::Show);
    let _ = terminal::disable_raw_mode();
}

impl Drop for Screen {
    fn drop(&mut self) { restore(); }
}

fn read_diagnostic(mut stderr: impl Read) -> String {
    let mut bytes = [0; 1024];
    let mut prefix = Vec::new();
    loop {
        match stderr.read(&mut bytes) {
            Ok(0) => break,
            Ok(n) => prefix.extend_from_slice(&bytes[..n.min(4096usize.saturating_sub(prefix.len()))]),
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    String::from_utf8_lossy(&prefix).trim().to_owned()
}

fn diagnostic(status: io::Result<ExitStatus>, stderr: String, kind: &str) -> String {
    if !stderr.is_empty() { return stderr; }
    match status {
        Ok(status) => format!("{kind} ({status})"),
        Err(error) => format!("{kind}: {error}"),
    }
}

fn action_payload(mut writer: impl Write, action: &Value) -> io::Result<()> {
    serde_json::to_writer(&mut writer, action)?;
    writer.write_all(b"\n")?;
    writer.flush()
}

fn helper(args: &[OsString]) -> io::Result<Child> {
    Command::new(&args[0]).args(&args[1..]).stdin(Stdio::piped()).stdout(Stdio::null())
        .stderr(Stdio::piped()).spawn()
}

fn run_request(args: &[OsString], action: Value) -> Result<(), String> {
    let mut child = helper(args).map_err(|e| e.to_string())?;
    let stderr = child.stderr.take().expect("piped stderr");
    let output = thread::spawn(move || read_diagnostic(stderr));
    // Close the input after one action. Waiting starts even if a helper never reads.
    let input = child.stdin.take().expect("piped stdin");
    let written = thread::spawn(move || action_payload(input, &action));
    match child.wait_timeout(REQUEST_TIMEOUT) {
        Ok(Some(status)) if status.success() => written.join().map_err(|_| "Workspace request writer stopped".to_owned())?
            .map_err(|error| error.to_string()),
        Ok(Some(status)) => {
            let stderr = output.join().unwrap_or_default();
            Err(diagnostic(Ok(status), stderr, "Workspace request failed"))
        }
        other => {
            let _ = child.kill();
            let _ = child.wait();
            Err(match other {
                Ok(None) => "Workspace request timed out".into(),
                Err(error) => format!("Workspace request failed: {error}"),
                Ok(Some(_)) => unreachable!(),
            })
        }
    }
}

fn transport(mode: Mode, args: Vec<OsString>, events: Sender) -> io::Result<mpsc::Sender<(Value, bool)>> {
    let (actions, pending) = mpsc::channel::<(Value, bool)>();
    match mode {
        Mode::Request => { thread::spawn(move || {
            for (action, exit) in pending {
                // Drain pending writes before closing Settings; the close itself
                // does not need a helper.
                let result = if action["type"] == "close-settings" { Ok(()) } else { run_request(&args, action) };
                if events.send(Message::Request(result, exit)).is_err() { break; }
            }
        }); }
        Mode::Observer => {
            let mut child = helper(&args)?;
            let mut input = child.stdin.take().expect("piped stdin");
            let stderr = child.stderr.take().expect("piped stderr");
            let ended = events.clone();
            thread::spawn(move || {
                let stderr = read_diagnostic(stderr);
                let _ = ended.send(Message::Observer(diagnostic(child.wait(), stderr, "Workspace observer stopped")));
            });
            thread::spawn(move || {
                for (action, exit) in pending {
                    let result = action_payload(&mut input, &action).map_err(|error| error.to_string());
                    if exit || result.is_err() {
                        let _ = events.send(Message::Request(result, exit));
                        break;
                    }
                }
            });
        }
    }
    Ok(actions)
}

fn watch_sources(path: &Path, events: Sender, queued: Arc<AtomicBool>) -> notify::Result<notify::RecommendedWatcher> {
    let directory = path.parent().expect("absolute snapshot path").to_owned();
    let watched = directory.clone();
    let path = path.to_owned();
    let mut watcher = notify::recommended_watcher(move |result: notify::Result<FileEvent>| {
        let relevant = result.as_ref().map_or(true, |event| {
            event.paths.is_empty() || event.paths.iter().any(|p| {
                p == &path || p == &watched || p.file_name() == path.file_name()
            })
        });
        if relevant && !queued.swap(true, Ordering::Relaxed) { let _ = events.send(Message::Snapshot); }
    })?;
    watcher.watch(&directory, RecursiveMode::NonRecursive)?;
    Ok(watcher)
}

fn read_snapshot(snapshot: &mut Snapshot, view: &mut View, last_error: &mut String) -> (bool, bool) {
    match snapshot.update() {
        Ok(Some(value)) if value["closed"].as_bool() == Some(true) => (false, true),
        Ok(Some(value)) => {
            last_error.clear();
            view.receive(value);
            (true, false)
        }
        Ok(None) => (false, false),
        Err(error) => {
            let error = error.to_string();
            if error == *last_error { return (false, false); }
            view.report(&error);
            *last_error = error;
            (true, false)
        }
    }
}

fn run(kind: Kind, root: &Path, mode: Option<Mode>, helper_args: Vec<OsString>) -> io::Result<()> {
    let (events, inbox) = mpsc::channel();
    let mut signals = Signals::new([SIGHUP, SIGINT, SIGTERM])?;
    let signal_handle = signals.handle();
    let signal_events = events.clone();
    thread::spawn(move || {
        if signals.forever().next().is_some() { let _ = signal_events.send(Message::Exit); }
    });
    let mut screen = Screen::open()?;
    let mut view = match kind {
        Kind::Panel => View::Panel(panel::Panel::new()),
        Kind::Diff => {
            let mut view = diff::Diff::new();
            let (add, remove) = palette::query();
            view.set_surface(add, remove);
            View::Diff(view)
        }
        Kind::Task => View::Task(detail::Detail::new()),
        Kind::Pr => View::Pr(pr::PrView::new()),
        Kind::Settings => View::Panel(panel::Panel::settings()),
    };
    let mut snapshot = Snapshot { path: root.join(kind.snapshot()), version: None };
    let queued = Arc::new(AtomicBool::new(false));
    let _watched = watch_sources(&snapshot.path, events.clone(), queued.clone()).ok();
    let actions = mode.map(|mode| transport(mode, helper_args, events.clone())).transpose()?;
    let input = events.clone();
    thread::spawn(move || {
        while let Ok(event) = event::read() {
            match event {
                Event::Key(key) if key.kind == KeyEventKind::Release => continue,
                Event::Mouse(mouse) if mouse.kind == MouseEventKind::Moved => continue,
                _ => {}
            }
            if input.send(Message::Input(event)).is_err() { return; }
        }
        let _ = input.send(Message::Exit);
    });
    let mut last_error = String::new();
    let mut closing = false;
    if read_snapshot(&mut snapshot, &mut view, &mut last_error).1 { return Ok(()); }
    let mut reconcile_at = Instant::now() + SNAPSHOT_INTERVAL;
    screen.0.draw(|frame| view.draw(frame))?;
    loop {
        let remaining = reconcile_at.saturating_duration_since(Instant::now());
        let message = if remaining.is_zero() {
            Message::Snapshot
        } else {
            match inbox.recv_timeout(remaining) {
                Ok(message) => message,
                Err(mpsc::RecvTimeoutError::Timeout) => Message::Snapshot,
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
            }
        };
        let redraw = match message {
            Message::Snapshot => {
                reconcile_at = Instant::now() + SNAPSHOT_INTERVAL;
                queued.store(false, Ordering::Relaxed);
                let (updated, closed) = read_snapshot(&mut snapshot, &mut view, &mut last_error);
                if closed { break; }
                updated
            }
            Message::Input(event) if !closing => {
                let action = view.event(event);
                if let Some(copied) = view.take_copy() {
                    let _ = clipboard::write_osc52(&mut io::stdout(), &copied);
                }
                if let Some(action) = action {
                    let exit = matches!(action["type"].as_str(), Some("hide" | "close-preview" | "close-settings"));
                    if let Some(actions) = &actions {
                        if action["type"].as_str() == Some("hide") && matches!(mode, Some(Mode::Observer)) { break; }
                        closing = exit;
                        if actions.send((action, exit)).is_err() {
                            if exit { break; }
                            view.report("Workspace observer stopped");
                        }
                    } else if exit {
                        break;
                    }
                }
                true
            }
            Message::Input(_) => false,
            Message::Request(result, exit) => {
                if exit { break; }
                if let Err(error) = result {
                    view.report(&error);
                    true
                } else if matches!(kind, Kind::Settings) {
                    let (updated, closed) = read_snapshot(&mut snapshot, &mut view, &mut last_error);
                    if closed { break; }
                    updated
                } else { false }
            }
            Message::Observer(error) => {
                if read_snapshot(&mut snapshot, &mut view, &mut last_error).1 { break; }
                view.report(&error);
                true
            }
            Message::Exit => break,
        };
        if redraw { screen.0.draw(|frame| view.draw(frame))?; }
    }
    signal_handle.close();
    Ok(())
}

fn main() -> io::Result<()> {
    let mut args = env::args_os().skip(1);
    let Some(kind) = args.next() else { return Err(io::Error::new(io::ErrorKind::InvalidInput, USAGE)); };
    if kind == "--help" || kind == "-h" { println!("{USAGE}"); return Ok(()); }
    let invalid = || io::Error::new(io::ErrorKind::InvalidInput, USAGE);
    let kind = match kind.to_str() {
        Some("panel") => Kind::Panel,
        Some("diff") => Kind::Diff,
        Some("task") => Kind::Task,
        Some("pr") => Kind::Pr,
        Some("settings") => Kind::Settings,
        _ => return Err(invalid()),
    };
    let root = args.next().map(PathBuf::from).filter(|path| path.is_absolute()).ok_or_else(invalid)?;
    let mode_arg = args.next();
    let mode = match mode_arg.as_deref().and_then(std::ffi::OsStr::to_str) {
        Some("request") => Some(Mode::Request),
        Some("observer") if !matches!(kind, Kind::Settings) => Some(Mode::Observer),
        None if mode_arg.is_none() && matches!(kind, Kind::Diff | Kind::Task | Kind::Pr) => None,
        _ => return Err(invalid()),
    };
    let helper_args: Vec<_> = args.collect();
    if mode.is_some() && !helper_args.first().is_some_and(|arg| Path::new(arg).is_absolute()) {
        return Err(invalid());
    }
    run(kind, &root, mode, helper_args)
}
