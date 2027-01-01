use super::{
    ensure_control_panel, stop_app_services_once, stop_started_services, SharedChild, CONTROL_URL,
};
use serde_json::{json, Value};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::{Duration, Instant};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{Emitter, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};

#[cfg(target_os = "macos")]
mod macos;
mod onboarding;
#[cfg(any(target_os = "macos", test))]
mod quota_icon;
mod updates;

const PANEL_WIDTH: f64 = 356.0;
const PANEL_HEIGHT: f64 = 600.0;
#[cfg(any(target_os = "macos", test))]
const MENUBAR_TEMPLATE: tauri::image::Image<'static> =
    tauri::include_image!("icons/menubar-template.png");

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ExitPhase {
    Running,
    Quitting,
    ExitConfirmed,
    QuitFailed,
}

struct DesktopState {
    child: SharedChild,
    shutdown: AtomicBool,
    exit_phase: Mutex<ExitPhase>,
    open_qr: AtomicBool,
    bootstrap: Mutex<Value>,
    last_blur: Mutex<Option<Instant>>,
    client: reqwest::Client,
}

struct LaunchGuard<'a>(&'a updates::Updates);

impl Drop for LaunchGuard<'_> {
    fn drop(&mut self) {
        self.0.finish_launch();
    }
}

fn emit_backend_state(app: &tauri::AppHandle) {
    let _ = app.emit_to("main", "backend-state", ());
}

fn hide_panel_window(window: &WebviewWindow) {
    let _ = window.hide();
    let _ = window.emit_to("main", "panel-hidden", ());
}

fn local_http_client() -> reqwest::Client {
    // The updater enables rustls without a provider; choose the existing ring backend.
    let _ = rustls::crypto::ring::default_provider().install_default();
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(95))
        .build()
        .expect("local HTTP client")
}

