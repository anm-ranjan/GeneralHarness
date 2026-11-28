use std::ops::Range;

use ratatui::{
    layout::{Alignment, Constraint, Direction, Layout, Rect},
    style::{Color, Modifier, Style},
    text::{Line, Span, Text},
    widgets::{Block, Borders, Clear, List, ListItem, ListState, Paragraph, Wrap},
    Frame,
};

use crate::{
    app::{
        App, DeleteTarget, FormFocus, Modal, NavKey, NavRow, PaneFocus, RunState, SearchState,
        SessionRow,
    },
    anim::glyph,
    events::{EntryKind, TranscriptEntry},
};

const FOCUSED_COMPOSER_HINT: &str =
    "/commands opens command pane · Enter sends · Shift+Enter newline · Ctrl+C cancels run · Esc returns to navigator";

/// Rows of draft text the inline composer may grow to before it scrolls.
const COMPOSER_MAX_ROWS: u16 = 10;
/// Width of the per-row gutter (`> ` on the first row, blanks after it).
const COMPOSER_GUTTER: u16 = 2;

pub fn draw(frame: &mut Frame, app: &App) {
    let outer = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Length(3),
            Constraint::Min(5),
            Constraint::Length(2),
        ])
        .split(frame.area());

    draw_header(frame, outer[0], app);
    if app.nav_hidden {
        draw_conversation(frame, outer[1], app);
    } else {
        let body = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(32), Constraint::Percentage(68)])
            .split(outer[1]);
        draw_sessions(frame, body[0], app);
        draw_conversation(frame, body[1], app);
    }
    draw_footer(frame, outer[2], app);
    if let Some(modal) = &app.modal {
        draw_modal(frame, modal);
    }
    if let Some(selected) = app.queue_overlay {
        draw_queue_pane(frame, app, selected);
    }
    if let Some(approval) = &app.pending_approval {
        draw_approval(frame, approval);
    }
    if let Some(scroll) = app.commands_scroll {
        draw_commands_pane(frame, scroll);
    }
    if let Some(question) = &app.pending_question {
        draw_question(frame, question);
    }
}

fn draw_queue_pane(frame: &mut Frame, app: &App, selected: usize) {
    let area = centered_rect(72, 60, frame.area());
    frame.render_widget(Clear, area);
    let mut lines = vec![
        Line::styled(
            format!(
                "{} queued message(s), first in first out",
                app.queue_items.len()
            ),
            Style::default().fg(Color::DarkGray),
        ),
        Line::default(),
    ];
    for (index, item) in app.queue_items.iter().enumerate() {
        let marker = if index == selected { "> " } else { "  " };
        let preview: String = item.text.replace('\n', " ⏎ ").chars().take(120).collect();
        let style = if index == selected {
            Style::default()
                .fg(Color::Cyan)
                .add_modifier(Modifier::BOLD)
        } else {
            Style::default()
        };
        lines.push(Line::styled(
            format!("{marker}{}. {preview}", index + 1),
            style,
        ));
    }
    lines.push(Line::default());
    lines.push(Line::styled(
        "j/k select · K/J move up/down · d delete · Esc close",
        Style::default().fg(Color::DarkGray),
    ));
    frame.render_widget(
        Paragraph::new(lines)
            .block(
                Block::default()
                    .title(" Message queue ")
                    .borders(Borders::ALL)
                    .border_style(Style::default().fg(Color::Cyan)),
            )
            .wrap(Wrap { trim: false }),
        area,
    );
}

fn draw_header(frame: &mut Frame, area: Rect, app: &App) {
    let app_name = match app.health.app_name.trim() {
        "" => "MyHarness",
        name => name,
    };
    let tick = app.anim.frame;
    let busy = app.run_state != RunState::Idle;
    let mut spans = vec![
        Span::styled(
            if busy { format!(" {} ", crate::anim::spinner(tick)) } else { format!(" {} ", glyph::DIAMOND) },
            Style::default().fg(Color::Magenta).add_modifier(Modifier::BOLD),
        ),
        Span::styled(
            app_name.to_owned(),
            Style::default().fg(Color::Magenta).add_modifier(Modifier::BOLD),
        ),
        Span::styled(format!(" · {}  ", app.backend_url), Style::default().fg(Color::DarkGray)),
    ];
    spans.push(Span::styled("approval: ", Style::default().fg(Color::DarkGray)));
    spans.push(Span::styled(
        value_or(&app.health.approval_mode, "unknown").to_owned(),
        Style::default().fg(match app.health.approval_mode.as_str() {
            "auto_approve" => Color::Yellow,
            "always_ask" => Color::Green,
            _ => Color::Cyan,
        }),
    ));
    frame.render_widget(
        Paragraph::new(Line::from(spans)).block(
            Block::default()
                .borders(Borders::ALL)
                .border_style(Style::default().fg(Color::DarkGray)),
        ),
        area,
    );
}

fn draw_sessions(frame: &mut Frame, area: Rect, app: &App) {
    let items: Vec<ListItem> = app
        .rows
        .iter()
        .map(|row| {
            ListItem::new(nav_line(
                row,
                app.active_session_id.as_deref(),
                &app.collapsed,
            ))
        })
        .collect();
    let title = format!(
        " Projects ({}) · Items ({}) ",
        app.tree.projects.len(),
        app.rows.len()
    );
    let list = List::new(items)
        .block(
            Block::default()
                .title(title)
                .borders(Borders::ALL)
                .border_style(pane_border(app.pane_focus == PaneFocus::Navigator)),
        )
        .highlight_style(
            Style::default()
                .bg(Color::DarkGray)
                .add_modifier(Modifier::BOLD),
        )
        .highlight_symbol("› ");
    let mut state =
        ListState::default().with_selected((!app.rows.is_empty()).then_some(app.cursor));
    frame.render_stateful_widget(list, area, &mut state);
}

fn draw_conversation(frame: &mut Frame, area: Rect, app: &App) {
    if app.active_session_id.is_none() {
        draw_transcript(frame, area, app);
        return;
    }
    let rows = wrap_rows(&app.composer.text, composer_text_width(area.width));
    // The transcript keeps at least its 5-row minimum; the composer grows into
    // whatever is left, up to COMPOSER_MAX_ROWS, and scrolls beyond that.
    let room = area.height.saturating_sub(8).clamp(1, COMPOSER_MAX_ROWS);
    let draft_rows = (rows.len().min(u16::MAX as usize) as u16).clamp(1, room);
    let show_plan = app.show_plan();
    let plan_height = if show_plan {
        (app.plan_items.len() as u16).saturating_add(3).min(10)
    } else {
        0
    };
    let constraints = if show_plan {
        vec![
            Constraint::Min(5),
            Constraint::Length(plan_height),
            Constraint::Length(draft_rows + 2),
            Constraint::Length(1),
        ]
    } else {
        vec![
            Constraint::Min(5),
            Constraint::Length(draft_rows + 2),
            Constraint::Length(1),
        ]
    };
    let chunks = Layout::default()
        .direction(Direction::Vertical)
        .constraints(constraints)
        .split(area);
    draw_transcript(frame, chunks[0], app);
    let composer_index = if show_plan {
        draw_plan(frame, chunks[1], app);
        2
    } else {
        1
    };
    draw_inline_composer(frame, chunks[composer_index], app, &rows);
    if let Some(search) = &app.search {
        draw_search_bar(frame, chunks[composer_index + 1], search);
    } else {
        draw_composer_status(frame, chunks[composer_index + 1], app);
    }
}

