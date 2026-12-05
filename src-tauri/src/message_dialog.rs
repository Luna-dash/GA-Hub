//! Owned modal message windows (`alert`/`confirm`/`prompt`) and native CPUI
//! desktop notification host bridge (`notification`).
//!
//! All native Tauri window mutations run on the UI thread; mutexes only protect
//! data and are never held across blocking window API calls.

use std::{
    collections::{HashMap, VecDeque},
    io::{BufRead, BufReader, Write},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{mpsc, Arc, Mutex},
    thread,
    time::Duration,
};

use serde_json::{json, Value};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};

struct Request {
    label: String,
    config: Value,
    reply: mpsc::Sender<Result<Value, String>>,
    ready: bool,
    cancel_timer: Option<mpsc::Sender<()>>,
}

#[derive(Default)]
struct Lane {
    pending: VecDeque<Request>,
    active: Option<Request>,
}

#[derive(Default)]
struct Queue {
    modal: Lane,
    closing: bool,
}

impl Queue {
    fn find_active(&self, label: &str) -> Option<&Request> {
        self.modal.active.as_ref().filter(|r| r.label == label)
    }

    fn find_active_mut(&mut self, label: &str) -> Option<&mut Request> {
        self.modal.active.as_mut().filter(|r| r.label == label)
    }

    fn take_active(&mut self, label: &str) -> Option<Request> {
        if self.modal.active.as_ref().is_some_and(|r| r.label == label) {
            return self.modal.active.take();
        }
        None
    }
}

struct PendingNotification {
    app: AppHandle,
    reply: mpsc::Sender<Result<Value, String>>,
}

struct NotifyHostProcess {
    stdin: ChildStdin,
    child: Child,
    #[cfg(windows)]
    _job: Option<crate::KillOnCloseJob>,
}

#[derive(Default)]
struct CpuiNotifyState {
    closing: bool,
    host: Option<NotifyHostProcess>,
    pending: HashMap<String, PendingNotification>,
}

#[derive(Default)]
pub struct MessageDialogs {
    modal: Mutex<Queue>,
    notify: Arc<Mutex<CpuiNotifyState>>,
}

fn cancelled(config: &Value) -> Value {
    if config["kind"] == "confirm" {
        json!(false)
    } else {
        Value::Null
    }
}

fn validate(config: &Value) -> Result<(), String> {
    if !matches!(
        config["kind"].as_str(),
        Some("alert" | "confirm" | "prompt" | "notification")
    ) || config["title"].as_str().is_none()
    {
        return Err("Invalid message dialog config".into());
    }
    if let Some(tone) = config.get("tone") {
        if !matches!(tone.as_str(), Some("default" | "danger")) {
            return Err("Invalid tone".into());
        }
    }
    if let Some(status) = config.get("status") {
        if !status.is_null()
            && !matches!(status.as_str(), Some("success" | "warning" | "danger" | "info"))
        {
            return Err("Invalid status".into());
        }
    }
    if let Some(theme) = config.get("theme") {
        if !theme.is_null() && !matches!(theme.as_str(), Some("light" | "dark")) {
            return Err("Invalid theme".into());
        }
    }
    if config.get("multiline").is_some_and(|v| !v.is_boolean()) {
        return Err("Invalid multiline".into());
    }
    for key in [
        "message",
        "eyebrow",
        "tag",
        "defaultValue",
        "placeholder",
        "confirmText",
        "cancelText",
        "detail",
    ] {
        if let Some(value) = config.get(key) {
            if !value.is_null() && !value.is_string() {
                return Err(format!("Invalid {key}"));
            }
        }
    }
    if config.to_string().len() > 512 * 1024 {
        return Err("Message dialog too large".into());
    }
    Ok(())
}

fn valid_result(config: &Value, result: &Value) -> bool {
    match config["kind"].as_str() {
        Some("confirm") => result.is_boolean(),
        Some("notification") => result.is_null() || result.is_boolean(),
        Some("prompt") => result.is_null() || result.is_string(),
        Some("alert") => result.is_null(),
        _ => false,
    }
}

