//! Native CPUI desktop notification overlay host.
//!
//! Spawned lazily by `ga-hub-desktop` as `ga-hub-desktop.exe --cpui-notify-host`.
//! Communicates via newline-delimited JSON over stdin/stdout so it runs on its own
//! main thread (avoiding any Tauri `tao` vs `winit` event-loop conflict) with zero
//! WebView2 overhead and ~3 MB idle memory when no notification window is open.

use std::{
    collections::VecDeque,
    io::{self, BufRead, Write},
    sync::{mpsc, Arc, Condvar, Mutex},
    thread,
    time::{Duration, Instant},
};

use cpui::{
    App, AppControl, Appearance, CursorIcon, IconName, Locale, Options, Rect, Ui, Waker, Window,
};
use serde_json::{json, Value};

use crate::cpui_theme::{self, GyraPalette};

const MAX_VISIBLE_CARDS: usize = 3;
const DEFAULT_TTL_MS: u64 = 12_000;
const WINDOW_WIDTH: f32 = 384.0;
const WINDOW_PAD: f32 = 14.0;
const CARD_GAP: f32 = 10.0;
const EDGE_MARGIN: f32 = 4.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NotifyStatus {
    Success,
    Warning,
    Danger,
    Info,
}

impl NotifyStatus {
    fn from_str(raw: Option<&str>) -> Self {
        match raw {
            Some("success") => Self::Success,
            Some("warning") => Self::Warning,
            Some("danger") => Self::Danger,
            _ => Self::Info,
        }
    }

    fn color(self, p: &GyraPalette) -> cpui::Color {
        match self {
            Self::Success | Self::Info => p.accent,
            Self::Warning => p.warning,
            Self::Danger => p.danger,
        }
    }

    fn soft_bg(self, p: &GyraPalette) -> cpui::Color {
        match self {
            Self::Success | Self::Info => p.accent_soft,
            Self::Warning => p.warning_soft,
            Self::Danger => p.danger_soft,
        }
    }
}

#[derive(Debug, Clone)]
pub struct NotificationCard {
    pub id: String,
    pub tag: Option<String>,
    pub eyebrow: String,
    pub title: String,
    pub message: Option<String>,
    pub confirm_text: String,
    pub status: NotifyStatus,
    pub dark: bool,
    pub ttl: Duration,
    pub remaining: Duration,
    pub last_tick: Instant,
    pub hovered: bool,
}

impl NotificationCard {
    fn estimated_height(&self) -> f32 {
        match self.message.as_deref() {
            None => 104.0,
            Some(msg) => {
                // Approximate visual width: CJK counts ~2 units, ASCII ~1 unit.
                // At 328px inner width / 12px font, one line holds ~50 units.
                let units: usize = msg
                    .chars()
                    .map(|c| if c.is_ascii() { 1 } else { 2 })
                    .sum();
                if units <= 48 && !msg.contains('\n') {
                    126.0
                } else {
                    144.0
                }
            }
        }
    }

    fn progress_ratio(&self) -> f32 {
        let total = self.ttl.as_secs_f32();
        if total <= 0.0 {
            return 0.0;
        }
        (self.remaining.as_secs_f32() / total).clamp(0.0, 1.0)
    }
}

#[derive(Debug)]
pub enum HostCommand {
    Show(NotificationCard),
    Dismiss { tag: String },
    Shutdown,
}