fn draw_plan(frame: &mut Frame, area: Rect, app: &App) {
    let tick = app.anim.frame;
    let total = app.plan_items.len();
    let done = app
        .plan_items
        .iter()
        .filter(|item| item.status == "completed")
        .count();
    let finished = !app.has_active_plan();
    let accent = if finished { Color::Green } else { Color::Cyan };

    let mut title = vec![Span::styled(
        " Plan ",
        Style::default().fg(accent).add_modifier(Modifier::BOLD),
    )];
    if finished {
        title.push(Span::styled(
            "✓ complete ",
            Style::default().fg(Color::Green).add_modifier(Modifier::BOLD),
        ));
    }
    let block = Block::default()
        .title(Line::from(title))
        .borders(Borders::ALL)
        .border_style(Style::default().fg(accent));
    let inner = block.inner(area);
    frame.render_widget(block, area);
    if inner.height == 0 || inner.width == 0 {
        return;
    }
    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Length(1), Constraint::Min(0)])
        .split(inner);

    // Progress row: an eased bar with a done/total readout.
    let percent = (app.anim.plan_progress * 100.0).round() as u32;
    let readout = format!(" {done}/{total} · {percent:>3}% ");
    let bar_width = (inner.width as usize)
        .saturating_sub(readout.chars().count() + 1)
        .max(1);
    let mut bar = vec![Span::raw(" ")];
    bar.extend(crate::anim::progress_bar(
        app.anim.plan_progress,
        bar_width,
        Style::default().fg(accent),
        Style::default().fg(Color::DarkGray),
    ));
    bar.push(Span::styled(
        readout,
        Style::default().fg(accent).add_modifier(Modifier::BOLD),
    ));
    frame.render_widget(Paragraph::new(Line::from(bar)), rows[0]);

    let lines: Vec<Line> = app
        .plan_items
        .iter()
        .enumerate()
        .map(|(index, item)| plan_line(index, item, tick))
        .collect();
    let viewport = rows[1].height as usize;
    let active = app
        .plan_items
        .iter()
        .position(|item| item.status == "in_progress")
        .unwrap_or_else(|| total.saturating_sub(1));
    let scroll = active
        .saturating_sub(viewport.saturating_sub(1))
        .min(u16::MAX as usize) as u16;
    frame.render_widget(
        Paragraph::new(lines)
            .scroll((scroll, 0))
            .wrap(Wrap { trim: false }),
        rows[1],
    );
}

fn plan_line(index: usize, item: &crate::app::PlanItem, tick: u64) -> Line<'static> {
    let number = Span::styled(
        format!(" {:>2}. ", index + 1),
        Style::default().fg(Color::DarkGray),
    );
    match item.status.as_str() {
        "completed" => Line::from(vec![
            number,
            Span::styled("✓ ", Style::default().fg(Color::Green).add_modifier(Modifier::BOLD)),
            Span::styled(
                item.content.clone(),
                Style::default()
                    .fg(Color::DarkGray)
                    .add_modifier(Modifier::CROSSED_OUT),
            ),
        ]),
        "in_progress" => {
            let mut spans = vec![
                number,
                Span::styled(
                    format!("{} ", crate::anim::spinner(tick)),
                    Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD),
                ),
            ];
            spans.extend(crate::anim::shimmer(
                &item.content,
                tick,
                Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD),
                Color::White,
            ));
            Line::from(spans)
        }
        _ => Line::from(vec![
            number,
            Span::styled("○ ", Style::default().fg(Color::DarkGray)),
            Span::raw(item.content.clone()),
        ]),
    }
}

/// Columns available to draft text inside the composer block.
pub(crate) fn composer_text_width(area_width: u16) -> usize {
    area_width.saturating_sub(2 + COMPOSER_GUTTER).max(1) as usize
}

/// Soft-wrap `text` into display rows of at most `width` columns, returning the
/// byte range each row covers. Rows break after the last space that fits, and
/// fall back to a hard break for words longer than the composer is wide.
pub(crate) fn wrap_rows(text: &str, width: usize) -> Vec<Range<usize>> {
    let width = width.max(1);
    let mut rows = Vec::new();
    let mut offset = 0;
    for line in text.split('\n') {
        wrap_line(text, offset, offset + line.len(), width, &mut rows);
        offset += line.len() + 1;
    }
    rows
}

fn wrap_line(text: &str, start: usize, end: usize, width: usize, rows: &mut Vec<Range<usize>>) {
    let mut cursor = start;
    loop {
        let mut hard_break = None;
        let mut last_space = None;
        for (column, (index, character)) in text[cursor..end].char_indices().enumerate() {
            if column == width {
                hard_break = Some(cursor + index);
                break;
            }
            if index > 0 && character == ' ' {
                last_space = Some(cursor + index);
            }
        }
        let Some(hard_break) = hard_break else {
            rows.push(cursor..end);
            return;
        };
        // Breaking after the space keeps it on the row it terminates, which is
        // what a trailing-space-preserving wrap looks like in other composers.
        let split = match last_space {
            Some(space) if space + 1 > cursor && space < hard_break => space + 1,
            _ => hard_break,
        };
        rows.push(cursor..split);
        cursor = split;
        if cursor >= end {
            rows.push(end..end);
            return;
        }
    }
}

fn rows_column(text: &str, row_start: usize, offset: usize) -> usize {
    text[row_start..offset].chars().count()
}

/// Locate a byte cursor within wrapped rows as a (row, column) pair.
pub(crate) fn composer_cursor(text: &str, rows: &[Range<usize>], cursor: usize) -> (usize, usize) {
    let index = rows
        .iter()
        .rposition(|row| row.start <= cursor)
        .unwrap_or(0);
    let Some(row) = rows.get(index) else {
        return (0, 0);
    };
    (index, rows_column(text, row.start, cursor.min(row.end)))
}

fn draw_inline_composer(frame: &mut Frame, area: Rect, app: &App, rows: &[Range<usize>]) {
    let focused = app.pane_focus == PaneFocus::Conversation;
    let text = &app.composer.text;
    let lines: Vec<Line> = rows
        .iter()
        .enumerate()
        .map(|(index, row)| {
            Line::from(vec![
                Span::styled(
                    if index == 0 && focused { "> " } else { "  " },
                    Style::default().fg(Color::Cyan),
                ),
                Span::raw(text[row.clone()].to_owned()),
            ])
        })
        .collect();
    let viewport = area.height.saturating_sub(2).max(1);
    let (cursor_row, cursor_column) = composer_cursor(text, rows, app.composer.cursor);
    let scroll = composer_scroll(cursor_row, rows.len(), viewport);
    let title = if app.composer.images.is_empty() {
        " Message ".to_owned()
    } else {
        format!(
            " Message ({} image{} attached, Backspace on empty line to remove) ",
            app.composer.images.len(),
            if app.composer.images.len() == 1 {
                ""
            } else {
                "s"
            }
        )
    };
    frame.render_widget(
        Paragraph::new(lines)
            .block(
                Block::default()
                    .title(title)
                    .borders(Borders::ALL)
                    .border_style(pane_border(focused)),
            )
            .scroll((scroll, 0)),
        area,
    );
    if focused && !app.composer.state.submitting {
        // A real terminal cursor keeps copying the draft free of a placeholder
        // glyph and lets the terminal blink it where the next character lands.
        let column =
            (cursor_column.min(u16::MAX as usize) as u16).saturating_add(1 + COMPOSER_GUTTER);
        let row = (cursor_row.min(u16::MAX as usize) as u16).saturating_sub(scroll);
        frame.set_cursor_position((
            (area.x + column).min(area.x + area.width.saturating_sub(1)),
            (area.y + 1 + row).min(area.y + area.height.saturating_sub(1)),
        ));
    }
}

/// Keep the cursor row inside the composer viewport, preferring to show the
/// tail of the draft once it is taller than the visible area.
pub(crate) fn composer_scroll(cursor_row: usize, total_rows: usize, viewport: u16) -> u16 {
    let viewport = viewport.max(1) as usize;
    if total_rows <= viewport {
        return 0;
    }
    let max_scroll = total_rows - viewport;
    (cursor_row + 1).saturating_sub(viewport).min(max_scroll) as u16
}