pub fn run() {
    let state = DesktopState {
        child: Arc::new(Mutex::new(None)),
        shutdown: AtomicBool::new(false),
        exit_phase: Mutex::new(ExitPhase::Running),
        open_qr: AtomicBool::new(false),
        bootstrap: Mutex::new(json!({"phase": "idle"})),
        last_blur: Mutex::new(None),
        client: local_http_client(),
    };
    tauri::Builder::default()
        .manage(state)
        .manage(updates::Updates::default())
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            show_panel(app)
        }))
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            panel_state,
            panel_action,
            updates::update_action,
            onboarding::onboarding_action,
            panel_hide,
            panel_quit
        ])
        .setup(|app| {
            #[cfg(target_os = "macos")]
            {
                app.set_activation_policy(tauri::ActivationPolicy::Accessory);
                app.manage(quota_icon::QuotaIcon::default());
            }
            let window =
                WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                    .title("Token BI")
                    .inner_size(PANEL_WIDTH, PANEL_HEIGHT)
                    .resizable(false)
                    .decorations(false)
                    .visible(false)
                    .skip_taskbar(true)
                    .always_on_top(true)
                    .visible_on_all_workspaces(true)
                    .background_color(tauri::webview::Color(0, 0, 0, 0))
                    .on_navigation(|url| {
                        matches!(url.scheme(), "tauri" | "about")
                            || url.host_str() == Some("tauri.localhost")
                    })
                    .build()?;
            #[cfg(target_os = "macos")]
            macos::configure(&window).map_err(std::io::Error::other)?;
            let handle = app.handle().clone();
            window.on_window_event(move |event| {
                let state = handle.state::<DesktopState>();
                match event {
                    WindowEvent::CloseRequested { api, .. } => {
                        api.prevent_close();
                        if let Some(window) = handle.get_webview_window("main") {
                            hide_panel_window(&window);
                        }
                    }
                    WindowEvent::Focused(false) => {
                        *state.last_blur.lock().unwrap() = Some(Instant::now());
                        if let Some(window) = handle.get_webview_window("main") {
                            hide_panel_window(&window);
                        }
                        #[cfg(target_os = "macos")]
                        quota_icon::wake(&handle);
                    }
                    _ => {}
                }
            });
            let open = MenuItem::with_id(app, "open", "查看额度", true, None::<&str>)?;
            let qr = MenuItem::with_id(app, "qr", "扫码连接副屏", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "退出 Token BI", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open, &qr, &quit])?;
            let tray = TrayIconBuilder::with_id("token-bi");
            #[cfg(target_os = "macos")]
            let tray = tray.icon(quota_icon::image(None)).icon_as_template(true);
            #[cfg(not(target_os = "macos"))]
            let tray = tray.icon(tauri::include_image!("icons/icon.png"));
            let tray = tray
                .tooltip("Token BI · 暂无有效额度")
                .show_menu_on_left_click(false);
            // macOS 27 consumes left clicks when NSStatusItem has a resident menu
            // (tray-icon #355). Keep it detached and present it on right press only.
            #[cfg(not(target_os = "macos"))]
            let tray = tray.menu(&menu);
            tray.on_menu_event(|app, event| match event.id.as_ref() {
                "quit" => app.exit(0),
                "qr" => {
                    app.state::<DesktopState>()
                        .open_qr
                        .store(true, Ordering::Relaxed);
                    show_panel(app);
                }
                _ => show_panel(app),
            })
            .on_tray_icon_event(move |tray, event| {
                #[cfg(target_os = "macos")]
                if let TrayIconEvent::Click {
                    button: MouseButton::Right,
                    button_state: MouseButtonState::Down,
                    ..
                } = event
                {
                    if let Some(window) = tray.app_handle().get_webview_window("main") {
                        hide_panel_window(&window);
                        if let Err(error) = macos::popup_tray_menu(tray, &window, &menu) {
                            eprintln!("Token BI tray menu: {error}");
                        }
                    }
                    return;
                }
                if let TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                } = event
                {
                    let app = tray.app_handle();
                    if let Some(window) = app.get_webview_window("main") {
                        let just_hidden = app
                            .state::<DesktopState>()
                            .last_blur
                            .lock()
                            .unwrap()
                            .is_some_and(|at| at.elapsed() < Duration::from_millis(250));
                        if window.is_visible().unwrap_or(false) {
                            hide_panel_window(&window);
                        } else if !just_hidden {
                            show_panel(app);
                        }
                    }
                }
            })
            .build(app)?;
            if let Err(error) = onboarding::prepare(app.handle()) {
                eprintln!("Token BI onboarding: {error}");
            }
            app.state::<updates::Updates>()
                .retry_services(app.handle())?;
            updates::start_scheduler(app.handle());
            #[cfg(target_os = "macos")]
            quota_icon::start(app.handle());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("Token BI menu bar")
        .run(|app, event| match event {
            tauri::RunEvent::ExitRequested {
                code: None, api, ..
            } => api.prevent_exit(),
            tauri::RunEvent::ExitRequested {
                code: Some(exit_code),
                api,
                ..
            } => {
                // Tauri ignores prevent_exit() for RESTART_EXIT_CODE, and updates::install
                // already stopped services before calling app.restart().
                if exit_code == tauri::RESTART_EXIT_CODE {
                    let updates = app.state::<updates::Updates>();
                    if updates.begin_exit(true) {
                        let state = app.state::<DesktopState>();
                        let _ = stop_app_services_once(&state.child, &state.shutdown);
                        *state.exit_phase.lock().unwrap() = ExitPhase::ExitConfirmed;
                        updates.discard_package();
                    }
                    return;
                }
                let state = app.state::<DesktopState>();
                match *state.exit_phase.lock().unwrap() {
                    ExitPhase::ExitConfirmed => return,
                    ExitPhase::Quitting => {
                        api.prevent_exit();
                        return;
                    }
                    ExitPhase::Running | ExitPhase::QuitFailed => {}
                }
                api.prevent_exit();
                // Acquire Updates lock strictly outside exit_phase lock to prevent lock-order inversion.
                let updates = app.state::<updates::Updates>();
                if !updates.begin_exit(false) {
                    return;
                }
                {
                    let mut phase = state.exit_phase.lock().unwrap();
                    if matches!(*phase, ExitPhase::Quitting | ExitPhase::ExitConfirmed) {
                        return;
                    }
                    *phase = ExitPhase::Quitting;
                    state.shutdown.store(true, Ordering::SeqCst);
                }
                *state.bootstrap.lock().unwrap() =
                    json!({"phase": "exiting", "message": "正在安全退出…"});
                emit_backend_state(app);
                let handle = app.clone();
                std::thread::Builder::new()
                    .name("token-bi-exit".into())
                    .spawn(move || {
                        let state = handle.state::<DesktopState>();
                        // Wait for any in-flight cold-start spawn to finish registering child.
                        let updates = handle.state::<updates::Updates>();
                        updates.wait_for_launch_idle();
                        let stop_result = stop_app_services_once(&state.child, &state.shutdown);
                        match stop_result {
                            Ok(()) => {
                                updates.discard_package();
                                *state.exit_phase.lock().unwrap() = ExitPhase::ExitConfirmed;
                                handle.exit(exit_code);
                            }
                            Err(error) => {
                                state.shutdown.store(false, Ordering::SeqCst);
                                *state.exit_phase.lock().unwrap() = ExitPhase::QuitFailed;
                                *state.bootstrap.lock().unwrap() =
                                    json!({"phase": "error", "message": error});
                                updates.cancel_exit(&handle);
                                emit_backend_state(&handle);
                                show_panel(&handle);
                            }
                        }
                    })
                    .expect("spawn exit worker");
            }
            tauri::RunEvent::Exit => {
                app.state::<updates::Updates>().discard_package();
                let state = app.state::<DesktopState>();
                if *state.exit_phase.lock().unwrap() != ExitPhase::ExitConfirmed {
                    if let Err(error) = stop_app_services_once(&state.child, &state.shutdown) {
                        eprintln!("Token BI shutdown: {error}");
                    }
                }
            }
            #[cfg(target_os = "macos")]
            tauri::RunEvent::Reopen { .. } => show_panel(app),
            _ => {}
        });
}