pub fn parse_host_command(line: &str, now: Instant) -> Option<HostCommand> {
    let value: Value = serde_json::from_str(line.trim()).ok()?;
    match value.get("cmd").and_then(Value::as_str)? {
        "show" => {
            let id = value.get("id").and_then(Value::as_str)?.to_string();
            let title = value
                .get("title")
                .and_then(Value::as_str)
                .unwrap_or("Gyra 提醒")
                .trim()
                .to_string();
            if id.is_empty() || title.is_empty() {
                return None;
            }
            let tag = value
                .get("tag")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            let eyebrow = value
                .get("eyebrow")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("Gyra · 提醒")
                .to_string();
            let message = value
                .get("message")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            let confirm_text = value
                .get("confirm_text")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("查看")
                .to_string();
            let status = NotifyStatus::from_str(value.get("status").and_then(Value::as_str));
            let dark = value.get("theme").and_then(Value::as_str) == Some("dark");
            let ttl_ms = value
                .get("ttl_ms")
                .and_then(Value::as_u64)
                .unwrap_or(DEFAULT_TTL_MS)
                .clamp(2_000, 120_000);
            let ttl = Duration::from_millis(ttl_ms);
            Some(HostCommand::Show(NotificationCard {
                id,
                tag,
                eyebrow,
                title,
                message,
                confirm_text,
                status,
                dark,
                ttl,
                remaining: ttl,
                last_tick: now,
                hovered: false,
            }))
        }
        "dismiss" => {
            let tag = value
                .get("tag")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())?
                .to_string();
            Some(HostCommand::Dismiss { tag })
        }
        "shutdown" => Some(HostCommand::Shutdown),
        _ => None,
    }
}

#[derive(Default)]
pub struct NotifyStackState {
    pub visible: Vec<NotificationCard>,
    pub queued: VecDeque<NotificationCard>,
}

impl NotifyStackState {
    #[cfg(test)]
    pub fn is_empty(&self) -> bool {
        self.visible.is_empty() && self.queued.is_empty()
    }

    /// Inserts a notification (replacing any existing card with the same non-empty tag).
    /// Returns any superseded card IDs whose pending callers must be resolved with `opened = false`.
    pub fn push(&mut self, mut card: NotificationCard, now: Instant) -> Vec<String> {
        card.last_tick = now;
        let mut replaced = Vec::new();
        if let Some(tag) = card.tag.as_deref() {
            if let Some(existing) = self
                .visible
                .iter_mut()
                .find(|c| c.tag.as_deref() == Some(tag))
            {
                replaced.push(existing.id.clone());
                card.hovered = existing.hovered;
                *existing = card;
                return replaced;
            }
            if let Some(existing) = self
                .queued
                .iter_mut()
                .find(|c| c.tag.as_deref() == Some(tag))
            {
                replaced.push(existing.id.clone());
                *existing = card;
                return replaced;
            }
        }
        if self.visible.len() < MAX_VISIBLE_CARDS {
            self.visible.push(card);
        } else {
            self.queued.push_back(card);
        }
        replaced
    }

    pub fn dismiss_by_tag(&mut self, tag: &str, now: Instant) -> Vec<String> {
        let mut removed = Vec::new();
        self.visible.retain(|card| {
            if card.tag.as_deref() == Some(tag) {
                removed.push(card.id.clone());
                false
            } else {
                true
            }
        });
        self.queued.retain(|card| {
            if card.tag.as_deref() == Some(tag) {
                removed.push(card.id.clone());
                false
            } else {
                true
            }
        });
        self.promote_queued(now);
        removed
    }

    pub fn settle_id(&mut self, id: &str, now: Instant) -> bool {
        let Some(pos) = self.visible.iter().position(|c| c.id == id) else {
            return false;
        };
        self.visible.remove(pos);
        self.promote_queued(now);
        true
    }

    pub fn tick(&mut self, now: Instant) -> Vec<String> {
        let mut expired = Vec::new();
        for card in &mut self.visible {
            let delta = now.saturating_duration_since(card.last_tick);
            card.last_tick = now;
            if !card.hovered {
                card.remaining = card.remaining.saturating_sub(delta);
                if card.remaining.is_zero() {
                    expired.push(card.id.clone());
                }
            }
        }
        if !expired.is_empty() {
            self.visible.retain(|c| !expired.iter().any(|id| id == &c.id));
            self.promote_queued(now);
        }
        expired
    }

    pub fn drain_all_ids(&mut self) -> Vec<String> {
        let mut ids: Vec<String> = self.visible.drain(..).map(|c| c.id).collect();
        ids.extend(self.queued.drain(..).map(|c| c.id));
        ids
    }

    fn promote_queued(&mut self, now: Instant) {
        while self.visible.len() < MAX_VISIBLE_CARDS {
            let Some(mut next) = self.queued.pop_front() else {
                break;
            };
            next.last_tick = now;
            next.hovered = false;
            self.visible.push(next);
        }
    }