fn draw_composer_status(frame: &mut Frame, area: Rect, app: &App) {
    if !app.composer.state.submitting && app.composer.state.error.is_none() {
        if let Some(line) = run_status_line(app) {
            frame.render_widget(Paragraph::new(line), area);
            return;
        }
    }
    let focused = app.pane_focus == PaneFocus::Conversation;
    let status = if app.composer.state.submitting {
        "Sending…"
    } else if let Some(error) = &app.composer.state.error {
        error
    } else if focused {
        FOCUSED_COMPOSER_HINT
    } else {
        "Tab or i focuses the conversation"
    };
    let mut spans = Vec::new();
    if app.composer.state.submitting {
        spans.push(Span::styled(
            format!(" {}", crate::anim::spinner(app.anim.frame)),
            Style::default().fg(Color::Cyan),
        ));
    }
    let status_color = if app.composer.state.error.is_some() {
        Color::Red
    } else {
        Color::DarkGray
    };
    spans.push(Span::styled(
        format!(" {status}"),
        Style::default().fg(status_color),
    ));
    frame.render_widget(Paragraph::new(Line::from(spans)), area);
}

/// The live "working" line under the composer while a session run is busy:
/// spinner, a shimmering state label, elapsed time and what keys do now.
fn run_status_line(app: &App) -> Option<Line<'static>> {
    if app.run_state == RunState::Idle {
        return None;
    }
    let tick = app.anim.frame;
    let (marker, label, color, hint) = match app.run_state {
        RunState::Idle => return None,
        RunState::Running => (
            crate::anim::spinner(tick),
            "Working…",
            Color::Cyan,
            "Enter queues a message · Ctrl+C cancels",
        ),
        RunState::WaitingApproval => (
            if crate::anim::blink(tick) { glyph::DIAMOND } else { glyph::DIAMOND_OPEN },
            "Waiting for your approval",
            Color::Yellow,
            "y approve · n deny",
        ),
        RunState::WaitingInput => (
            if crate::anim::blink(tick) { "?" } else { " " },
            "Waiting for your answer",
            Color::Magenta,
            "Enter answers · Ctrl+C cancels",
        ),
        RunState::Cancelling => (
            crate::anim::spinner(tick),
            "Cancelling…",
            Color::Red,
            "stopping the run",
        ),
    };
    let base = Style::default().fg(color).add_modifier(Modifier::BOLD);
    let mut spans = vec![Span::styled(format!(" {marker} "), base)];
    if app.run_state == RunState::Running || app.run_state == RunState::Cancelling {
        spans.extend(crate::anim::shimmer(label, tick, base, Color::White));
    } else {
        spans.push(Span::styled(label, base));
    }
    if let Some(started) = app.anim.run_started {
        spans.push(Span::styled(
            format!("  {}", crate::anim::elapsed(started.elapsed())),
            Style::default().fg(color),
        ));
    }
    if !app.queue_items.is_empty() {
        spans.push(Span::styled(
            format!(" · {} queued", app.queue_items.len()),
            Style::default().fg(Color::Magenta),
        ));
    }
    spans.push(Span::styled(
        format!("  ·  {hint}"),
        Style::default().fg(Color::DarkGray),
    ));
    Some(Line::from(spans))
}

fn nav_line<'a>(
    row: &'a NavRow,
    active_id: Option<&str>,
    collapsed: &std::collections::HashSet<NavKey>,
) -> Line<'a> {
    match row {
        NavRow::Project { id, name, root } => {
            let folded = collapsed.contains(&NavKey::Project(id.clone()));
            Line::from(vec![
                Span::styled(fold_marker(folded), Style::default().fg(Color::Yellow)),
                Span::styled(name, Style::default().add_modifier(Modifier::BOLD)),
                Span::styled(format!("  {root}"), Style::default().fg(Color::DarkGray)),
            ])
        }
        NavRow::Session(session) => session_line(session, active_id),
    }
}

/// Folder indicator: a down triangle when expanded, a chevron when collapsed.
/// Both render on Windows consoles (the collapsed chevron avoids the small
/// right triangle that was tofu in the composer).
fn fold_marker(folded: bool) -> &'static str {
    if folded {
        "> "
    } else {
        "▾ "
    }
}

fn session_line<'a>(row: &'a SessionRow, active_id: Option<&str>) -> Line<'a> {
    let active = if active_id == Some(row.meta.id.as_str()) {
        "*"
    } else {
        " "
    };
    let provider = match row.meta.provider.as_str() {
        "codex-app-server" => "cdx",
        "claude-agent" => "cld",
        _ => "nat",
    };
    let title = if row.meta.title.is_empty() {
        row.meta.id.as_str()
    } else {
        row.meta.title.as_str()
    };
    Line::from(vec![
        Span::styled(
            format!("  {active} [{provider}] "),
            Style::default().fg(Color::Cyan),
        ),
        Span::raw(if row.meta.kind == "agent_run" {
            format!("{} · Run {}", row.meta.agent, row.meta.agent_run_number)
        } else {
            title.to_owned()
        }),
    ])
}

fn draw_transcript(frame: &mut Frame, area: Rect, app: &App) {
    let lines: Vec<Line> = if app.transcript.is_empty() {
        vec![Line::styled(
            match app.active_session_id {
                Some(_) => "Waiting for session events…",
                None => "No sessions available.",
            },
            Style::default().fg(Color::DarkGray),
        )]
    } else {
        let current_match = app
            .search
            .as_ref()
            .and_then(|search| search.matches.get(search.current).copied());
        // The newest tool call spins while the run is still on it.
        let running_tool = (app.run_state == RunState::Running)
            .then(|| app.transcript.len() - 1)
            .filter(|last| app.transcript[*last].kind == EntryKind::Tool);
        app.transcript
            .iter()
            .enumerate()
            .flat_map(|(index, entry)| {
                let live = Live {
                    tick: app.anim.frame,
                    streaming: app.streaming_index() == Some(index),
                    working_tool: running_tool == Some(index),
                };
                let mut lines = entry_lines(entry, live);
                let modifier = if current_match == Some(index) {
                    Some(Modifier::REVERSED)
                } else if app
                    .search
                    .as_ref()
                    .is_some_and(|search| search.matches.binary_search(&index).is_ok())
                {
                    Some(Modifier::UNDERLINED)
                } else {
                    None
                };
                if let Some(modifier) = modifier {
                    for line in &mut lines {
                        for span in &mut line.spans {
                            span.style = span.style.add_modifier(modifier);
                        }
                    }
                }
                lines
            })
            .collect()
    };
    let viewport = area.height.saturating_sub(2);
    let inner_width = area.width.saturating_sub(2).max(1);
    let paragraph = Paragraph::new(Text::from(lines)).wrap(Wrap { trim: false });
    let visual_line_count = paragraph.line_count(inner_width).min(u16::MAX as usize) as u16;
    let bottom = visual_line_count.saturating_sub(viewport);
    let scroll = bottom.saturating_sub(app.scroll_from_bottom.min(bottom));
    let title = transcript_title(app);
    frame.render_widget(
        paragraph
            .block(
                Block::default()
                    .title(title)
                    .borders(Borders::ALL)
                    .border_style(pane_border(app.pane_focus == PaneFocus::Conversation)),
            )
            .scroll((scroll, 0)),
        area,
    );
}