fn build_cpui_show_payload(id: &str, config: &Value) -> Value {
    json!({
        "cmd": "show",
        "id": id,
        "tag": config.get("tag").and_then(Value::as_str),
        "eyebrow": config.get("eyebrow").and_then(Value::as_str).unwrap_or("Gyra · 提醒"),
        "title": config.get("title").and_then(Value::as_str).unwrap_or("Gyra 提醒"),
        "message": config.get("message").and_then(Value::as_str),
        "confirm_text": config.get("confirmText").and_then(Value::as_str).unwrap_or("查看"),
        "status": config.get("status").and_then(Value::as_str).unwrap_or("info"),
        "theme": config.get("theme").and_then(Value::as_str).unwrap_or("light"),
        "ttl_ms": 12_000,
    })
}

fn spawn_notify_host(shared: Arc<Mutex<CpuiNotifyState>>) -> Result<NotifyHostProcess, String> {
    let exe = std::env::current_exe().map_err(|e| format!("resolve current_exe failed: {e}"))?;
    let mut cmd = Command::new(&exe);
    cmd.arg("--cpui-notify-host")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("spawn cpui notify host failed: {e}"))?;

    #[cfg(windows)]
    let job = match crate::KillOnCloseJob::new() {
        Ok(job) => {
            if job.assign(&child).is_ok() {
                Some(job)
            } else {
                None
            }
        }
        Err(_) => None,
    };

    let stdin = child
        .stdin
        .take()
        .ok_or_else(|| "cpui notify host stdin unavailable".to_string())?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "cpui notify host stdout unavailable".to_string())?;

    thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        loop {
            line.clear();
            match reader.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let Ok(val) = serde_json::from_str::<Value>(line.trim()) else {
                        continue;
                    };
                    if val.get("event").and_then(Value::as_str) != Some("result") {
                        continue;
                    }
                    let Some(id) = val.get("id").and_then(Value::as_str) else {
                        continue;
                    };
                    let opened = val.get("opened").and_then(Value::as_bool).unwrap_or(false);
                    let (pending, closing) = {
                        let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                        (guard.pending.remove(id), guard.closing)
                    };
                    if let Some(entry) = pending {
                        if opened && !closing {
                            let app_for_focus = entry.app.clone();
                            let _ = entry.app.run_on_main_thread(move || {
                                if let Some(parent) = app_for_focus.get_webview_window("main") {
                                    let _ = parent.show();
                                    let _ = parent.unminimize();
                                    let _ = parent.set_focus();
                                }
                            });
                        }
                        let _ = entry
                            .reply
                            .send(Ok(if opened { json!(true) } else { Value::Null }));
                    }
                }
            }
        }
        // Host exited: clear handle and settle any in-flight callers cleanly.
        let orphans: Vec<PendingNotification> = {
            let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(mut host) = guard.host.take() {
                let _ = host.child.wait();
            }
            guard.pending.drain().map(|(_, v)| v).collect()
        };
        for entry in orphans {
            let _ = entry.reply.send(Ok(Value::Null));
        }
    });

    Ok(NotifyHostProcess {
        stdin,
        child,
        #[cfg(windows)]
        _job: job,
    })
}

fn write_host_line(host: &mut NotifyHostProcess, payload: &Value) -> io::Result<()> {
    let serialized = payload.to_string();
    writeln!(host.stdin, "{serialized}")?;
    host.stdin.flush()
}

use std::io;

fn dispatch_cpui_notification(
    shared: &Arc<Mutex<CpuiNotifyState>>,
    app: AppHandle,
    config: Value,
) -> Result<mpsc::Receiver<Result<Value, String>>, String> {
    let id = format!("notif-{}", uuid::Uuid::new_v4());
    let payload = build_cpui_show_payload(&id, &config);
    let (tx, rx) = mpsc::channel();

    let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
    if guard.closing {
        let _ = tx.send(Ok(Value::Null));
        return Ok(rx);
    }

    if guard.host.is_none() {
        guard.host = Some(spawn_notify_host(Arc::clone(shared))?);
    }

    let write_ok = guard
        .host
        .as_mut()
        .is_some_and(|host| write_host_line(host, &payload).is_ok());

    if !write_ok {
        // Broken pipe: respawn once and retry cleanly.
        if let Some(mut old) = guard.host.take() {
            let _ = old.child.kill();
            let _ = old.child.wait();
        }
        let mut fresh = spawn_notify_host(Arc::clone(shared))?;
        write_host_line(&mut fresh, &payload)
            .map_err(|e| format!("send cpui notification failed: {e}"))?;
        guard.host = Some(fresh);
    }

    guard.pending.insert(id, PendingNotification { app, reply: tx });
    Ok(rx)
}