    pub fn estimate_window_height(&self) -> f32 {
        if self.visible.is_empty() {
            return 120.0;
        }
        let mut height = WINDOW_PAD * 2.0;
        if !self.queued.is_empty() {
            height += 26.0 + CARD_GAP;
        }
        for (idx, card) in self.visible.iter().enumerate() {
            if idx > 0 {
                height += CARD_GAP;
            }
            height += card.estimated_height();
        }
        height.clamp(120.0, 560.0)
    }
}

fn overlay_window() -> Window {
    Window::named("gyra-notify-stack")
}

fn bottom_right_position(height: f32) -> (f32, f32) {
    let (wl, wt, ww, wh) = cpui_theme::primary_work_area_logical();
    let x = (wl + ww - WINDOW_WIDTH - EDGE_MARGIN).max(wl);
    let y = (wt + wh - height - EDGE_MARGIN).max(wt);
    (x, y)
}

fn emit_result(stdout: &Arc<Mutex<io::Stdout>>, id: &str, opened: bool) {
    let line = json!({
        "event": "result",
        "id": id,
        "opened": opened,
    })
    .to_string();
    if let Ok(mut out) = stdout.lock() {
        let _ = writeln!(out, "{line}");
        let _ = out.flush();
    }
}

struct NotifyHostApp {
    rx: Option<mpsc::Receiver<HostCommand>>,
    state: NotifyStackState,
    stdout: Arc<Mutex<io::Stdout>>,
    dark: bool,
    applied_dark: Option<bool>,
    current_height: f32,
    ticker_gate: Arc<(Mutex<(bool, bool)>, Condvar)>,
    started: bool,
    shutdown: bool,
}

impl NotifyHostApp {
    fn new() -> Self {
        Self {
            rx: None,
            state: NotifyStackState::default(),
            stdout: Arc::new(Mutex::new(io::stdout())),
            dark: false,
            applied_dark: None,
            current_height: 120.0,
            // (active_cards, stop_thread)
            ticker_gate: Arc::new((Mutex::new((false, false)), Condvar::new())),
            started: false,
            shutdown: false,
        }
    }

    fn start_background_threads(&mut self, waker: Waker) {
        if self.started {
            return;
        }
        self.started = true;

        let (tx, rx) = mpsc::channel();
        self.rx = Some(rx);

        // Stdin NDJSON reader thread.
        let stdin_waker = waker.clone();
        thread::spawn(move || {
            let stdin = io::stdin();
            let mut reader = io::BufReader::new(stdin.lock());
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => {
                        let _ = tx.send(HostCommand::Shutdown);
                        stdin_waker.wake();
                        break;
                    }
                    Ok(_) => {
                        if let Some(cmd) = parse_host_command(&line, Instant::now()) {
                            let is_shutdown = matches!(cmd, HostCommand::Shutdown);
                            if tx.send(cmd).is_err() {
                                break;
                            }
                            stdin_waker.wake();
                            if is_shutdown {
                                break;
                            }
                        }
                    }
                    Err(_) => {
                        let _ = tx.send(HostCommand::Shutdown);
                        stdin_waker.wake();
                        break;
                    }
                }
            }
        });

        // On-demand 200ms timer ticker (sleeps with 0% CPU when no cards are visible).
        let gate = Arc::clone(&self.ticker_gate);
        thread::spawn(move || {
            let (lock, cvar) = &*gate;
            loop {
                let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
                while !guard.0 && !guard.1 {
                    guard = cvar.wait(guard).unwrap_or_else(|e| e.into_inner());
                }
                if guard.1 {
                    break;
                }
                drop(guard);
                thread::sleep(Duration::from_millis(200));
                waker.wake();
            }
        });
    }

    fn set_ticker_active(&self, active: bool) {
        let (lock, cvar) = &*self.ticker_gate;
        let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
        if guard.0 != active {
            guard.0 = active;
            cvar.notify_all();
        }
    }

    fn stop_ticker(&self) {
        let (lock, cvar) = &*self.ticker_gate;
        let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
        guard.1 = true;
        cvar.notify_all();
    }

    fn drain_commands(&mut self, now: Instant) {
        let mut pending = Vec::new();
        if let Some(rx) = &self.rx {
            while let Ok(cmd) = rx.try_recv() {
                pending.push(cmd);
            }
        }
        for cmd in pending {
            match cmd {
                HostCommand::Show(card) => {
                    self.dark = card.dark;
                    for replaced_id in self.state.push(card, now) {
                        emit_result(&self.stdout, &replaced_id, false);
                    }
                }
                HostCommand::Dismiss { tag } => {
                    for dismissed_id in self.state.dismiss_by_tag(&tag, now) {
                        emit_result(&self.stdout, &dismissed_id, false);
                    }
                }
                HostCommand::Shutdown => {
                    self.shutdown = true;
                    for id in self.state.drain_all_ids() {
                        emit_result(&self.stdout, &id, false);
                    }
                }
            }
        }
    }
}