fn transcript_title(app: &App) -> Line<'static> {
    let Some(row) = app.active() else {
        return Line::from(" Transcript ");
    };
    let tick = app.anim.frame;
    let dim = Style::default().fg(Color::DarkGray);
    let (dot, dot_color) = if app.connection == "connected" {
        ("●", Color::Green)
    } else if app.connection_pending() {
        ("●", crate::anim::pulse(tick, Color::Yellow, Color::DarkGray))
    } else {
        ("●", Color::Red)
    };
    let (state_marker, state_color) = match app.run_state {
        RunState::Idle => ("", Color::DarkGray),
        RunState::Running => (crate::anim::spinner(tick), Color::Cyan),
        RunState::WaitingApproval => (glyph::DIAMOND, crate::anim::pulse(tick, Color::Yellow, Color::DarkGray)),
        RunState::WaitingInput => ("?", crate::anim::pulse(tick, Color::Magenta, Color::DarkGray)),
        RunState::Cancelling => (crate::anim::spinner(tick), Color::Red),
    };
    let mut spans = vec![
        Span::styled(
            format!(" {} ", row.meta.title),
            Style::default().add_modifier(Modifier::BOLD),
        ),
        Span::styled(format!("· {} · ", row.meta.provider), dim),
        Span::styled(format!("{dot} "), Style::default().fg(dot_color)),
        Span::styled(app.connection.clone(), dim),
        Span::styled(" · ", dim),
    ];
    if !state_marker.is_empty() {
        spans.push(Span::styled(
            format!("{state_marker} "),
            Style::default().fg(state_color).add_modifier(Modifier::BOLD),
        ));
    }
    spans.push(Span::styled(
        app.run_state.label().to_owned(),
        Style::default().fg(if app.run_state == RunState::Idle {
            Color::DarkGray
        } else {
            state_color
        }),
    ));
    spans.push(Span::styled(
        format!(" · queue {} ", app.queue_items.len()),
        if app.queue_items.is_empty() {
            dim
        } else {
            Style::default().fg(Color::Magenta)
        },
    ));
    Line::from(spans)
}

/// Per-frame facts an entry needs to draw its live parts.
#[derive(Clone, Copy, Default)]
struct Live {
    tick: u64,
    /// The assistant reply is still streaming: show a blinking caret.
    streaming: bool,
    /// The newest tool call of a running turn: spin instead of a dot.
    working_tool: bool,
}

fn entry_lines(entry: &TranscriptEntry, live: Live) -> Vec<Line<'static>> {
    let mut lines = match entry.kind {
        EntryKind::User => user_lines(&entry.text),
        EntryKind::Assistant => assistant_lines(&entry.text),
        EntryKind::Thinking => labelled_lines(
            &entry.text,
            glyph::THINK,
            Style::default().fg(Color::DarkGray).add_modifier(Modifier::BOLD | Modifier::ITALIC),
            "  │ ",
            Style::default().fg(Color::DarkGray).add_modifier(Modifier::ITALIC),
        ),
        EntryKind::Tool => tool_lines(&entry.text, live),
        EntryKind::Error => entry
            .text
            .lines()
            .enumerate()
            .map(|(index, line)| {
                Line::from(vec![
                    Span::styled(
                        format!("{} ", if index == 0 { glyph::CROSS } else { " " }),
                        Style::default().fg(Color::Red).add_modifier(Modifier::BOLD),
                    ),
                    Span::styled(
                        line.to_owned(),
                        Style::default().fg(Color::Red).add_modifier(Modifier::BOLD),
                    ),
                ])
            })
            .collect(),
        EntryKind::Status => entry
            .text
            .lines()
            .enumerate()
            .map(|(index, line)| {
                Line::from(vec![
                    Span::styled(
                        if index == 0 { "› " } else { "  " },
                        Style::default().fg(Color::Green).add_modifier(Modifier::BOLD),
                    ),
                    Span::styled(line.to_owned(), Style::default().fg(Color::Green)),
                ])
            })
            .collect(),
        EntryKind::Muted => entry
            .text
            .lines()
            .map(|line| Line::styled(line.to_owned(), Style::default().fg(Color::DarkGray)))
            .collect(),
    };
    if live.streaming {
        let caret = Span::styled(
            if crate::anim::blink(live.tick) { "▌" } else { " " },
            Style::default().fg(Color::Magenta),
        );
        match lines.last_mut() {
            Some(line) => line.spans.push(caret),
            None => lines.push(Line::from(caret)),
        }
    }
    let alignment = if entry.kind == EntryKind::User {
        Alignment::Right
    } else {
        Alignment::Left
    };
    for line in &mut lines {
        line.alignment = Some(alignment);
    }
    lines.push(Line::default());
    lines
}

fn user_lines(text: &str) -> Vec<Line<'static>> {
    let mut parts = text.lines();
    let label = parts.next().unwrap_or("You").to_owned();
    let mut lines = vec![Line::from(vec![
        Span::styled(
            label,
            Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD),
        ),
    ])];
    lines.extend(parts.map(|line| {
        Line::from(vec![
            Span::styled(line.to_owned(), Style::default().fg(Color::White)),
            Span::styled(" │", Style::default().fg(Color::Cyan)),
        ])
    }));
    lines
}

/// A bold header line (the entry's first line) and a gutter on the rest.
fn labelled_lines(
    text: &str,
    marker: &'static str,
    header: Style,
    gutter: &'static str,
    body: Style,
) -> Vec<Line<'static>> {
    let mut parts = text.lines();
    let mut lines = vec![Line::from(vec![
        Span::styled(format!("{marker} "), header),
        Span::styled(parts.next().unwrap_or("").to_owned(), header),
    ])];
    lines.extend(parts.map(|line| {
        Line::from(vec![
            Span::styled(gutter, body.remove_modifier(Modifier::ITALIC)),
            Span::styled(line.to_owned(), body),
        ])
    }));
    lines
}

fn tool_lines(text: &str, live: Live) -> Vec<Line<'static>> {
    text.lines()
        .enumerate()
        .map(|(index, line)| {
            if index == 0 {
                if let Some(label) = line.strip_prefix("● ") {
                    let (marker, color) = if live.working_tool {
                        (crate::anim::spinner(live.tick), Color::Cyan)
                    } else {
                        ("●", Color::Yellow)
                    };
                    let mut spans = vec![Span::styled(
                        format!("{marker} "),
                        Style::default().fg(color).add_modifier(Modifier::BOLD),
                    )];
                    if live.working_tool {
                        spans.extend(crate::anim::shimmer(
                            label,
                            live.tick,
                            Style::default().fg(Color::Yellow),
                            Color::White,
                        ));
                    } else {
                        spans.push(Span::styled(label.to_owned(), Style::default().fg(Color::Yellow)));
                    }
                    return Line::from(spans);
                }
            }
            let trimmed = line.trim_start();
            let style = if trimmed.starts_with("failed:") {
                Style::default().fg(Color::Red)
            } else if trimmed.starts_with("ok:") {
                Style::default().fg(Color::DarkGray)
            } else {
                Style::default().fg(Color::Yellow)
            };
            Line::styled(line.to_owned(), style)
        })
        .collect()
}

/// Assistant replies: a header, then a light Markdown pass (headings,
/// bullets, quotes, rules, fenced code, `inline code` and **bold**) so
/// structure reads at a glance without a full Markdown engine.
fn assistant_lines(text: &str) -> Vec<Line<'static>> {
    let mut parts = text.lines();
    let header = Style::default().fg(Color::Magenta).add_modifier(Modifier::BOLD);
    let mut lines = vec![Line::from(vec![
        Span::styled(format!("{} ", glyph::DIAMOND), header),
        Span::styled(parts.next().unwrap_or("Assistant").to_owned(), header),
    ])];
    let mut in_code = false;
    let code_gutter = Style::default().fg(Color::DarkGray);
    for raw in parts {
        let trimmed = raw.trim_start();
        if let Some(lang) = trimmed.strip_prefix("```") {
            if in_code {
                lines.push(Line::styled(format!("  {}", glyph::CODE_BOTTOM), code_gutter));
            } else {
                let lang = lang.trim();
                lines.push(Line::styled(
                    if lang.is_empty() {
                        format!("  {}", glyph::CODE_TOP)
                    } else {
                        format!("  {} {lang}", glyph::CODE_TOP)
                    },
                    code_gutter,
                ));
            }
            in_code = !in_code;
            continue;
        }
        if in_code {
            lines.push(Line::from(vec![
                Span::styled("  │ ", code_gutter),
                Span::styled(raw.to_owned(), Style::default().fg(Color::LightYellow)),
            ]));
            continue;
        }
        lines.push(markdown_line(raw));
    }
    lines
}

