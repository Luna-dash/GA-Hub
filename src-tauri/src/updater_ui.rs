//! Lightweight native CPUI progress window for `ga-hub-update switch`.
//!
//! Only instantiated during interactive `switch` runs; `--help`, `launch`,
//! `recover`, `cargo test`, and `GA_HUB_UPDATE_HEADLESS=1` never touch this module.

use std::{
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

use cpui::{App, AppControl, Appearance, IconName, Locale, Options, Rect, Ui, Waker};

use crate::cpui_theme::{self, GyraPalette};

const WINDOW_WIDTH: f32 = 448.0;
const RUNNING_HEIGHT: f32 = 304.0;
const FAILED_HEIGHT: f32 = 368.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StepIndex {
    Verify = 0,
    WaitExit = 1,
    LaunchHealth = 2,
    Finalize = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StepStatus {
    Pending,
    Active,
    Done,
    Failed,
}

#[derive(Debug, Clone)]
pub struct StepRow {
    pub label: &'static str,
    pub status: StepStatus,
    pub detail: String,
    pub started_at: Option<Instant>,
}

#[derive(Debug, Clone)]
pub enum UpdaterEvent {
    Versions {
        from: Option<String>,
        to: Option<String>,
    },
    StepActive {
        step: StepIndex,
        detail: String,
    },
    VerifyProgress {
        done: usize,
        total: usize,
    },
    StepDone {
        step: StepIndex,
        detail: Option<String>,
    },
    Succeeded,
    Failed {
        step: StepIndex,
        rolled_back: bool,
        reason: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UpdaterOutcome {
    Running,
    Succeeded { finished_at: Instant },
    Failed {
        rolled_back: bool,
        summary: String,
        raw_reason: String,
    },
}

pub struct UpdaterUiState {
    pub from_version: Option<String>,
    pub to_version: Option<String>,
    pub steps: [StepRow; 4],
    pub verify_ratio: f32,
    pub active_step: StepIndex,
    pub outcome: UpdaterOutcome,
    pub started_at: Instant,
    pub copied_at: Option<Instant>,
}

impl UpdaterUiState {
    pub fn new(from_version: Option<String>, to_version: Option<String>, now: Instant) -> Self {
        Self {
            from_version,
            to_version,
            steps: [
                StepRow {
                    label: "校验安装包完整性",
                    status: StepStatus::Pending,
                    detail: String::new(),
                    started_at: None,
                },
                StepRow {
                    label: "等待旧版本退出",
                    status: StepStatus::Pending,
                    detail: String::new(),
                    started_at: None,
                },
                StepRow {
                    label: "启动新版本并验证就绪",
                    status: StepStatus::Pending,
                    detail: String::new(),
                    started_at: None,
                },
                StepRow {
                    label: "完成切换并清理旧缓存",
                    status: StepStatus::Pending,
                    detail: String::new(),
                    started_at: None,
                },
            ],
            verify_ratio: 0.0,
            active_step: StepIndex::Verify,
            outcome: UpdaterOutcome::Running,
            started_at: now,
            copied_at: None,
        }
    }

    pub fn apply(&mut self, event: UpdaterEvent, now: Instant) {
        match event {
            UpdaterEvent::Versions { from, to } => {
                if from.is_some() {
                    self.from_version = from;
                }
                if to.is_some() {
                    self.to_version = to;
                }
            }
            UpdaterEvent::StepActive { step, detail } => {
                self.active_step = step;
                let row = &mut self.steps[step as usize];
                if row.started_at.is_none() {
                    row.started_at = Some(now);
                }
                row.status = StepStatus::Active;
                row.detail = detail;
            }
            UpdaterEvent::VerifyProgress { done, total } => {
                self.active_step = StepIndex::Verify;
                let row = &mut self.steps[StepIndex::Verify as usize];
                if row.started_at.is_none() {
                    row.started_at = Some(now);
                }
                row.status = StepStatus::Active;
                if total > 0 {
                    self.verify_ratio = (done as f32 / total as f32).clamp(0.0, 1.0);
                    row.detail = format!("{done}/{total}");
                }
            }
            UpdaterEvent::StepDone { step, detail } => {
                let row = &mut self.steps[step as usize];
                row.status = StepStatus::Done;
                if let Some(text) = detail {
                    row.detail = text;
                } else if let Some(started) = row.started_at {
                    row.detail = format_elapsed(now.saturating_duration_since(started));
                }
                if step == StepIndex::Verify {
                    self.verify_ratio = 1.0;
                }
            }
            UpdaterEvent::Succeeded => {
                for row in &mut self.steps {
                    if row.status != StepStatus::Done {
                        row.status = StepStatus::Done;
                    }
                }
                self.verify_ratio = 1.0;
                self.outcome = UpdaterOutcome::Succeeded { finished_at: now };
            }
            UpdaterEvent::Failed {
                step,
                rolled_back,
                reason,
            } => {
                let row = &mut self.steps[step as usize];
                row.status = StepStatus::Failed;
                row.detail = if rolled_back {
                    "已回滚".to_string()
                } else {
                    "失败".to_string()
                };
                self.outcome = UpdaterOutcome::Failed {
                    rolled_back,
                    summary: classify_failure_summary(&reason, rolled_back).to_string(),
                    raw_reason: reason,
                };
            }
        }
    }

    pub fn version_badge(&self) -> Option<String> {
        let fmt = |v: &str| {
            let trimmed = v.trim();
            if trimmed.starts_with('v') || trimmed.starts_with('V') {
                trimmed.to_string()
            } else {
                format!("v{trimmed}")
            }
        };
        match (self.from_version.as_deref(), self.to_version.as_deref()) {
            (Some(from), Some(to)) if !from.trim().is_empty() && !to.trim().is_empty() => {
                Some(format!("{} → {}", fmt(from), fmt(to)))
            }
            (_, Some(to)) if !to.trim().is_empty() => Some(fmt(to)),
            _ => None,
        }
    }

    /// Honest visual progress fraction (0.0..=1.0). Never displays a fake numeric percentage.
    pub fn visual_progress(&self, now: Instant) -> f32 {
        match self.outcome {
            UpdaterOutcome::Succeeded { .. } => 1.0,
            UpdaterOutcome::Failed { .. } => 1.0,
            UpdaterOutcome::Running => match self.active_step {
                StepIndex::Verify => 0.08 + self.verify_ratio * 0.28,
                StepIndex::WaitExit => 0.44,
                StepIndex::LaunchHealth => {
                    let secs = self.steps[StepIndex::LaunchHealth as usize]
                        .started_at
                        .map(|t| now.saturating_duration_since(t).as_secs_f32())
                        .unwrap_or(0.0);
                    // Smooth asymptotic approach from 0.52 toward 0.88 without pretending completion.
                    0.52 + 0.36 * (1.0 - (-secs / 14.0).exp())
                }
                StepIndex::Finalize => 0.94,
            },
        }
    }
}

pub fn format_elapsed(dur: Duration) -> String {
    let secs = dur.as_secs_f32();
    if secs < 10.0 {
        format!("{secs:.1}s")
    } else {
        format!("{}s", dur.as_secs())
    }
}

pub fn classify_failure_summary(reason: &str, rolled_back: bool) -> &'static str {
    let lower = reason.to_ascii_lowercase();
    if lower.contains("sha-256")
        || lower.contains("missing candidate")
        || lower.contains("unsafe manifest")
        || lower.contains("data_epoch")
    {
        return "安装包完整性校验失败";
    }
    if lower.contains("did not exit") {
        return "旧版本未能在规定时间内退出";
    }
    if lower.contains("timeout") {
        return if rolled_back {
            "新版本启动超时，已自动回滚"
        } else {
            "新版本启动超时"
        };
    }
    if lower.contains("exited early") {
        return if rolled_back {
            "新版本异常退出，已自动回滚"
        } else {
            "新版本启动异常退出"
        };
    }
    if lower.contains("spawn") {
        return if rolled_back {
            "新版本无法启动，已自动回滚"
        } else {
            "无法启动新版本程序"
        };
    }
    if rolled_back {
        "新版本验证未通过，已自动回滚"
    } else {
        "更新切换未能完成"
    }
}

struct UpdaterApp {
    rx: mpsc::Receiver<UpdaterEvent>,
    waker_slot: Arc<Mutex<Option<Waker>>>,
    state: UpdaterUiState,
    window_height: f32,
    ticker_started: bool,
}

impl UpdaterApp {
    fn drain(&mut self, now: Instant) {
        while let Ok(ev) = self.rx.try_recv() {
            self.state.apply(ev, now);
        }
    }
}

impl App for UpdaterApp {
    fn update(&mut self, app: &mut AppControl<'_>) {
        if !self.ticker_started {
            self.ticker_started = true;
            let waker = app.waker();
            if let Ok(mut slot) = self.waker_slot.lock() {
                *slot = Some(waker.clone());
            }
            // Light 150ms pulse while window is alive for elapsed-time labels & smooth bar motion.
            thread::spawn(move || loop {
                thread::sleep(Duration::from_millis(150));
                waker.wake();
            });
        }
        let now = Instant::now();
        self.drain(now);
        if let UpdaterOutcome::Succeeded { finished_at } = self.state.outcome {
            if now.saturating_duration_since(finished_at) >= Duration::from_millis(850) {
                app.quit();
                return;
            }
        }
        if app.windows().is_empty() {
            app.quit();
        }
    }

    fn close_requested(&mut self, _window: cpui::Window) -> bool {
        // Prevent accidentally killing mid-switch; allow closing freely once finished or failed.
        !matches!(self.state.outcome, UpdaterOutcome::Running)
    }

    fn ui(&mut self, ui: &mut Ui<'_>) {
        let now = Instant::now();
        self.drain(now);

        let dark = ui.theme().is_dark();
        let p = GyraPalette::for_dark(dark);

        let is_failed = matches!(self.state.outcome, UpdaterOutcome::Failed { .. });
        let desired_height = if is_failed {
            FAILED_HEIGHT
        } else {
            RUNNING_HEIGHT
        };
        if (desired_height - self.window_height).abs() > 0.5 {
            self.window_height = desired_height;
            ui.set_window_size(WINDOW_WIDTH, desired_height);
        }

        let (dot_color, subtitle) = match &self.state.outcome {
            UpdaterOutcome::Running => (p.accent, "正在更新"),
            UpdaterOutcome::Succeeded { .. } => (p.accent, "更新完成"),
            UpdaterOutcome::Failed { rolled_back: true, .. } => (p.danger, "已自动回滚"),
            UpdaterOutcome::Failed { rolled_back: false, .. } => (p.danger, "更新失败"),
        };

        let progress = self.state.visual_progress(now);
        let version_badge = self.state.version_badge();
        let pulse_phase = ((now.saturating_duration_since(self.state.started_at).as_secs_f32()
            * 0.55)
            % 1.0)
            .clamp(0.0, 1.0);
        let running = matches!(self.state.outcome, UpdaterOutcome::Running);
        let bar_color = if is_failed { p.danger } else { p.accent };
        let track_color = p.track;

        let mut close_clicked = false;
        let mut copy_reason: Option<String> = None;

        ui.column().fill().p(14).children(|ui| {
            ui.column()
                .fill()
                .bg(p.surface)
                .rounded(14)
                .border(1, p.border)
                .shadow(16, 4, p.shadow)
                .px(20)
                .py(18)
                .gap(14)
                .children(|ui| {
                    // Draggable minimalist header
                    ui.row()
                        .w_fill()
                        .items_center()
                        .gap(8)
                        .drag_window()
                        .children(|ui| {
                            ui.column()
                                .size(8, 8)
                                .rounded(4)
                                .bg(dot_color)
                                .children(|_| {});
                            ui.text("Gyra")
                                .text_size(14.0)
                                .font_semibold()
                                .text_color(p.ink);
                            ui.text("·")
                                .text_size(12.0)
                                .text_color(p.ink_faint);
                            ui.text(subtitle)
                                .text_size(12.5)
                                .text_color(p.ink_muted);
                            ui.spacer();
                            if let Some(badge) = &version_badge {
                                ui.row()
                                    .px(8)
                                    .py(3)
                                    .rounded(999)
                                    .bg(p.muted)
                                    .border(1, p.border)
                                    .children(|ui| {
                                        ui.text(badge)
                                            .mono()
                                            .text_size(11.0)
                                            .text_color(p.ink_muted);
                                    });
                            }
                        });

                    // Primary status headline + honest hairline bar
                    ui.column().w_fill().gap(8).children(|ui| {
                        let headline = match &self.state.outcome {
                            UpdaterOutcome::Running => {
                                self.state.steps[self.state.active_step as usize].label
                            }
                            UpdaterOutcome::Succeeded { .. } => "新版本已就绪，正在打开 Gyra",
                            UpdaterOutcome::Failed { summary, .. } => summary.as_str(),
                        };
                        ui.text(headline)
                            .text_size(15.0)
                            .font_semibold()
                            .text_color(if is_failed { p.danger } else { p.ink })
                            .truncate()
                            .w_fill();

                        ui.canvas(380, 3).paint(move |canvas| {
                            let (w, h) = canvas.size();
                            canvas.rounded(Rect::new(0.0, 0.0, w, h), 1.5, track_color);
                            let fill_w = (w * progress).clamp(0.0, w);
                            if fill_w >= 1.0 {
                                canvas.rounded(Rect::new(0.0, 0.0, fill_w, h), 1.5, bar_color);
                            }
                            if running && fill_w > 48.0 {
                                let glow_w = 56.0_f32.min(fill_w * 0.4);
                                let glow_x = (fill_w - glow_w) * pulse_phase;
                                canvas.rounded(
                                    Rect::new(glow_x, 0.0, glow_w, h),
                                    1.5,
                                    cpui::Color::hex(0xFFFFFF).alpha(0.32),
                                );
                            }
                        });
                    });

                    // 4-step real progress checklist
                    ui.column().w_fill().gap(8).pt(2).children(|ui| {
                        for step in &self.state.steps {
                            ui.row().w_fill().items_center().gap(9).children(|ui| {
                                match step.status {
                                    StepStatus::Done => {
                                        ui.icon(IconName::Check).size(13).text_color(p.accent);
                                    }
                                    StepStatus::Active => {
                                        ui.column()
                                            .size(13, 13)
                                            .center()
                                            .children(|ui| {
                                                ui.column()
                                                    .size(7, 7)
                                                    .rounded(4)
                                                    .bg(p.accent)
                                                    .children(|_| {});
                                            });
                                    }
                                    StepStatus::Failed => {
                                        ui.icon(IconName::Close).size(13).text_color(p.danger);
                                    }
                                    StepStatus::Pending => {
                                        ui.column()
                                            .size(13, 13)
                                            .center()
                                            .children(|ui| {
                                                ui.column()
                                                    .size(6, 6)
                                                    .rounded(3)
                                                    .border(1, p.border_strong)
                                                    .children(|_| {});
                                            });
                                    }
                                }

                                let text_color = match step.status {
                                    StepStatus::Active => p.ink,
                                    StepStatus::Done => p.ink_muted,
                                    StepStatus::Failed => p.danger,
                                    StepStatus::Pending => p.ink_faint,
                                };
                                if step.status == StepStatus::Active {
                                    ui.text(step.label)
                                        .text_size(12.5)
                                        .font_medium()
                                        .text_color(text_color);
                                } else {
                                    ui.text(step.label)
                                        .text_size(12.5)
                                        .text_color(text_color);
                                }
                                ui.spacer();
                                if !step.detail.is_empty() {
                                    ui.text(&step.detail)
                                        .mono()
                                        .text_size(11.5)
                                        .text_color(if step.status == StepStatus::Failed {
                                            p.danger
                                        } else {
                                            p.ink_faint
                                        });
                                }
                            });
                        }
                    });

                    ui.spacer();

                    // Footer: calm note while running, copyable reason box on failure
                    match &self.state.outcome {
                        UpdaterOutcome::Running => {
                            ui.text("切换期间请勿关闭电源，若新版本无法启动将自动回滚。")
                                .text_size(11.5)
                                .text_color(p.ink_faint)
                                .w_fill();
                        }
                        UpdaterOutcome::Succeeded { .. } => {
                            ui.text("已通过启动自检，窗口将自动关闭。")
                                .text_size(11.5)
                                .text_color(p.accent)
                                .w_fill();
                        }
                        UpdaterOutcome::Failed { raw_reason, .. } => {
                            ui.column().w_fill().gap(10).children(|ui| {
                                ui.row()
                                    .w_fill()
                                    .px(10)
                                    .py(8)
                                    .rounded(8)
                                    .bg(p.muted)
                                    .border(1, p.border)
                                    .children(|ui| {
                                        ui.text(raw_reason)
                                            .mono()
                                            .text_size(11.0)
                                            .text_color(p.ink_muted)
                                            .line_clamp(2)
                                            .w_fill();
                                    });
                                ui.row().w_fill().justify_end().gap(8).children(|ui| {
                                    let copied_recently = self
                                        .state
                                        .copied_at
                                        .is_some_and(|t| now.saturating_duration_since(t) < Duration::from_secs(2));
                                    if ui
                                        .button(if copied_recently { "已复制" } else { "复制原因" })
                                        .icon(if copied_recently {
                                            IconName::Check
                                        } else {
                                            IconName::Copy
                                        })
                                        .outline()
                                        .small()
                                        .clicked()
                                    {
                                        copy_reason = Some(raw_reason.clone());
                                    }
                                    if ui.button("关闭").primary().small().clicked() {
                                        close_clicked = true;
                                    }
                                });
                            });
                        }
                    }
                });
        });

        if let Some(reason) = copy_reason {
            ui.copy_text(&reason);
            self.state.copied_at = Some(now);
        }
        if close_clicked {
            ui.quit();
        }
    }
}

/// Runs `worker` on a background thread while showing the minimalist CPUI updater card.
/// Falls back cleanly to the worker's result if the display/GUI cannot be created.
pub fn run_switch_with_gui<F>(
    from_version: Option<String>,
    to_version: Option<String>,
    worker: F,
) -> Result<(), String>
where
    F: FnOnce(&mut dyn FnMut(UpdaterEvent)) -> Result<(), String> + Send + 'static,
{
    let (tx, rx) = mpsc::channel::<UpdaterEvent>();
    let waker_slot: Arc<Mutex<Option<Waker>>> = Arc::new(Mutex::new(None));
    let worker_waker = Arc::clone(&waker_slot);

    let handle = thread::spawn(move || {
        let mut sink = |ev: UpdaterEvent| {
            let _ = tx.send(ev);
            if let Ok(guard) = worker_waker.lock() {
                if let Some(w) = guard.as_ref() {
                    w.wake();
                }
            }
        };
        worker(&mut sink)
    });

    let (wl, wt, ww, wh) = cpui_theme::primary_work_area_logical();
    let cx = wl + ((ww - WINDOW_WIDTH) * 0.5).max(0.0);
    let cy = wt + ((wh - RUNNING_HEIGHT) * 0.45).max(0.0);

    let options = Options::new("Gyra 更新")
        .size(WINDOW_WIDTH, RUNNING_HEIGHT)
        .position(cx, cy)
        .resizable(false)
        .decorations(false)
        .transparent(true)
        .always_on_top(true)
        .themes(cpui_theme::gyra_light_theme(), cpui_theme::gyra_dark_theme())
        .appearance(Appearance::System)
        .locale(Locale::zh_cn());

    let app = UpdaterApp {
        rx,
        waker_slot,
        state: UpdaterUiState::new(from_version, to_version, Instant::now()),
        window_height: RUNNING_HEIGHT,
        ticker_started: false,
    };

    // If GUI cannot start (e.g. non-interactive session), still wait for the worker outcome.
    let _ = cpui::run(options, app);
    match handle.join() {
        Ok(res) => res,
        Err(_) => Err("updater worker thread panicked".to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_real_updater_events_to_steps_and_versions() {
        let t0 = Instant::now();
        let mut st = UpdaterUiState::new(Some("1.4.0".into()), Some("1.4.1".into()), t0);
        assert_eq!(st.version_badge().as_deref(), Some("v1.4.0 → v1.4.1"));

        st.apply(UpdaterEvent::VerifyProgress { done: 7, total: 14 }, t0);
        assert_eq!(st.steps[0].status, StepStatus::Active);
        assert_eq!(st.steps[0].detail, "7/14");
        assert!((st.verify_ratio - 0.5).abs() < 0.001);

        st.apply(
            UpdaterEvent::StepDone {
                step: StepIndex::Verify,
                detail: None,
            },
            t0 + Duration::from_millis(300),
        );
        assert_eq!(st.steps[0].status, StepStatus::Done);
        assert_eq!(st.steps[0].detail, "0.3s");

        st.apply(
            UpdaterEvent::Failed {
                step: StepIndex::LaunchHealth,
                rolled_back: true,
                reason: "candidate desktop failed to become ready before timeout".into(),
            },
            t0 + Duration::from_secs(5),
        );
        match &st.outcome {
            UpdaterOutcome::Failed {
                rolled_back,
                summary,
                raw_reason,
            } => {
                assert!(*rolled_back);
                assert_eq!(summary, "新版本启动超时，已自动回滚");
                assert!(raw_reason.contains("timeout"));
            }
            _ => panic!("expected failed outcome"),
        }
    }

    #[test]
    fn classifies_all_known_failure_reasons_cleanly() {
        assert_eq!(
            classify_failure_summary("SHA-256 mismatch for ga-hub-desktop.exe", false),
            "安装包完整性校验失败"
        );
        assert_eq!(
            classify_failure_summary("old desktop did not exit within 15s", false),
            "旧版本未能在规定时间内退出"
        );
        assert_eq!(
            classify_failure_summary("candidate desktop exited early (1)", true),
            "新版本异常退出，已自动回滚"
        );
    }
}