impl App for NotifyHostApp {
    fn update(&mut self, app: &mut AppControl<'_>) {
        self.start_background_threads(app.waker());
        let now = Instant::now();
        self.drain_commands(now);

        if self.shutdown {
            self.stop_ticker();
            app.quit();
            return;
        }

        for expired_id in self.state.tick(now) {
            emit_result(&self.stdout, &expired_id, false);
        }

        let target = overlay_window();
        let has_cards = !self.state.visible.is_empty();
        self.set_ticker_active(has_cards);

        if has_cards {
            if !app.windows().contains(&target) {
                let height = self.state.estimate_window_height();
                self.current_height = height;
                let (x, y) = bottom_right_position(height);
                let opts = Options::new("Gyra 通知")
                    .size(WINDOW_WIDTH, height)
                    .position(x, y)
                    .resizable(false)
                    .decorations(false)
                    .transparent(true)
                    .always_on_top(true)
                    .focused(false)
                    .skip_taskbar(true);
                app.open_window(target, opts);
            }
        } else if app.windows().contains(&target) {
            app.close_window(target);
        }
    }

    fn close_requested(&mut self, _window: Window) -> bool {
        for id in self.state.drain_all_ids() {
            emit_result(&self.stdout, &id, false);
        }
        self.set_ticker_active(false);
        true
    }