fn spawn_reserved_services(app: &tauri::AppHandle) {
    emit_backend_state(app);
    #[cfg(target_os = "macos")]
    quota_icon::clear(app);
    let app = app.clone();
    std::thread::spawn(move || {
        let state = app.state::<DesktopState>();
        let updates = app.state::<updates::Updates>();
        let guard = LaunchGuard(&updates);
        let result = if state.shutdown.load(Ordering::SeqCst) {
            Err("App 正在退出".into())
        } else {
            ensure_control_panel(&app, &state.child).and_then(|_| {
                if state.shutdown.load(Ordering::SeqCst) {
                    return Err("App 正在退出".into());
                }
                let client = reqwest::blocking::Client::builder()
                    .no_proxy()
                    .redirect(reqwest::redirect::Policy::none())
                    .timeout(Duration::from_secs(80))
                    .build()
                    .map_err(|e| e.to_string())?;
                let response: Value = client
                    .post(format!("{CONTROL_URL}api/start"))
                    .send()
                    .and_then(|r| r.error_for_status())
                    .and_then(|r| r.json())
                    .map_err(|e| e.to_string())?;
                if response["ok"] == true {
                    Ok(())
                } else {
                    Err(response["message"]
                        .as_str()
                        .unwrap_or("本地服务未就绪")
                        .to_owned())
                }
            })
        };
        let mut bootstrap = state.bootstrap.lock().unwrap();
        if state.shutdown.load(Ordering::SeqCst) {
            drop(bootstrap);
            if let Err(error) = stop_started_services(&state.child) {
                eprintln!("Token BI shutdown: {error}");
            }
            return;
        }
        *bootstrap = match result {
            Ok(()) => json!({"phase": "ready"}),
            Err(error) => json!({"phase": "error", "message": error}),
        };
        drop(bootstrap);
        drop(guard);
        emit_backend_state(&app);
        #[cfg(target_os = "macos")]
        quota_icon::wake(&app);
    });
}

fn show_panel(app: &tauri::AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || show_panel_on_main(&handle));
}

fn show_panel_on_main(app: &tauri::AppHandle) {
    if let Err(error) = onboarding::acknowledge(app) {
        eprintln!("Token BI onboarding: {error}");
    }
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    #[cfg(target_os = "macos")]
    if let Err(error) = macos::position(app, &window, PANEL_WIDTH, PANEL_HEIGHT) {
        eprintln!("Token BI panel positioning: {error}");
    }
    #[cfg(not(target_os = "macos"))]
    if let Some(tray) = app.tray_by_id("token-bi") {
        if let Ok(Some(rect)) = tray.rect() {
            let scale = window.scale_factor().unwrap_or(1.0);
            let position = rect.position.to_physical::<f64>(scale);
            let size = rect.size.to_physical::<f64>(scale);
            if let Ok(Some(monitor)) = window.monitor_from_point(position.x, position.y) {
                let area = monitor.work_area();
                let scale = monitor.scale_factor();
                let width = (PANEL_WIDTH * scale).min(area.size.width as f64);
                let height = (PANEL_HEIGHT * scale)
                    .min(area.size.height as f64 - 12.0)
                    .max(100.0);
                let (x, y) = fit_panel(
                    position.x + size.width / 2.0,
                    position.y + size.height + 6.0,
                    width,
                    height,
                    area.position.x as f64,
                    area.position.y as f64,
                    area.size.width as f64,
                    area.size.height as f64,
                );
                let _ = window.set_size(tauri::PhysicalSize::new(width as u32, height as u32));
                let _ = window.set_position(tauri::PhysicalPosition::new(x as i32, y as i32));
            }
        }
    }
    let was_visible = window.is_visible().unwrap_or(false);
    if window.show().is_ok() && !was_visible {
        let _ = window.emit_to("main", "panel-shown", ());
    }
    let _ = window.set_focus();
}

