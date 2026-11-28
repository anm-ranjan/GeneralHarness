//! Small, frame-driven effects for the TUI: spinners, pulses, a shimmer that
//! sweeps across text, and an eased progress value. Everything is a pure
//! function of a frame counter so drawing stays deterministic and testable;
//! the event loop only advances the counter while something is animating.

use std::time::{Duration, Instant};

use ratatui::{
    style::{Color, Modifier, Style},
    text::Span,
};

/// Redraw cadence while something animates. Idle sessions do not tick.
pub const FRAME: Duration = Duration::from_millis(90);

/// How long a finished plan stays on screen, in its "complete" state, before
/// the dock folds away.
pub const PLAN_DONE_LINGER: Duration = Duration::from_millis(3500);

/// Braille spinners render in every modern macOS/Linux terminal; Windows
/// consoles may lack the glyphs, so they get a dot that pulses using
/// characters the TUI already relies on.
#[cfg(not(windows))]
const SPINNER: &[&str] = &["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
#[cfg(windows)]
const SPINNER: &[&str] = &["·", "•", "●", "•"];

/// Decorative glyphs. Windows consoles (Consolas/conhost) only reliably
/// cover WGL4, so they get stand-ins from that set.
pub mod glyph {
    #[cfg(not(windows))]
    mod set {
        pub const DIAMOND: &str = "◆";
        pub const DIAMOND_OPEN: &str = "◇";
        pub const THINK: &str = "✻";
        pub const CROSS: &str = "✗";
        pub const BAR_FULL: &str = "━";
        pub const BAR_HALF: &str = "╸";
        pub const BAR_EMPTY: &str = "─";
        pub const CODE_TOP: &str = "╭─";
        pub const CODE_BOTTOM: &str = "╰─";
    }
    #[cfg(windows)]
    mod set {
        pub const DIAMOND: &str = "♦";
        pub const DIAMOND_OPEN: &str = "◊";
        pub const THINK: &str = "*";
        pub const CROSS: &str = "x";
        pub const BAR_FULL: &str = "█";
        pub const BAR_HALF: &str = "▌";
        pub const BAR_EMPTY: &str = "░";
        pub const CODE_TOP: &str = "┌─";
        pub const CODE_BOTTOM: &str = "└─";
    }
    pub use set::*;
}

pub fn spinner(frame: u64) -> &'static str {
    SPINNER[(frame as usize) % SPINNER.len()]
}

/// True for roughly half of each ~0.7 s cycle: a soft blink for cursors and
/// "needs attention" markers.
pub fn blink(frame: u64) -> bool {
    (frame / 4).is_multiple_of(2)
}

/// Alternates between two colours on the blink cycle.
pub fn pulse(frame: u64, on: Color, off: Color) -> Color {
    if blink(frame) {
        on
    } else {
        off
    }
}

/// Spans for `text` with a bright highlight sweeping left to right across it,
/// the way a "working…" label glimmers. `base` styles the resting characters.
pub fn shimmer(text: &str, frame: u64, base: Style, highlight: Color) -> Vec<Span<'static>> {
    let chars: Vec<char> = text.chars().collect();
    if chars.is_empty() {
        return Vec::new();
    }
    // The sweep travels a little past both ends so it enters and leaves.
    let span = chars.len() as i64 + 8;
    let head = (frame as i64 * 2) % span - 4;
    let mut spans: Vec<Span<'static>> = Vec::new();
    let mut run = String::new();
    let mut run_style = base;
    for (index, character) in chars.iter().enumerate() {
        let distance = (index as i64 - head).abs();
        let style = match distance {
            0 => base.fg(highlight).add_modifier(Modifier::BOLD),
            1 | 2 => base.fg(highlight),
            _ => base,
        };
        if style != run_style && !run.is_empty() {
            spans.push(Span::styled(std::mem::take(&mut run), run_style));
        }
        run_style = style;
        run.push(*character);
    }
    if !run.is_empty() {
        spans.push(Span::styled(run, run_style));
    }
    spans
}