    fn ui(&mut self, ui: &mut Ui<'_>) {
        if self.applied_dark != Some(self.dark) {
            ui.set_appearance(if self.dark {
                Appearance::Dark
            } else {
                Appearance::Light
            });
            self.applied_dark = Some(self.dark);
        }

        if self.state.visible.is_empty() {
            ui.close_window();
            return;
        }

        let target_height = self.state.estimate_window_height();
        if (target_height - self.current_height).abs() > 0.5 {
            self.current_height = target_height;
            let (x, y) = bottom_right_position(target_height);
            ui.set_window_size(WINDOW_WIDTH, target_height);
            ui.set_window_position(x, y);
        }

        let palette = GyraPalette::for_dark(self.dark);
        let queued_count = self.state.queued.len();
        let mut actions: Vec<(String, bool)> = Vec::new();
        let mut hover_states: Vec<(String, bool)> = Vec::new();

        ui.column()
            .fill()
            .p(WINDOW_PAD)
            .gap(CARD_GAP)
            .justify_end()
            .children(|ui| {
                if queued_count > 0 {
                    ui.row().w_fill().justify_end().children(|ui| {
                        ui.row()
                            .px(10)
                            .py(4)
                            .rounded(999)
                            .bg(palette.surface)
                            .border(1, palette.border)
                            .shadow(8, 2, palette.shadow)
                            .children(|ui| {
                                ui.text(format!("+{queued_count} 条待查看提醒"))
                                    .text_size(11.0)
                                    .text_color(palette.ink_faint);
                            });
                    });
                }

                for card in &self.state.visible {
                    let card_id = card.id.clone();
                    let status_color = card.status.color(&palette);
                    let action_bg = card.status.soft_bg(&palette);
                    let progress = card.progress_ratio();
                    let track_color = palette.track;
                    let fill_color = status_color.alpha(0.42);
                    let mut dismiss_clicked = false;
                    let mut action_clicked = false;

                    ui.key(&card_id, |ui| {
                        let (_, card_resp) = ui
                            .column()
                            .w_fill()
                            .bg(palette.surface)
                            .rounded(12)
                            .border(1, palette.border)
                            .shadow(14, 4, palette.shadow)
                            .px(14)
                            .py(11)
                            .gap(5)
                            .hover(|s| s.border(1, palette.border_strong).bg(palette.surface_hover))
                            .children_with_response(|ui| {
                                // Row 1: status dot + eyebrow + close button
                                ui.row().w_fill().items_center().gap(7).children(|ui| {
                                    ui.column()
                                        .size(6, 6)
                                        .rounded(3)
                                        .bg(status_color)
                                        .children(|_| {});
                                    ui.text(&card.eyebrow)
                                        .text_size(11.5)
                                        .text_color(palette.ink_faint)
                                        .truncate();
                                    ui.spacer();
                                    if ui
                                        .button("关闭")
                                        .icon(IconName::Close)
                                        .icon_only()
                                        .tooltip("关闭")
                                        .ghost()
                                        .small()
                                        .clicked()
                                    {
                                        dismiss_clicked = true;
                                    }
                                });

                                // Row 2: concise object title (single-line truncated)
                                ui.text(&card.title)
                                    .text_size(13.5)
                                    .font_semibold()
                                    .text_color(palette.ink)
                                    .truncate()
                                    .w_fill();

                                // Row 3: optional plain-text first-line preview (max 2 lines)
                                if let Some(msg) = &card.message {
                                    ui.text(msg)
                                        .text_size(12.0)
                                        .line_height(17.5)
                                        .text_color(palette.ink_muted)
                                        .line_clamp(2)
                                        .w_fill();
                                }

                                // Row 4: quiet hairline TTL bar + single primary action
                                ui.row().w_fill().items_center().pt(3).gap(8).children(|ui| {
                                    ui.canvas(76, 2).paint(move |p| {
                                        let (w, h) = p.size();
                                        p.rounded(Rect::new(0.0, 0.0, w, h), 1.0, track_color);
                                        let filled = (w * progress).max(0.0);
                                        if filled >= 1.0 {
                                            p.rounded(Rect::new(0.0, 0.0, filled, h), 1.0, fill_color);
                                        }
                                    });
                                    ui.spacer();
                                    let (_, pill_resp) = ui
                                        .row()
                                        .px(9)
                                        .py(3)
                                        .rounded(6)
                                        .bg(action_bg)
                                        .items_center()
                                        .gap(4)
                                        .hover(|s| s.bg(status_color.alpha(0.19)))
                                        .children_with_response(|ui| {
                                            ui.text(&card.confirm_text)
                                                .text_size(11.5)
                                                .font_medium()
                                                .text_color(status_color);
                                            ui.icon(IconName::ArrowRight)
                                                .size(11)
                                                .text_color(status_color);
                                        });
                                    if pill_resp.hovered() {
                                        ui.set_cursor(CursorIcon::Pointer);
                                    }
                                    if pill_resp.clicked() {
                                        action_clicked = true;
                                    }
                                });
                            });

                        if card_resp.hovered() {
                            ui.set_cursor(CursorIcon::Pointer);
                        }
                        hover_states.push((card_id.clone(), card_resp.hovered()));

                        if dismiss_clicked {
                            actions.push((card_id.clone(), false));
                        } else if action_clicked || card_resp.clicked() {
                            actions.push((card_id.clone(), true));
                        }
                    });
                }
            });

        for (id, hovered) in hover_states {
            if let Some(card) = self.state.visible.iter_mut().find(|c| c.id == id) {
                card.hovered = hovered;
            }
        }

        if !actions.is_empty() {
            let now = Instant::now();
            for (id, opened) in actions {
                if self.state.settle_id(&id, now) {
                    emit_result(&self.stdout, &id, opened);
                }
            }
            if self.state.visible.is_empty() {
                self.set_ticker_active(false);
                ui.close_window();
            }
        }
    }
}