fn markdown_line(raw: &str) -> Line<'static> {
    let trimmed = raw.trim_start();
    let indent = &raw[..raw.len() - trimmed.len()];
    let body = Style::default().fg(Color::White);
    if trimmed.starts_with('#') {
        let level = trimmed.chars().take_while(|c| *c == '#').count();
        if let Some(title) = trimmed[level..].strip_prefix(' ') {
            let mut style = Style::default().fg(Color::Magenta).add_modifier(Modifier::BOLD);
            if level == 1 {
                style = style.add_modifier(Modifier::UNDERLINED);
            }
            let mut spans = vec![Span::raw("  ")];
            spans.extend(inline_spans(title, style));
            return Line::from(spans);
        }
    }
    if !trimmed.is_empty() && trimmed.len() >= 3 && trimmed.chars().all(|c| c == '-' || c == '*' || c == '_') {
        return Line::styled(format!("  {}", "─".repeat(24)), Style::default().fg(Color::DarkGray));
    }
    if let Some(quote) = trimmed.strip_prefix('>') {
        let mut spans = vec![Span::styled(format!("  {indent}│ "), Style::default().fg(Color::DarkGray))];
        spans.extend(inline_spans(
            quote.trim_start(),
            Style::default().fg(Color::Gray).add_modifier(Modifier::ITALIC),
        ));
        return Line::from(spans);
    }
    for bullet in ["- ", "* ", "+ "] {
        if let Some(item) = trimmed.strip_prefix(bullet) {
            let (marker, item) = if let Some(rest) = item.strip_prefix("[x] ").or_else(|| item.strip_prefix("[X] ")) {
                (Span::styled("✓ ", Style::default().fg(Color::Green)), rest)
            } else if let Some(rest) = item.strip_prefix("[ ] ") {
                (Span::styled("○ ", Style::default().fg(Color::DarkGray)), rest)
            } else {
                (Span::styled("• ", Style::default().fg(Color::Magenta)), item)
            };
            let mut spans = vec![Span::raw(format!("  {indent}")), marker];
            spans.extend(inline_spans(item, body));
            return Line::from(spans);
        }
    }
    let mut spans = vec![Span::raw("  ")];
    spans.extend(inline_spans(raw, body));
    Line::from(spans)
}

/// `code` and **bold** inside a line; unmatched markers stay literal.
fn inline_spans(text: &str, base: Style) -> Vec<Span<'static>> {
    let mut spans = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let tick = rest.find('`');
        let bold = rest.find("**");
        let next = match (tick, bold) {
            (Some(t), Some(b)) => Some((t.min(b), t < b)),
            (Some(t), None) => Some((t, true)),
            (None, Some(b)) => Some((b, false)),
            (None, None) => None,
        };
        let Some((start, is_code)) = next else {
            spans.push(Span::styled(rest.to_owned(), base));
            break;
        };
        let marker = if is_code { "`" } else { "**" };
        let after = &rest[start + marker.len()..];
        let Some(end) = after.find(marker).filter(|end| *end > 0) else {
            spans.push(Span::styled(rest[..start + marker.len()].to_owned(), base));
            rest = after;
            continue;
        };
        if start > 0 {
            spans.push(Span::styled(rest[..start].to_owned(), base));
        }
        let inner = after[..end].to_owned();
        spans.push(if is_code {
            Span::styled(inner, Style::default().fg(Color::LightYellow))
        } else {
            Span::styled(inner, base.add_modifier(Modifier::BOLD))
        });
        rest = &after[end + marker.len()..];
    }
    spans
}

fn draw_search_bar(frame: &mut Frame, area: Rect, search: &SearchState) {
    let summary = if search.query.is_empty() {
        "type to search the transcript".to_owned()
    } else if search.matches.is_empty() {
        "no matches".to_owned()
    } else {
        format!("match {}/{}", search.current + 1, search.matches.len())
    };
    let line = Line::from(vec![
        Span::styled(
            " Search: ",
            Style::default()
                .fg(Color::Cyan)
                .add_modifier(Modifier::BOLD),
        ),
        Span::raw(search.query.clone()),
        Span::styled("│", Style::default().fg(Color::Cyan)),
        Span::styled(
            format!("  {summary}  ·  Enter/↑ prev · ↓ next · Esc close"),
            Style::default().fg(Color::DarkGray),
        ),
    ]);
    frame.render_widget(Paragraph::new(line), area);
}

fn draw_footer(frame: &mut Frame, area: Rect, app: &App) {
    let model = value_or(app.health.display_model(), "unknown model");
    let left = if let Some(notice) = &app.notice {
        format!(" {notice}")
    } else {
        format!(" {model} · {}", app.history_label)
    };
    let right = footer_right(app);
    let chunks = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(45), Constraint::Percentage(55)])
        .split(area);
    frame.render_widget(
        Paragraph::new(left).style(Style::default().fg(Color::DarkGray)),
        chunks[0],
    );
    frame.render_widget(
        Paragraph::new(right)
            .alignment(Alignment::Right)
            .style(Style::default().fg(Color::DarkGray)),
        chunks[1],
    );
}

fn footer_right(app: &App) -> String {
    if app.search.is_some() {
        "Enter/↑ prev · ↓ next · Esc close search ".to_owned()
    } else if app.pending_question.is_some() {
        "Enter answer · ↑/↓ select · Ctrl+C cancel run ".to_owned()
    } else if app.pending_approval.is_some() {
        "y approve · n deny · c cancel · q quit ".to_owned()
    } else if matches!(app.modal, Some(Modal::Delete(_))) {
        "y/Enter delete · n/Esc cancel ".to_owned()
    } else if app.modal.is_some() {
        "Tab focus · Enter confirm · Esc cancel ".to_owned()
    } else if app.pane_focus == PaneFocus::Conversation {
        let context = app
            .context_percent
            .map(|percent| format!("{percent:.1}% context · "))
            .unwrap_or_default();
        let threads = if app.nav_hidden { "show" } else { "hide" };
        format!("{context}Enter send · Ctrl+F search · Ctrl+T {threads} threads · Esc navigator · Tab panes ")
    } else {
        "Tab panes · Enter open/fold · Ctrl+F search · Ctrl+T hide threads · i chat · u queue · c cancel · d delete · p/t/n create · q quit "
            .to_owned()
    }
}

fn draw_modal(frame: &mut Frame, modal: &Modal) {
    let area = centered_rect(70, 60, frame.area());
    frame.render_widget(Clear, area);
    let (title, lines, error, submitting) = match modal {
        Modal::Project(form) => (
            " Create project ",
            vec![
                Line::styled(
                    "A workspace root can belong to only one project; an existing root opens that project.",
                    Style::default().fg(Color::DarkGray),
                ),
                field_line("Name", &form.name, form.focus == FormFocus::First),
                field_line(
                    "Workspace root",
                    &form.root,
                    form.focus == FormFocus::Second,
                ),
                submit_line(form.focus == FormFocus::Submit, "Create project"),
            ],
            form.state.error.as_deref(),
            form.state.submitting,
        ),
        Modal::Session(form) => {
            let provider = form
                .providers
                .get(form.provider_index)
                .map(|provider| provider.label())
                .unwrap_or("Unavailable");
            (
                " Create session ",
                vec![
                    Line::styled(
                        format!("Project: {}", form.project_name),
                        Style::default().fg(Color::DarkGray),
                    ),
                    field_line(
                        "Title (optional)",
                        &form.title,
                        form.focus == FormFocus::First,
                    ),
                    field_line("Provider ←/→", provider, form.focus == FormFocus::Second),
                    submit_line(form.focus == FormFocus::Submit, "Create and open session"),
                ],
                form.state.error.as_deref(),
                form.state.submitting,
            )
        }
        Modal::Delete(form) => {
            let detail = match &form.target {
                DeleteTarget::Project { session_count, .. } => format!(
                    "Removes the project and {session_count} session(s) from the Harness; workspace files stay untouched."
                ),
                DeleteTarget::Session { .. } => {
                    "Removes the transcript, events, attachments, and session data.".to_owned()
                }
            };
            (
                " Confirm deletion ",
                vec![
                    Line::styled(
                        format!("Delete {}?", form.target.label()),
                        Style::default().fg(Color::Red).add_modifier(Modifier::BOLD),
                    ),
                    Line::raw(detail),
                    Line::styled(
                        "y or Enter deletes · n or Esc cancels",
                        Style::default().fg(Color::DarkGray),
                    ),
                ],
                form.state.error.as_deref(),
                form.state.submitting,
            )
        }
    };
    let mut content = lines;
    content.push(Line::default());
    if submitting {
        let progress = match modal {
            Modal::Delete(_) => "Deleting…",
            Modal::Project(_) | Modal::Session(_) => "Creating…",
        };
        content.push(Line::styled(
            progress,
            Style::default()
                .fg(Color::Yellow)
                .add_modifier(Modifier::BOLD),
        ));
    } else if let Some(error) = error {
        content.push(Line::styled(
            error.to_owned(),
            Style::default().fg(Color::Red),
        ));
    } else {
        let hint = match modal {
            Modal::Delete(_) => "y or Enter deletes · n or Esc cancels",
            Modal::Project(_) | Modal::Session(_) => {
                "Tab changes focus · Enter advances/submits · Esc cancels"
            }
        };
        content.push(Line::styled(hint, Style::default().fg(Color::DarkGray)));
    }
    frame.render_widget(
        Paragraph::new(content)
            .block(
                Block::default()
                    .title(title)
                    .borders(Borders::ALL)
                    .border_style(Style::default().fg(Color::Cyan)),
            )
            .wrap(Wrap { trim: false }),
        area,
    );
}