/// A one-row bar `width` cells wide filled to `fraction` (0.0–1.0), with a
/// half-cell cap so progress moves smoothly as it eases.
pub fn progress_bar(fraction: f64, width: usize, fill: Style, empty: Style) -> Vec<Span<'static>> {
    let fraction = fraction.clamp(0.0, 1.0);
    let halves = (fraction * width as f64 * 2.0).round() as usize;
    let full = (halves / 2).min(width);
    let half = halves % 2 == 1 && full < width;
    let rest = width - full - usize::from(half);
    let mut spans = vec![Span::styled(glyph::BAR_FULL.repeat(full), fill)];
    if half {
        spans.push(Span::styled(glyph::BAR_HALF, fill));
    }
    spans.push(Span::styled(glyph::BAR_EMPTY.repeat(rest), empty));
    spans
}

/// Human elapsed time: `7s`, `1m 05s`, `1h 02m`.
pub fn elapsed(duration: Duration) -> String {
    let seconds = duration.as_secs();
    if seconds < 60 {
        format!("{seconds}s")
    } else if seconds < 3600 {
        format!("{}m {:02}s", seconds / 60, seconds % 60)
    } else {
        format!("{}h {:02}m", seconds / 3600, (seconds / 60) % 60)
    }
}

/// Animation bookkeeping kept on `App`. Drawing reads it; `App::observe`
/// updates it once per loop pass from state that already exists.
#[derive(Clone, Debug)]
pub struct AnimState {
    pub frame: u64,
    /// When the current run left idle, for the elapsed-time readout.
    pub run_started: Option<Instant>,
    /// Shown plan progress, eased towards the real completion ratio.
    pub plan_progress: f64,
    /// Set when the last open plan item completes; the dock lingers until
    /// `PLAN_DONE_LINGER` has passed.
    pub plan_done_at: Option<Instant>,
    pub plan_was_active: bool,
}

impl Default for AnimState {
    fn default() -> Self {
        Self {
            frame: 0,
            run_started: None,
            plan_progress: 0.0,
            plan_done_at: None,
            plan_was_active: false,
        }
    }
}

impl AnimState {
    /// Move the shown progress a step towards `target`; snaps when close.
    pub fn ease_progress(&mut self, target: f64) {
        let delta = target - self.plan_progress;
        if delta.abs() < 0.01 {
            self.plan_progress = target;
        } else {
            self.plan_progress += delta * 0.35;
        }
    }

    pub fn progress_settled(&self, target: f64) -> bool {
        (self.plan_progress - target).abs() < f64::EPSILON
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(spans: &[Span]) -> String {
        spans.iter().map(|span| span.content.as_ref()).collect()
    }

    #[test]
    fn shimmer_keeps_the_text_intact() {
        for frame in 0..40 {
            assert_eq!(text(&shimmer("Working", frame, Style::default(), Color::White)), "Working");
        }
        assert!(shimmer("", 3, Style::default(), Color::White).is_empty());
    }

    #[test]
    fn progress_bar_is_always_the_requested_width() {
        for step in 0..=20 {
            let spans = progress_bar(step as f64 / 20.0, 13, Style::default(), Style::default());
            assert_eq!(text(&spans).chars().count(), 13, "step {step}");
        }
        let full = text(&progress_bar(1.0, 4, Style::default(), Style::default()));
        assert_eq!(full, glyph::BAR_FULL.repeat(4));
        let empty = text(&progress_bar(0.0, 4, Style::default(), Style::default()));
        assert_eq!(empty, glyph::BAR_EMPTY.repeat(4));
    }

    #[test]
    fn elapsed_reads_naturally() {
        assert_eq!(elapsed(Duration::from_secs(7)), "7s");
        assert_eq!(elapsed(Duration::from_secs(65)), "1m 05s");
        assert_eq!(elapsed(Duration::from_secs(3720)), "1h 02m");
    }

    #[test]
    fn progress_eases_then_settles() {
        let mut state = AnimState::default();
        for _ in 0..40 {
            state.ease_progress(1.0);
        }
        assert!(state.progress_settled(1.0));
    }
}