// Called on the main thread, including timeouts and close handlers for modal dialogs.
fn complete(app: &AppHandle, label: &str, result: Option<Result<Value, String>>) {
    let state = app.state::<MessageDialogs>();
    let Some(request) = state.modal.lock().unwrap().take_active(label) else {
        return;
    };
    // Take before destroy: the Destroyed event cannot settle this request twice.
    if let Some(window) = app.get_webview_window(label) {
        let _ = window.destroy();
    }
    if let Some(parent) = app.get_webview_window("main") {
        let _ = parent.set_enabled(true);
        let closing = state.modal.lock().unwrap().closing;
        if !closing {
            let _ = parent.set_focus();
        }
    }
    let result = result.unwrap_or_else(|| Ok(cancelled(&request.config)));
    let _ = request.reply.send(result);
    start_next(app);
}

fn start_next(app: &AppHandle) {
    let state = app.state::<MessageDialogs>();
    let (label, title) = {
        let mut queue = state.modal.lock().unwrap();
        if queue.closing {
            return;
        }
        if queue.modal.active.is_some() {
            return;
        }
        let Some(request) = queue.modal.pending.pop_front() else {
            return;
        };
        let label = request.label.clone();
        let title = request.config["title"]
            .as_str()
            .unwrap_or("Gyra")
            .to_string();
        queue.modal.active = Some(request);
        (label, title)
    };
    let create = || -> Result<(), String> {
        let parent = app
            .get_webview_window("main")
            .ok_or("Main window unavailable")?;
        let builder = WebviewWindowBuilder::new(app, &label, WebviewUrl::App("dialog.html".into()))
            .title(&title)
            .inner_size(480.0, 240.0)
            .min_inner_size(400.0, 160.0)
            .resizable(false)
            .minimizable(false)
            .maximizable(false)
            .visible(false)
            .focused(false)
            .skip_taskbar(true)
            .parent(&parent)
            .map_err(|e| e.to_string())?;
        let window = builder.build().map_err(|e| e.to_string())?;
        let handle = app.clone();
        let closed_label = label.clone();
        window.on_window_event(move |event| {
            if matches!(event, WindowEvent::CloseRequested { .. } | WindowEvent::Destroyed) {
                complete(&handle, &closed_label, None);
            }
        });
        // Only disable after creating the owned window successfully.
        parent.set_enabled(false).map_err(|e| e.to_string())?;
        window.center().map_err(|e| e.to_string())?;
        Ok(())
    };
    if let Err(error) = create() {
        complete(app, &label, Some(Err(error)));
        return;
    }
    // A load failure must never strand the parent in a disabled state.
    let (cancel_tx, cancel_rx) = mpsc::channel::<()>();
    {
        let mut queue = state.modal.lock().unwrap();
        if let Some(req) = queue.find_active_mut(&label) {
            req.cancel_timer = Some(cancel_tx);
        }
    }
    let handle = app.clone();
    thread::spawn(move || {
        if matches!(
            cancel_rx.recv_timeout(Duration::from_secs(15)),
            Err(mpsc::RecvTimeoutError::Timeout)
        ) {
            let timer_app = handle.clone();
            let _ = handle.run_on_main_thread(move || {
                let timed_out = timer_app
                    .state::<MessageDialogs>()
                    .modal
                    .lock()
                    .unwrap()
                    .find_active(&label)
                    .is_some_and(|r| !r.ready);
                if timed_out {
                    complete(
                        &timer_app,
                        &label,
                        Some(Err("Message window did not load".into())),
                    );
                }
            });
        }
    });
}