fn draw_commands_pane(frame: &mut Frame, scroll: u16) {
    let area = centered_rect(82, 82, frame.area());
    frame.render_widget(Clear, area);
    frame.render_widget(
        Paragraph::new(command_help_lines())
            .block(
                Block::default()
                    .title(" Commands ")
                    .borders(Borders::ALL)
                    .border_style(Style::default().fg(Color::Cyan)),
            )
            .wrap(Wrap { trim: false })
            .scroll((scroll, 0)),
        area,
    );
}

pub(crate) fn commands_max_scroll(terminal_width: u16, terminal_height: u16) -> u16 {
    let pane_width = terminal_width.saturating_mul(82) / 100;
    let pane_height = terminal_height.saturating_mul(82) / 100;
    let inner_width = pane_width.saturating_sub(2).max(1);
    let viewport = pane_height.saturating_sub(2);
    let paragraph = Paragraph::new(command_help_lines()).wrap(Wrap { trim: false });
    let visual_lines = paragraph.line_count(inner_width).min(u16::MAX as usize) as u16;
    visual_lines.saturating_sub(viewport)
}

fn command_help_lines() -> Vec<Line<'static>> {
    let command = Style::default()
        .fg(Color::Cyan)
        .add_modifier(Modifier::BOLD);
    let option = Style::default().fg(Color::Yellow);
    let muted = Style::default().fg(Color::DarkGray);
    vec![
        Line::styled("Session commands", command),
        Line::raw("Backend commands run only while the session is idle. Bare settings commands show the current effective value."),
        Line::default(),
        Line::styled("/commands", command),
        Line::raw("Open this local command reference. Available even while a run is active."),
        Line::default(),
        Line::styled("/compact", command),
        Line::raw("Compact the session's model context now, regardless of the threshold. Older image attachments become a text note. Native sessions only."),
        Line::default(),
        Line::styled("/help", command),
        Line::raw("Print the backend's command list into the transcript."),
        Line::default(),
        Line::styled("/clear", command),
        Line::raw("Clear the session's model context."),
        Line::default(),
        Line::styled("/chdir", command),
        Line::styled("  /chdir <directory>", option),
        Line::styled("  /chdir --reset    (alias: /chdir -)", option),
        Line::raw("Show, change, or reset the session working directory. Paths may be quoted and must be allowed existing directories."),
        Line::default(),
        Line::styled("/approve [always_ask|shell_only|auto_approve]", command),
        Line::raw("Show or set the session approval mode."),
        Line::default(),
        Line::styled("/verbose", command),
        Line::raw("Toggle detailed tool results, iterations, API metrics, context events, and run metrics."),
        Line::default(),
        Line::styled("/maxiters [positive integer]", command),
        Line::raw("Show or set the maximum agent iterations for this session."),
        Line::default(),
        Line::styled("/thinking [low|medium|high]", command),
        Line::raw("Show or set the session reasoning effort."),
        Line::default(),
        Line::styled("/skills [name]", command),
        Line::raw("List installed Harness skills or display one skill's complete instructions."),
        Line::default(),
        Line::styled("/create_agent <intent>", command),
        Line::raw("  Draft a reusable agent for review (native only)."),
        Line::styled("/remember [focus]", command),
        Line::raw("Save a project memory note written from this thread's findings (optionally only about the focus). Later threads in the project see it. Edit notes in the web Notes tab. Not in chats."),
        Line::default(),
        Line::styled("/model [native|codex|claude]", command),
        Line::styled("  Codex aliases: app-server | codex-app-server", option),
        Line::styled("  Claude alias: claude-agent", option),
        Line::raw("Show or switch the session model provider. Codex requires an available app-server; Claude requires the claude CLI."),
        Line::default(),
        Line::styled("Composer keys", command),
        Line::styled("  Ctrl+A / Ctrl+E", option),
        Line::raw("Jump to the start or end of the current draft line."),
        Line::styled("  Ctrl+W / Alt+Backspace", option),
        Line::raw("Delete the word before the cursor."),
        Line::styled("  Ctrl+K", option),
        Line::raw("Delete from the cursor to the end of the draft line."),
        Line::styled("  Ctrl+U", option),
        Line::raw("Clear the whole draft."),
        Line::styled("  Ctrl+P / Ctrl+N", option),
        Line::raw("Recall an older or newer sent message."),
        Line::default(),
        Line::styled(
            "↑/↓ or j/k scroll · PgUp/PgDn page · Home/End · Esc, Enter, or q closes",
            muted,
        ),
    ]
}

fn draw_question(frame: &mut Frame, question: &crate::app::QuestionPrompt) {
    let area = centered_rect(78, 72, frame.area());
    frame.render_widget(Clear, area);
    let mut lines = vec![
        Line::styled(
            question.question.clone(),
            Style::default()
                .fg(Color::Cyan)
                .add_modifier(Modifier::BOLD),
        ),
        Line::default(),
    ];
    for (index, option) in question.options.iter().enumerate() {
        let selected = index == question.selected_option && question.answer.text.trim().is_empty();
        lines.push(Line::styled(
            format!(
                "{} {}. {option}",
                if selected { ">" } else { " " },
                index + 1
            ),
            if selected {
                Style::default().fg(Color::Black).bg(Color::Cyan)
            } else {
                Style::default()
            },
        ));
    }
    if question.allow_free_text {
        if !question.options.is_empty() {
            lines.push(Line::default());
        }
        let mut answer = question.answer.text.clone();
        if !question.answer.state.submitting {
            answer.insert(question.answer.cursor.min(answer.len()), '│');
        }
        lines.push(Line::from(vec![
            Span::styled("Answer: ", Style::default().fg(Color::Cyan)),
            Span::raw(answer),
        ]));
    }
    lines.push(Line::default());
    if question.answer.state.submitting {
        lines.push(Line::styled(
            "Sending answer…",
            Style::default().fg(Color::Yellow),
        ));
    } else if let Some(error) = &question.answer.state.error {
        lines.push(Line::styled(error.clone(), Style::default().fg(Color::Red)));
    }
    let hint = match (question.options.is_empty(), question.allow_free_text) {
        (false, true) => {
            "↑/↓ or Tab select · type for a custom answer · Enter submit · Ctrl+C cancel run"
        }
        (false, false) => "↑/↓ or Tab select · Enter submit · Ctrl+C cancel run",
        (true, _) => "Type an answer · Enter submit · Ctrl+C cancel run",
    };
    lines.push(Line::styled(hint, Style::default().fg(Color::DarkGray)));
    frame.render_widget(
        Paragraph::new(lines)
            .block(
                Block::default()
                    .title(" Question — waiting for you ")
                    .borders(Borders::ALL)
                    .border_style(Style::default().fg(Color::Cyan)),
            )
            .wrap(Wrap { trim: false }),
        area,
    );
}