#[allow(clippy::too_many_arguments)]
#[cfg(any(not(target_os = "macos"), test))]
fn fit_panel(
    anchor_x: f64,
    anchor_y: f64,
    width: f64,
    height: f64,
    left: f64,
    top: f64,
    screen_width: f64,
    screen_height: f64,
) -> (f64, f64) {
    (
        (anchor_x - width / 2.0).clamp(left, (left + screen_width - width).max(left)),
        anchor_y.clamp(top, (top + screen_height - height).max(top)),
    )
}

fn trusted_window(window: &WebviewWindow) -> Result<(), String> {
    let url = window.url().map_err(|e| e.to_string())?;
    if window.label() == "main"
        && (url.scheme() == "tauri" || url.host_str() == Some("tauri.localhost"))
    {
        Ok(())
    } else {
        Err("仅允许本地菜单栏操作".into())
    }
}

#[tauri::command]
fn panel_state(
    window: WebviewWindow,
    state: tauri::State<DesktopState>,
    updates: tauri::State<updates::Updates>,
) -> Result<Value, String> {
    trusted_window(&window)?;
    let mut result = state.bootstrap.lock().unwrap().clone();
    let visible = window.is_visible().map_err(|error| error.to_string())?;
    result["visible"] = json!(visible);
    result["native_events"] = json!(true);
    // Keep tray requests until the bundled page is visible and ready to consume them.
    result["open_qr"] = json!(visible && state.open_qr.swap(false, Ordering::Relaxed));
    result["update"] = updates.snapshot();
    Ok(result)
}

fn action_route(action: &str) -> Result<(&'static str, &'static str), String> {
    match action {
        "status" => Ok(("GET", "api/usage-status?viewer=panel")),
        "status_swr" => Ok(("GET", "api/usage-status?viewer=panel&swr=1")),
        "details" => Ok(("GET", "api/status?viewer=panel")),
        "refresh" => Ok(("POST", "api/refresh-status?async_mode=1")),
        "login" => Ok(("POST", "api/add-account")),
        "logout" => Ok(("POST", "api/logout")),
        "antigravity_settings" => Ok(("POST", "api/antigravity/settings")),
        "antigravity_redetect" => Ok(("POST", "api/antigravity/redetect")),
        "antigravity_login" => Ok(("POST", "api/antigravity/login")),
        "open_local" => Ok(("POST", "api/open-url?kind=local")),
        "open_lan" => Ok(("POST", "api/open-url?kind=lan")),
        "open_fixed" => Ok(("POST", "api/open-url?kind=fixed")),
        "qr_lan" => Ok(("GET", "api/pairing?kind=lan")),
        "qr_fixed" => Ok(("GET", "api/pairing?kind=fixed")),
        _ => Err("未知菜单栏操作".into()),
    }
}

#[tauri::command]
async fn panel_action(
    window: WebviewWindow,
    app: tauri::AppHandle,
    action: String,
    payload: Option<Value>,
    state: tauri::State<'_, DesktopState>,
) -> Result<Value, String> {
    trusted_window(&window)?;
    if *state.exit_phase.lock().unwrap() == ExitPhase::Quitting {
        return Err("正在安全退出，请稍候。".into());
    }
    if app.state::<updates::Updates>().installing() {
        return Err("正在安装更新，请稍候。".into());
    }
    if action == "retry_start" {
        app.state::<updates::Updates>().retry_services(&app)?;
        return Ok(json!({"ok": true}));
    }
    let (method, path) = action_route(&action)?;
    if state.bootstrap.lock().unwrap()["phase"] != "ready" {
        return Err("本地服务尚未就绪".into());
    }
    #[cfg(target_os = "macos")]
    let revision = matches!(action.as_str(), "status" | "status_swr" | "details")
        .then(|| quota_icon::begin(&app));
    let response = async {
        let mut req = state
            .client
            .request(method.parse().unwrap(), format!("{CONTROL_URL}{path}"))
            .timeout(Duration::from_secs(if method == "GET" { 12 } else { 95 }));
        if let Some(body) = payload {
            req = req.json(&body);
        }
        req.send().await?.error_for_status()?.json::<Value>().await
    }
    .await
    .map_err(|e: reqwest::Error| e.to_string());
    #[cfg(target_os = "macos")]
    {
        if let Some(revision) = revision {
            quota_icon::complete(&app, revision, response.as_ref().ok());
        }
        if matches!(action.as_str(), "logout" | "login")
            && response.as_ref().is_ok_and(|value| value["ok"] == true)
        {
            quota_icon::clear_codex(&app);
            quota_icon::wake(&app);
        }
        if action == "antigravity_login" && response.as_ref().is_ok_and(|value| value["ok"] == true)
        {
            quota_icon::clear_antigravity(&app);
            quota_icon::wake(&app);
        }
        if matches!(
            action.as_str(),
            "antigravity_settings" | "antigravity_redetect"
        ) {
            if let Ok(value) = response.as_ref() {
                let provider = &value["provider"];
                let revoked = provider.is_object()
                    && (provider["enabled"] == false || provider["availability"] != "available");
                if revoked {
                    quota_icon::clear_antigravity(&app);
                }
                quota_icon::wake(&app);
            }
        }
    }
    response
}