#[tauri::command]
pub async fn show_message_dialog(
    window: WebviewWindow,
    app: AppHandle,
    config: Value,
) -> Result<Value, String> {
    if window.label() != "main" {
        return Err("Only main can open a message dialog".into());
    }
    validate(&config)?;
    if config["kind"] == "notification" {
        let notify_state = Arc::clone(&app.state::<MessageDialogs>().notify);
        let rx = dispatch_cpui_notification(&notify_state, app, config)?;
        return tauri::async_runtime::spawn_blocking(move || rx.recv().map_err(|e| e.to_string()))
            .await
            .map_err(|e| e.to_string())?
            .map_err(|e| e.to_string())?;
    }

    let (tx, rx) = mpsc::channel();
    let request = Request {
        label: format!("message-{}", uuid::Uuid::new_v4()),
        config,
        reply: tx,
        ready: false,
        cancel_timer: None,
    };
    let handle = app.clone();
    app.run_on_main_thread(move || {
        let state = handle.state::<MessageDialogs>();
        {
            let mut queue = state.modal.lock().unwrap();
            if queue.closing {
                let _ = request.reply.send(Ok(cancelled(&request.config)));
                return;
            }
            queue.modal.pending.push_back(request);
        }
        start_next(&handle);
    })
    .map_err(|e| e.to_string())?;
    tauri::async_runtime::spawn_blocking(move || rx.recv().map_err(|e| e.to_string()))
        .await
        .map_err(|e| e.to_string())?
        .map_err(|e| e.to_string())?
}

#[tauri::command]
pub fn dismiss_desktop_notification(state: tauri::State<MessageDialogs>, tag: String) {
    let trimmed = tag.trim();
    if trimmed.is_empty() {
        return;
    }
    let mut guard = state.notify.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(host) = guard.host.as_mut() {
        let _ = write_host_line(host, &json!({ "cmd": "dismiss", "tag": trimmed }));
    }
}

#[tauri::command]
pub fn message_dialog_config(
    window: WebviewWindow,
    state: tauri::State<MessageDialogs>,
) -> Result<Value, String> {
    let queue = state.modal.lock().unwrap();
    queue
        .find_active(window.label())
        .map(|r| r.config.clone())
        .ok_or("Not the active message window".into())
}