fn draw_approval(frame: &mut Frame, approval: &crate::app::ApprovalPrompt) {
    let area = centered_rect(78, 72, frame.area());
    frame.render_widget(Clear, area);
    let mut lines = vec![
        Line::styled(
            format!("Tool: {}", approval.tool_name),
            Style::default()
                .fg(Color::Yellow)
                .add_modifier(Modifier::BOLD),
        ),
        Line::default(),
    ];
    if !approval.warning.is_empty() {
        for line in approval.warning.lines() {
            lines.push(Line::styled(
                line.to_string(),
                Style::default().fg(Color::Red).add_modifier(Modifier::BOLD),
            ));
        }
        lines.push(Line::default());
    }
    lines.push(Line::raw(truncate(&approval.args_json, 1800)));
    if !approval.diff_preview.is_empty() {
        lines.push(Line::default());
        lines.push(Line::styled(
            "Proposed diff:",
            Style::default().fg(Color::Cyan),
        ));
        lines.push(Line::raw(truncate(&approval.diff_preview, 2400)));
    }
    lines.push(Line::default());
    if approval.state.submitting {
        lines.push(Line::styled(
            "Resolving…",
            Style::default().fg(Color::Yellow),
        ));
    } else if let Some(error) = &approval.state.error {
        lines.push(Line::styled(error.clone(), Style::default().fg(Color::Red)));
    }
    let keys = if approval.allow_folders.is_empty() {
        "y approve · n deny · c cancel run".to_owned()
    } else {
        format!(
            "y approve · t allow {} for this turn · n deny · c cancel run",
            approval.allow_folders.join(", ")
        )
    };
    lines.push(Line::styled(keys, Style::default().fg(Color::DarkGray)));
    frame.render_widget(
        Paragraph::new(lines)
            .block(
                Block::default()
                    .title(" Approval required ")
                    .borders(Borders::ALL)
                    .border_style(Style::default().fg(Color::Yellow)),
            )
            .wrap(Wrap { trim: false }),
        area,
    );
}

fn truncate(value: &str, limit: usize) -> String {
    if value.chars().count() <= limit {
        value.to_owned()
    } else {
        format!("{}…", value.chars().take(limit).collect::<String>())
    }
}

fn field_line<'a>(label: &'a str, value: &'a str, focused: bool) -> Line<'a> {
    let marker = if focused { ">" } else { " " };
    let cursor = if focused { "│" } else { "" };
    Line::from(vec![
        Span::styled(
            format!("{marker} {label}: "),
            if focused {
                Style::default()
                    .fg(Color::Cyan)
                    .add_modifier(Modifier::BOLD)
            } else {
                Style::default()
            },
        ),
        Span::raw(value),
        Span::styled(cursor, Style::default().fg(Color::Cyan)),
    ])
}

fn submit_line(focused: bool, label: &str) -> Line<'static> {
    Line::styled(
        format!("{} [ {label} ]", if focused { ">" } else { " " }),
        if focused {
            Style::default().fg(Color::Black).bg(Color::Cyan)
        } else {
            Style::default().fg(Color::DarkGray)
        },
    )
}

fn centered_rect(percent_x: u16, percent_y: u16, area: Rect) -> Rect {
    let vertical = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Percentage((100 - percent_y) / 2),
            Constraint::Percentage(percent_y),
            Constraint::Percentage((100 - percent_y) / 2),
        ])
        .split(area);
    Layout::default()
        .direction(Direction::Horizontal)
        .constraints([
            Constraint::Percentage((100 - percent_x) / 2),
            Constraint::Percentage(percent_x),
            Constraint::Percentage((100 - percent_x) / 2),
        ])
        .split(vertical[1])[1]
}

fn pane_border(focused: bool) -> Style {
    Style::default().fg(if focused {
        Color::Cyan
    } else {
        Color::DarkGray
    })
}