#[tauri::command]
fn panel_hide(window: WebviewWindow) -> Result<(), String> {
    trusted_window(&window)?;
    hide_panel_window(&window);
    Ok(())
}

#[tauri::command]
fn panel_quit(
    window: WebviewWindow,
    app: tauri::AppHandle,
    state: tauri::State<'_, DesktopState>,
) -> Result<(), String> {
    trusted_window(&window)?;
    if app.state::<updates::Updates>().installing() {
        return Err("正在安装更新，请等待自动重启。".into());
    }
    if *state.exit_phase.lock().unwrap() == ExitPhase::Quitting {
        return Ok(());
    }
    app.exit(0);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn menubar_template_has_retina_resolution_and_transparent_negative_space() {
        let image = MENUBAR_TEMPLATE;
        assert_eq!((image.width(), image.height()), (36, 36));
        let pixels: Vec<_> = image.rgba().chunks_exact(4).collect();
        let visible = pixels.iter().filter(|p| p[3] > 127).count();
        assert!((200..600).contains(&visible));
        for (index, pixel) in pixels.iter().enumerate() {
            let (x, y) = (index % 36, index / 36);
            if x == 0 || x == 35 || y == 0 || y == 35 || (x == 18 && y == 18) {
                assert_eq!(pixel[3], 0, "template background at {x},{y}");
            }
            if pixel[3] > 32 {
                assert!(pixel[..3].iter().all(|channel| *channel <= 4));
            }
        }
    }
    #[test]
    fn http_clients_initialize_with_updater_tls_features() {
        let _ = local_http_client();
        assert!(reqwest::blocking::Client::builder()
            .no_proxy()
            .build()
            .is_ok());
    }
    #[test]
    fn anchors_inside_negative_origin_and_small_monitors() {
        assert_eq!(
            fit_panel(-10.0, 28.0, 311.0, 600.0, -1440.0, 24.0, 1440.0, 876.0),
            (-311.0, 28.0)
        );
        assert_eq!(
            fit_panel(20.0, 35.0, 320.0, 400.0, 0.0, 24.0, 320.0, 400.0),
            (0.0, 24.0)
        );
    }
    #[test]
    fn bridge_only_exposes_explicit_actions() {
        assert!(action_route("http://example.com").is_err());
        assert!(action_route("stop").is_err());
        assert_eq!(
            action_route("status").unwrap(),
            ("GET", "api/usage-status?viewer=panel")
        );
        assert_eq!(
            action_route("refresh").unwrap(),
            ("POST", "api/refresh-status?async_mode=1")
        );
        assert_eq!(
            action_route("status_swr").unwrap(),
            ("GET", "api/usage-status?viewer=panel&swr=1")
        );
        assert_eq!(
            action_route("details").unwrap(),
            ("GET", "api/status?viewer=panel")
        );
        assert_eq!(action_route("logout").unwrap(), ("POST", "api/logout"));
        assert_eq!(
            action_route("antigravity_settings").unwrap(),
            ("POST", "api/antigravity/settings")
        );
        assert_eq!(
            action_route("antigravity_redetect").unwrap(),
            ("POST", "api/antigravity/redetect")
        );
        assert_eq!(
            action_route("antigravity_login").unwrap(),
            ("POST", "api/antigravity/login")
        );
        assert_eq!(
            action_route("qr_lan").unwrap(),
            ("GET", "api/pairing?kind=lan")
        );
    }
}