#[tauri::command]
pub async fn message_dialog_ready(
    window: WebviewWindow,
    app: AppHandle,
    height: f64,
) -> Result<(), String> {
    let label = window.label().to_string();
    let handle = app.clone();
    app.run_on_main_thread(move || {
        let state = handle.state::<MessageDialogs>();
        {
            let mut queue = state.modal.lock().unwrap();
            let Some(request) = queue.find_active_mut(&label) else {
                return;
            };
            if request.ready {
                return;
            }
            request.ready = true;
            // Cancel the 15s load-timeout thread immediately now that the dialog is ready.
            request.cancel_timer = None;
        }
        let reveal = || -> Result<(), String> {
            let window = handle
                .get_webview_window(&label)
                .ok_or("Message window unavailable")?;
            let max_height = window
                .current_monitor()
                .ok()
                .flatten()
                .map(|m| m.size().height as f64 / m.scale_factor() - 100.0)
                .unwrap_or(650.0);
            let height = if height.is_finite() {
                height.clamp(160.0, max_height.clamp(160.0, 650.0))
            } else {
                240.0
            };
            window
                .set_size(tauri::LogicalSize::new(480.0, height))
                .map_err(|e| e.to_string())?;
            window.center().map_err(|e| e.to_string())?;
            window.show().map_err(|e| e.to_string())?;
            window.set_focus().map_err(|e| e.to_string())?;
            Ok(())
        };
        if let Err(error) = reveal() {
            complete(&handle, &label, Some(Err(error)));
        }
    })
    .map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn message_dialog_finish(
    window: WebviewWindow,
    app: AppHandle,
    result: Value,
) -> Result<(), String> {
    let label = window.label().to_string();
    {
        let state = app.state::<MessageDialogs>();
        let queue = state.modal.lock().unwrap();
        let request = queue
            .find_active(&label)
            .ok_or("Not the active message window")?;
        if !valid_result(&request.config, &result) {
            return Err("Invalid message result".into());
        }
    }
    let handle = app.clone();
    app.run_on_main_thread(move || complete(&handle, &label, Some(Ok(result))))
        .map_err(|e| e.to_string())
}

pub fn shutdown(app: &AppHandle) {
    let state = app.state::<MessageDialogs>();
    let (modal_active, modal_pending) = {
        let mut queue = state.modal.lock().unwrap();
        queue.closing = true;
        (
            queue.modal.active.take(),
            std::mem::take(&mut queue.modal.pending),
        )
    };
    for request in modal_active.into_iter().chain(modal_pending) {
        if let Some(window) = app.get_webview_window(&request.label) {
            let _ = window.destroy();
        }
        let _ = request.reply.send(Ok(cancelled(&request.config)));
    }
    if let Some(parent) = app.get_webview_window("main") {
        let _ = parent.set_enabled(true);
    }

    let (host, orphans): (Option<NotifyHostProcess>, Vec<PendingNotification>) = {
        let mut guard = state.notify.lock().unwrap_or_else(|e| e.into_inner());
        guard.closing = true;
        (
            guard.host.take(),
            guard.pending.drain().map(|(_, v)| v).collect(),
        )
    };
    for entry in orphans {
        let _ = entry.reply.send(Ok(Value::Null));
    }
    if let Some(mut host) = host {
        let _ = write_host_line(&mut host, &json!({ "cmd": "shutdown" }));
        drop(host.stdin);
        let deadline = std::time::Instant::now() + Duration::from_millis(800);
        loop {
            match host.child.try_wait() {
                Ok(Some(_)) => break,
                _ if std::time::Instant::now() >= deadline => {
                    let _ = host.child.kill();
                    let _ = host.child.wait();
                    break;
                }
                _ => thread::sleep(Duration::from_millis(25)),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancellation_preserves_public_contract() {
        assert_eq!(cancelled(&json!({"kind":"confirm"})), json!(false));
        assert_eq!(cancelled(&json!({"kind":"prompt"})), Value::Null);
        assert_eq!(cancelled(&json!({"kind":"alert"})), Value::Null);
    }

    #[test]
    fn validates_optional_fields_and_size_limits() {
        assert!(validate(&json!({
            "kind":"prompt","title":"编辑","tone":"default","multiline":true,"detail":"详情"
        }))
        .is_ok());
        assert!(validate(&json!({"kind":"confirm","title":"删除","tone":"danger"})).is_ok());
        for extra in [
            json!({"tone":"unknown"}),
            json!({"status":"bad"}),
            json!({"theme":"neon"}),
            json!({"multiline":"true"}),
            json!({"detail":3}),
        ] {
            let mut config = json!({"kind":"alert","title":"消息"});
            config
                .as_object_mut()
                .unwrap()
                .extend(extra.as_object().unwrap().clone());
            assert!(validate(&config).is_err());
        }
        assert!(validate(&json!({"kind":"alert","title":"消息","message":"x".repeat(512 * 1024)})).is_err());
        assert!(valid_result(&json!({"kind":"prompt"}), &json!("")));
        assert!(valid_result(&json!({"kind":"prompt"}), &Value::Null));
        assert!(valid_result(&json!({"kind":"confirm"}), &json!(false)));
    }

    #[test]
    fn notification_contract_and_cpui_payload_mapping() {
        let cfg = json!({
            "kind": "notification",
            "title": "执行终端命令",
            "eyebrow": "Gyra · Agy 等待审批",
            "message": "python scripts/build_all.py",
            "confirmText": "前往审批",
            "status": "warning",
            "tag": "anti-approval:a1:ap1",
            "theme": "dark"
        });
        assert!(validate(&cfg).is_ok());
        assert_eq!(cancelled(&cfg), Value::Null);
        assert!(valid_result(&cfg, &json!(true)));
        assert!(valid_result(&cfg, &Value::Null));
        assert!(!valid_result(&cfg, &json!("output")));

        let payload = build_cpui_show_payload("n-1", &cfg);
        assert_eq!(payload["cmd"], "show");
        assert_eq!(payload["id"], "n-1");
        assert_eq!(payload["eyebrow"], "Gyra · Agy 等待审批");
        assert_eq!(payload["confirm_text"], "前往审批");
        assert_eq!(payload["status"], "warning");
        assert_eq!(payload["theme"], "dark");
    }

    #[test]
    fn rejects_malformed_configs_and_wrong_results() {
        assert!(validate(&json!({"kind":"confirm","title":"删除"})).is_ok());
        assert!(validate(&json!({"kind":"execute","title":"x"})).is_err());
        assert!(validate(&json!({"kind":"alert","title":"x","message":3})).is_err());
        assert!(!valid_result(&json!({"kind":"confirm"}), &json!("true")));
        assert!(valid_result(&json!({"kind":"prompt"}), &json!("新名字")));
        assert!(!valid_result(&json!({"kind":"alert"}), &json!(true)));
    }
}