fn value_or<'a>(value: &'a str, fallback: &'a str) -> &'a str {
    if value.is_empty() {
        fallback
    } else {
        value
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::app::{ComposerState, PlanItem, QuestionPrompt};
    use ratatui::{backend::TestBackend, Terminal};

    fn rendered_text(terminal: &Terminal<TestBackend>) -> String {
        terminal
            .backend()
            .buffer()
            .content()
            .iter()
            .map(|cell| cell.symbol())
            .collect()
    }

    #[test]
    fn user_lines_are_right_aligned() {
        let lines = entry_lines(&TranscriptEntry {
            kind: EntryKind::User,
            text: "You\nHello".to_owned(),
        }, Live::default());

        assert_eq!(lines[0].alignment, Some(Alignment::Right));
        assert_eq!(lines[1].alignment, Some(Alignment::Right));
    }

    #[test]
    fn assistant_lines_are_left_aligned() {
        let lines = entry_lines(&TranscriptEntry {
            kind: EntryKind::Assistant,
            text: "Assistant\nHello".to_owned(),
        }, Live::default());

        assert_eq!(lines[0].alignment, Some(Alignment::Left));
        assert_eq!(lines[1].alignment, Some(Alignment::Left));
    }

    #[test]
    fn plan_dock_and_question_dialog_render_without_raw_json() {
        let mut app = App::new(
            "http://localhost".to_owned(),
            crate::api::Health::default(),
            crate::api::SessionTree::default(),
            None,
        );
        app.active_session_id = Some("ses_1".to_owned());
        app.composer.session_id = Some("ses_1".to_owned());
        app.plan_items = vec![
            PlanItem {
                content: "Inspect events".to_owned(),
                status: "completed".to_owned(),
            },
            PlanItem {
                content: "Implement dialog".to_owned(),
                status: "in_progress".to_owned(),
            },
        ];
        let mut terminal = Terminal::new(TestBackend::new(100, 30)).unwrap();
        terminal.draw(|frame| draw(frame, &app)).unwrap();
        let rendered = rendered_text(&terminal);
        assert!(rendered.contains("Plan"));
        assert!(rendered.contains("Implement dialog"));
        assert!(!rendered.contains("plan_update"));

        app.pending_question = Some(QuestionPrompt {
            session_id: "ses_1".to_owned(),
            question_id: "qst_1".to_owned(),
            question: "Which branch?".to_owned(),
            options: vec!["main".to_owned(), "release".to_owned()],
            allow_free_text: true,
            selected_option: 0,
            answer: ComposerState::default(),
        });
        terminal.draw(|frame| draw(frame, &app)).unwrap();
        let rendered = rendered_text(&terminal);
        assert!(rendered.contains("Question — waiting for you"));
        assert!(rendered.contains("Which branch?"));
        assert!(rendered.contains("main"));
        assert!(rendered.contains("Answer:"));
    }

    fn plain(lines: &[Line]) -> Vec<String> {
        lines
            .iter()
            .map(|line| line.spans.iter().map(|span| span.content.as_ref()).collect())
            .collect()
    }

    #[test]
    fn assistant_markdown_gets_structure_not_markers() {
        let lines = entry_lines(
            &TranscriptEntry {
                kind: EntryKind::Assistant,
                text: "Assistant\n## Steps\n- run `cargo test`\n- **then** ship\n```rust\nfn main() {}\n```"
                    .to_owned(),
            },
            Live::default(),
        );
        let text = plain(&lines);
        assert!(text[1].contains("Steps") && !text[1].contains('#'));
        assert!(text[2].contains("• run cargo test"));
        assert!(text[3].contains("• then ship") && !text[3].contains("**"));
        assert!(text[4].contains("rust"));
        assert!(text[5].ends_with("fn main() {}"));
        // Unmatched markers stay literal so `**kwargs` and `*.py` survive.
        let lines = entry_lines(
            &TranscriptEntry { kind: EntryKind::Assistant, text: "Assistant\nf(**kwargs) on `x".to_owned() },
            Live::default(),
        );
        assert_eq!(plain(&lines)[1], "  f(**kwargs) on `x");
    }

    #[test]
    fn live_tool_spins_and_streaming_reply_shows_a_caret() {
        let tool = TranscriptEntry { kind: EntryKind::Tool, text: "● Read file".to_owned() };
        let idle = plain(&entry_lines(&tool, Live::default()));
        assert_eq!(idle[0], "● Read file");
        let busy = plain(&entry_lines(&tool, Live { tick: 0, working_tool: true, streaming: false }));
        assert_eq!(busy[0], format!("{} Read file", crate::anim::spinner(0)));

        let reply = TranscriptEntry { kind: EntryKind::Assistant, text: "Assistant\nHel".to_owned() };
        let streaming = plain(&entry_lines(&reply, Live { tick: 0, streaming: true, working_tool: false }));
        assert!(streaming[1].ends_with("Hel▌"));
    }

    #[test]
    fn plan_dock_shows_progress_and_lingers_when_complete() {
        let mut app = App::new(
            "http://localhost".to_owned(),
            crate::api::Health::default(),
            crate::api::SessionTree::default(),
            None,
        );
        app.active_session_id = Some("ses_1".to_owned());
        app.plan_items = vec![
            PlanItem { content: "Inspect".to_owned(), status: "completed".to_owned() },
            PlanItem { content: "Build".to_owned(), status: "in_progress".to_owned() },
        ];
        let start = std::time::Instant::now();
        for _ in 0..40 {
            app.observe(start);
        }
        let mut terminal = Terminal::new(TestBackend::new(100, 30)).unwrap();
        terminal.draw(|frame| draw(frame, &app)).unwrap();
        let rendered = rendered_text(&terminal);
        assert!(rendered.contains("1/2 ·  50%"));
        assert!(rendered.contains("2. "));

        app.plan_items[1].status = "completed".to_owned();
        app.observe(start);
        assert!(app.show_plan(), "a just-finished plan lingers");
        for _ in 0..40 {
            app.observe(start);
        }
        terminal.draw(|frame| draw(frame, &app)).unwrap();
        let rendered = rendered_text(&terminal);
        assert!(rendered.contains("complete"));
        assert!(rendered.contains("2/2 · 100%"));
        app.observe(start + crate::anim::PLAN_DONE_LINGER);
        assert!(!app.show_plan(), "then folds away");
        app.connection = "connected".to_owned();
        assert!(!app.is_animating());
    }

    #[test]
    fn ctrl_t_hides_navigator_only_with_an_open_thread() {
        let mut app = App::new(
            "http://localhost".to_owned(),
            crate::api::Health::default(),
            crate::api::SessionTree::default(),
            None,
        );
        app.toggle_navigator();
        assert!(!app.nav_hidden, "no thread open: the navigator stays");
        assert!(app.notice.is_some());

        app.active_session_id = Some("ses_1".to_owned());
        app.toggle_navigator();
        assert!(app.nav_hidden);
        assert_eq!(app.pane_focus, PaneFocus::Conversation);
        app.sync_navigator();
        assert!(app.nav_hidden, "conversation focus keeps it hidden");

        let backend = ratatui::backend::TestBackend::new(100, 20);
        let mut terminal = ratatui::Terminal::new(backend).unwrap();
        terminal.draw(|frame| draw(frame, &app)).unwrap();
        let screen: String = terminal.backend().buffer().content().iter().map(|c| c.symbol()).collect();
        assert!(!screen.contains("Projects ("), "navigator is not drawn");
        assert!(footer_right(&app).contains("Ctrl+T show threads"));

        app.pane_focus = PaneFocus::Navigator; // Tab or Esc
        app.sync_navigator();
        assert!(!app.nav_hidden, "focusing the navigator brings it back");

        app.toggle_navigator();
        app.toggle_navigator();
        assert!(!app.nav_hidden, "Ctrl+T again shows it");
    }

    #[test]
    fn conversation_footer_shows_rounded_context_before_key_hints() {
        let mut app = App::new(
            "http://localhost".to_owned(),
            crate::api::Health::default(),
            crate::api::SessionTree::default(),
            None,
        );
        app.pane_focus = PaneFocus::Conversation;
        app.context_percent = Some(0.64);

        assert_eq!(
            footer_right(&app),
            "0.6% context · Enter send · Ctrl+F search · Ctrl+T hide threads · Esc navigator · Tab panes "
        );
    }

    #[test]
    fn command_help_lists_every_supported_command_and_options() {
        let rendered = command_help_lines()
            .iter()
            .flat_map(|line| line.spans.iter())
            .map(|span| span.content.as_ref())
            .collect::<Vec<_>>()
            .join("\n");

        for command in [
            "/commands",
            "/compact",
            "/help",
            "/clear",
            "/chdir <directory>",
            "/approve [always_ask|shell_only|auto_approve]",
            "/verbose",
            "/maxiters [positive integer]",
            "/thinking [low|medium|high]",
            "/skills [name]",
            "/model [native|codex|claude]",
            "/remember [focus]",
        ] {
            assert!(rendered.contains(command), "missing {command}");
        }
        assert!(rendered.contains("app-server | codex-app-server"));
    }

    #[test]
    fn draft_wraps_at_word_boundaries_and_hard_breaks_long_words() {
        let text = "hello world again";
        let rows = wrap_rows(text, 12);
        let rendered: Vec<&str> = rows.iter().map(|row| &text[row.clone()]).collect();
        assert_eq!(rendered, vec!["hello world ", "again"]);

        let long = "abcdefghij";
        let rows = wrap_rows(long, 4);
        let rendered: Vec<&str> = rows.iter().map(|row| &long[row.clone()]).collect();
        assert_eq!(rendered, vec!["abcd", "efgh", "ij"]);
    }

    #[test]
    fn draft_rows_track_explicit_newlines_and_multibyte_text() {
        let text = "héllo\n\nwörld";
        let rows = wrap_rows(text, 20);
        let rendered: Vec<&str> = rows.iter().map(|row| &text[row.clone()]).collect();
        assert_eq!(rendered, vec!["héllo", "", "wörld"]);
        // The cursor sits after "wö", which is three bytes past the row start.
        assert_eq!(composer_cursor(text, &rows, text.len() - 3), (2, 2));
        // Byte 6 is the end of the first row; byte 7 starts the blank row.
        assert_eq!(composer_cursor(text, &rows, 6), (0, 5));
        assert_eq!(composer_cursor(text, &rows, 7), (1, 0));
    }

    #[test]
    fn long_drafts_scroll_to_keep_the_cursor_visible() {
        // Well past the old six-line cap, where draft text used to disappear.
        let text = (0..20)
            .map(|index| format!("line {index}"))
            .collect::<Vec<_>>()
            .join("\n");
        let rows = wrap_rows(&text, 40);
        assert_eq!(rows.len(), 20);
        assert_eq!(composer_cursor(&text, &rows, text.len()), (19, 7));
        assert_eq!(composer_scroll(19, 20, COMPOSER_MAX_ROWS), 10);
        assert_eq!(composer_scroll(0, 20, COMPOSER_MAX_ROWS), 0);
        assert_eq!(composer_scroll(19, 20, 40), 0, "short drafts never scroll");
    }

    #[test]
    fn command_scroll_limit_adapts_to_terminal_viewport() {
        let compact = commands_max_scroll(80, 24);
        let spacious = commands_max_scroll(160, 60);

        assert!(compact > spacious);
        assert_eq!(
            commands_max_scroll(200, 100),
            0,
            "a tall terminal shows it all"
        );
    }

    #[test]
    fn focused_composer_hint_advertises_commands_pane_and_newlines() {
        assert_eq!(
            FOCUSED_COMPOSER_HINT,
            "/commands opens command pane · Enter sends · Shift+Enter newline · Ctrl+C cancels run · Esc returns to navigator"
        );
    }
}