pub fn run_stdio_host() {
    let options = Options::new("Gyra 通知")
        .themes(cpui_theme::gyra_light_theme(), cpui_theme::gyra_dark_theme())
        .appearance(Appearance::Light)
        .locale(Locale::zh_cn());
    if let Err(err) = cpui::run_in_background(options, NotifyHostApp::new()) {
        eprintln!("cpui notify host failed: {err}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_card(id: &str, tag: Option<&str>, ttl_ms: u64, now: Instant) -> NotificationCard {
        NotificationCard {
            id: id.to_string(),
            tag: tag.map(str::to_string),
            eyebrow: "Gyra · Agy 等待审批".to_string(),
            title: format!("任务 {id}"),
            message: Some("python scripts/build_all.py".to_string()),
            confirm_text: "前往审批".to_string(),
            status: NotifyStatus::Warning,
            dark: false,
            ttl: Duration::from_millis(ttl_ms),
            remaining: Duration::from_millis(ttl_ms),
            last_tick: now,
            hovered: false,
        }
    }

    #[test]
    fn parses_valid_commands_and_ignores_malformed_lines() {
        let now = Instant::now();
        let show = parse_host_command(
            r#"{"cmd":"show","id":"n1","tag":"a:1","eyebrow":"Gyra · GA 已完成","title":"架构分析","message":"首行预览","confirm_text":"查看会话","status":"success","theme":"dark","ttl_ms":9000}"#,
            now,
        )
        .expect("should parse show");
        match show {
            HostCommand::Show(card) => {
                assert_eq!(card.id, "n1");
                assert_eq!(card.tag.as_deref(), Some("a:1"));
                assert_eq!(card.eyebrow, "Gyra · GA 已完成");
                assert_eq!(card.title, "架构分析");
                assert_eq!(card.message.as_deref(), Some("首行预览"));
                assert_eq!(card.status, NotifyStatus::Success);
                assert!(card.dark);
                assert_eq!(card.ttl, Duration::from_millis(9000));
            }
            _ => panic!("expected show command"),
        }
        assert!(matches!(
            parse_host_command(r#"{"cmd":"dismiss","tag":"a:1"}"#, now),
            Some(HostCommand::Dismiss { tag }) if tag == "a:1"
        ));
        assert!(matches!(
            parse_host_command(r#"{"cmd":"shutdown"}"#, now),
            Some(HostCommand::Shutdown)
        ));
        assert!(parse_host_command("not-json", now).is_none());
    }

    #[test]
    fn stacks_up_to_three_visible_and_promotes_queued_cards() {
        let now = Instant::now();
        let mut state = NotifyStackState::default();
        for idx in 1..=4 {
            assert!(state.push(sample_card(&format!("n{idx}"), Some(&format!("t{idx}")), 12_000, now), now).is_empty());
        }
        assert_eq!(state.visible.len(), 3);
        assert_eq!(state.queued.len(), 1);

        assert!(state.settle_id("n2", now));
        assert_eq!(state.visible.len(), 3);
        assert_eq!(state.queued.len(), 0);
        assert_eq!(state.visible[2].id, "n4");
    }

    #[test]
    fn deduplicates_by_tag_and_dismisses_matching_cards() {
        let now = Instant::now();
        let mut state = NotifyStackState::default();
        state.push(sample_card("n1", Some("approval:1"), 12_000, now), now);
        let replaced = state.push(sample_card("n2", Some("approval:1"), 12_000, now), now);
        assert_eq!(replaced, vec!["n1".to_string()]);
        assert_eq!(state.visible.len(), 1);
        assert_eq!(state.visible[0].id, "n2");

        let dismissed = state.dismiss_by_tag("approval:1", now);
        assert_eq!(dismissed, vec!["n2".to_string()]);
        assert!(state.is_empty());
    }

    #[test]
    fn pauses_expiry_while_hovered_and_expires_after_ttl() {
        let t0 = Instant::now();
        let mut state = NotifyStackState::default();
        state.push(sample_card("n1", None, 4_000, t0), t0);
        state.visible[0].hovered = true;
        assert!(state.tick(t0 + Duration::from_secs(10)).is_empty());
        assert_eq!(state.visible.len(), 1);

        state.visible[0].hovered = false;
        assert!(state.tick(t0 + Duration::from_secs(12)).is_empty());
        let expired = state.tick(t0 + Duration::from_secs(15));
        assert_eq!(expired, vec!["n1".to_string()]);
        assert!(state.is_empty());
    }
}
