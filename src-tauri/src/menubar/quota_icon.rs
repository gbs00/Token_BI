use super::MENUBAR_TEMPLATE;
use serde_json::Value;
use std::f64::consts::{PI, TAU};
use std::time::Duration;

const SIZE: u32 = 36;
const CENTER: (f64, f64) = (17.5, 18.0);
const RADIUS: f64 = 9.0;
const HALF_STROKE: f64 = 1.4;
const INNER_BOUNDARY: f64 = 11.0;
const START: f64 = -3.0 * PI / 4.0;

#[derive(Clone, Debug, Default, PartialEq)]
struct Reading {
    percent: Option<u8>,
    label: &'static str,
    stale: bool,
    agy_gemini: Option<u8>,
    agy_label: &'static str,
    agy_stale: bool,
}

impl Reading {
    fn codex_quota_visible(dashboard: &Value) -> bool {
        let trusted =
            |state: &Value| matches!(state.as_str(), Some("ready" | "stale" | "rate_limited"));
        let codex = &dashboard["providers"]["codex"];
        dashboard["account"]["status"] == "active"
            && trusted(&dashboard["state"])
            // The slim tray payload omits the Codex provider, the full panel payload includes it.
            && codex["enabled"] != false
            && codex["unverified_preview"] != true
            && codex.get("availability").is_none_or(|value| value == "available")
            && codex.get("state").is_none_or(trusted)
    }

    fn antigravity_gemini(dashboard: &Value) -> (Option<u8>, &'static str, bool) {
        let agy = &dashboard["providers"]["antigravity"];
        if agy["enabled"] == false
            || agy["availability"] != "available"
            || agy["unverified_preview"] == true
        {
            return (None, "", false);
        }
        let Some(groups) = agy["groups"].as_array() else {
            return (None, "", false);
        };
        let Some(gemini) = groups.iter().find(|group| group["group_id"] == "gemini") else {
            return (None, "", false);
        };
        let Some(metrics) = gemini["metrics"].as_array() else {
            return (None, "", false);
        };
        let selected = metrics
            .iter()
            .filter_map(|metric| {
                let percent = metric["remaining_pct"].as_f64().filter(|p| p.is_finite())?;
                let rank = match metric["metric_type"].as_str() {
                    Some("session") => 0,
                    Some("weekly") => 1,
                    _ => return None,
                };
                Some((rank, percent.clamp(0.0, 100.0).round() as u8))
            })
            .min_by_key(|(rank, _)| *rank);
        match selected {
            Some((rank, pct)) => (
                Some(pct),
                if rank == 0 { "5h" } else { "7d" },
                agy["state"] != "ready",
            ),
            None => (None, "", false),
        }
    }

    fn from_status(status: &Value) -> Self {
        let dashboard = &status["dashboard"];
        if status["healthy"] != true {
            return Self::default();
        }
        let (agy_gemini, agy_label, agy_stale) = Self::antigravity_gemini(dashboard);
        if status["access_enabled"] == false || !Self::codex_quota_visible(dashboard) {
            return Self {
                agy_gemini,
                agy_label,
                agy_stale,
                ..Self::default()
            };
        }
        let Some(metrics) = dashboard["metrics"].as_array() else {
            return Self {
                agy_gemini,
                agy_label,
                agy_stale,
                ..Self::default()
            };
        };
        let selected = metrics
            .iter()
            .filter_map(|metric| {
                let percent = metric["remaining_pct"].as_f64().filter(|p| p.is_finite())?;
                let minutes = metric["window_minutes"]
                    .as_f64()
                    .or_else(|| metric["window_seconds"].as_f64().map(|s| s / 60.0));
                let rank = match (minutes, metric["metric_type"].as_str()) {
                    (Some(300.0), _) | (None, Some("session")) => 0,
                    (Some(10080.0), _) | (None, Some("weekly")) => 1,
                    _ => return None,
                };
                Some((rank, percent.clamp(0.0, 100.0).round() as u8))
            })
            .min_by_key(|(rank, _)| *rank);
        match selected {
            Some((rank, percent)) => Self {
                percent: Some(percent),
                label: if rank == 0 { "5h 额度" } else { "周额度" },
                stale: dashboard["state"] != "ready",
                agy_gemini,
                agy_label,
                agy_stale,
            },
            None => Self {
                agy_gemini,
                agy_label,
                agy_stale,
                ..Self::default()
            },
        }
    }

    fn tooltip(&self) -> String {
        let agy_part = self.agy_gemini.map(|pct| {
            format!(
                "Antigravity Gemini {} {}%{}",
                self.agy_label,
                pct,
                if self.agy_stale {
                    "（上次记录）"
                } else {
                    ""
                }
            )
        });
        match (self.percent, agy_part) {
            (Some(percent), Some(agy)) => format!(
                "Token BI · {}剩余 {}%{} | {}",
                self.label,
                percent,
                if self.stale {
                    "（上次同步值，等待更新）"
                } else {
                    ""
                },
                agy
            ),
            (Some(percent), None) => format!(
                "Token BI · {}剩余 {}%{}",
                self.label,
                percent,
                if self.stale {
                    "（上次同步值，等待更新）"
                } else {
                    ""
                }
            ),
            (None, Some(agy)) => format!("Token BI · {agy}"),
            (None, None) => "Token BI · 暂无有效额度".into(),
        }
    }
}

pub(super) fn image(percent: Option<u8>) -> tauri::image::Image<'static> {
    let mut rgba = MENUBAR_TEMPLATE.rgba().to_vec();
    let sweep = f64::from(percent.unwrap_or(0).min(100)) / 100.0 * TAU;
    let end = (
        RADIUS * (START + sweep).cos(),
        RADIUS * (START + sweep).sin(),
    );
    let start = (RADIUS * START.cos(), RADIUS * START.sin());
    for (index, pixel) in rgba.chunks_exact_mut(4).enumerate() {
        let x = (index % SIZE as usize) as f64 + 0.5 - CENTER.0;
        let y = (index / SIZE as usize) as f64 + 0.5 - CENTER.1;
        // 外环保留已验收的模板像素，只重绘内环及未知态。
        if x.hypot(y) >= INNER_BOUNDARY {
            continue;
        }
        let distance = match percent {
            None => (x.abs() - 2.5).max(0.0).hypot(y) - HALF_STROKE,
            Some(0) => f64::INFINITY,
            Some(_) => {
                let angle = (y.atan2(x) - START).rem_euclid(TAU);
                let centerline = if angle <= sweep {
                    (x.hypot(y) - RADIUS).abs()
                } else {
                    (x - start.0)
                        .hypot(y - start.1)
                        .min((x - end.0).hypot(y - end.1))
                };
                centerline - HALF_STROKE
            }
        };
        pixel.copy_from_slice(&[
            0,
            0,
            0,
            ((0.5 - distance).clamp(0.0, 1.0) * 255.0).round() as u8,
        ]);
    }
    tauri::image::Image::new_owned(rgba, SIZE, SIZE)
}

fn tray_delay(syncing: bool) -> Duration {
    Duration::from_secs(if syncing { 3 } else { 15 })
}

#[derive(Default)]
struct State {
    revision: u64,
    desired: Option<Reading>,
    displayed: Option<Reading>,
    etag: Option<(String, Reading, Duration)>,
}

impl State {
    fn new_initialized() -> Self {
        let initial = Reading::default();
        Self {
            revision: 0,
            desired: Some(initial.clone()),
            displayed: Some(initial),
            etag: None,
        }
    }

    fn begin(&mut self) -> u64 {
        self.revision = self.revision.wrapping_add(1);
        self.revision
    }

    fn set_desired(&mut self, revision: u64, reading: &Reading, invalidate_etag: bool) -> bool {
        if revision != self.revision {
            return false;
        }
        if invalidate_etag {
            self.etag = None;
        }
        self.desired = Some(reading.clone());
        self.displayed.as_ref() != Some(reading)
    }

    fn not_modified_delay(&mut self, revision: u64, sent_etag: Option<&str>) -> Duration {
        if self.revision == revision {
            if let Some((tag, reading, delay)) = &self.etag {
                if Some(tag.as_str()) == sent_etag && self.displayed.as_ref() == Some(reading) {
                    return *delay;
                }
            }
            self.etag = None;
        }
        Duration::from_millis(50)
    }

    fn commit_displayed(&mut self, reading: Reading, etag: Option<(String, Duration)>) {
        self.etag = etag.map(|(tag, delay)| (tag, reading.clone(), delay));
        self.displayed = Some(reading);
    }

    fn clear_codex_desired(&mut self) -> (u64, Reading) {
        let revision = self.begin();
        self.etag = None;
        let base = self.desired.as_ref().or(self.displayed.as_ref());
        let next = Reading {
            agy_gemini: base.and_then(|r| r.agy_gemini),
            agy_label: base.map(|r| r.agy_label).unwrap_or(""),
            agy_stale: base.is_some_and(|r| r.agy_stale),
            ..Reading::default()
        };
        self.desired = Some(next.clone());
        (revision, next)
    }

    fn clear_antigravity_desired(&mut self) -> (u64, Reading) {
        let revision = self.begin();
        self.etag = None;
        let base = self.desired.as_ref().or(self.displayed.as_ref());
        let next = Reading {
            percent: base.and_then(|r| r.percent),
            label: base.map(|r| r.label).unwrap_or(""),
            stale: base.is_some_and(|r| r.stale),
            ..Reading::default()
        };
        self.desired = Some(next.clone());
        (revision, next)
    }

    fn accepts(&self, revision: u64, reading: &Reading) -> bool {
        revision == self.revision && self.displayed.as_ref() != Some(reading)
    }
}

#[cfg(target_os = "macos")]
mod runtime {
    use super::{image, tray_delay, Reading, State, SIZE};
    use crate::menubar::{DesktopState, CONTROL_URL};
    use serde_json::Value;
    use std::collections::HashMap;
    use std::sync::{atomic::Ordering, Arc, Mutex};
    use std::time::Duration;
    use tauri::Manager;
    use tokio::sync::Notify;

    pub(crate) struct QuotaIcon {
        state: Mutex<State>,
        icon_cache: Mutex<HashMap<Option<u8>, Vec<u8>>>,
        wake: Arc<Notify>,
    }

    impl Default for QuotaIcon {
        fn default() -> Self {
            Self {
                state: Mutex::new(State::new_initialized()),
                icon_cache: Mutex::new(HashMap::new()),
                wake: Arc::new(Notify::new()),
            }
        }
    }

    fn cached_image(app: &tauri::AppHandle, percent: Option<u8>) -> tauri::image::Image<'static> {
        let quota = app.state::<QuotaIcon>();
        let mut cache = quota.icon_cache.lock().unwrap();
        let rgba = cache
            .entry(percent)
            .or_insert_with(|| image(percent).rgba().to_vec())
            .clone();
        tauri::image::Image::new_owned(rgba, SIZE, SIZE)
    }

    pub(crate) fn wake(app: &tauri::AppHandle) {
        app.state::<QuotaIcon>().wake.notify_one();
    }

    pub(crate) fn begin(app: &tauri::AppHandle) -> u64 {
        app.state::<QuotaIcon>().state.lock().unwrap().begin()
    }

    pub(crate) fn clear(app: &tauri::AppHandle) {
        let revision = {
            let quota = app.state::<QuotaIcon>();
            let mut state = quota.state.lock().unwrap();
            state.etag = None;
            state.begin()
        };
        complete(app, revision, None);
    }

    pub(crate) fn clear_codex(app: &tauri::AppHandle) {
        let (revision, next) = app
            .state::<QuotaIcon>()
            .state
            .lock()
            .unwrap()
            .clear_codex_desired();
        apply_reading(app, revision, next, None);
    }

    pub(crate) fn clear_antigravity(app: &tauri::AppHandle) {
        let (revision, next) = app
            .state::<QuotaIcon>()
            .state
            .lock()
            .unwrap()
            .clear_antigravity_desired();
        apply_reading(app, revision, next, None);
    }

    pub(crate) fn complete(app: &tauri::AppHandle, revision: u64, status: Option<&Value>) {
        complete_with_etag(app, revision, status, None, true);
    }

    fn complete_with_etag(
        app: &tauri::AppHandle,
        revision: u64,
        status: Option<&Value>,
        etag: Option<(String, Duration)>,
        invalidate_etag: bool,
    ) {
        let reading = status.map(Reading::from_status).unwrap_or_default();
        let should_dispatch = {
            let quota = app.state::<QuotaIcon>();
            let mut state = quota.state.lock().unwrap();
            let needs_apply = state.set_desired(revision, &reading, invalidate_etag);
            if !needs_apply && !invalidate_etag && status.is_some() && state.revision == revision {
                // Displayed already matches this exact reading; bind the fresh ETag directly.
                state.commit_displayed(reading.clone(), etag.clone());
            }
            needs_apply
        };
        if should_dispatch {
            apply_reading(app, revision, reading, etag);
        }
    }

    fn apply_reading(
        app: &tauri::AppHandle,
        revision: u64,
        reading: Reading,
        etag_to_commit: Option<(String, Duration)>,
    ) {
        let handle = app.clone();
        let _ = app.run_on_main_thread(move || {
            let quota = handle.state::<QuotaIcon>();
            let mut state = quota.state.lock().unwrap();
            if !state.accepts(revision, &reading) {
                return;
            }
            let Some(tray) = handle.tray_by_id("token-bi") else {
                return;
            };
            let result = (|| -> Result<(), String> {
                if state.displayed.as_ref().map(|r| r.percent) != Some(reading.percent) {
                    let image = cached_image(&handle, reading.percent);
                    tray.with_inner_tray_icon(move |inner| {
                        // set_icon 会清除模板标记，必须原子替换，避免深色模式黑色闪烁。
                        let icon = image.try_into().map_err(|e: tauri::Error| e.to_string())?;
                        inner
                            .set_icon_with_as_template(Some(icon), true)
                            .map_err(|e| e.to_string())
                    })
                    .map_err(|e| e.to_string())??;
                }
                tray.set_tooltip(Some(reading.tooltip()))
                    .map_err(|e| e.to_string())
            })();
            match result {
                Ok(()) => state.commit_displayed(reading, etag_to_commit),
                Err(error) => {
                    state.etag = None;
                    eprintln!("Token BI quota icon: {error}");
                }
            }
        });
    }

    enum TrayFetch {
        NotModified,
        Payload { body: Value, etag: Option<String> },
        Error,
    }

    async fn fetch_tray_status(
        client: &reqwest::Client,
        etag: Option<&str>,
        use_legacy: &mut bool,
    ) -> TrayFetch {
        let path = if *use_legacy {
            "api/usage-status"
        } else {
            "api/tray-status"
        };
        let mut req = client
            .get(format!("{CONTROL_URL}{path}"))
            .timeout(Duration::from_secs(6));
        if !*use_legacy {
            if let Some(tag) = etag {
                req = req.header(reqwest::header::IF_NONE_MATCH, tag);
            }
        }
        let response = match req.send().await {
            Ok(resp) => resp,
            Err(_) => return TrayFetch::Error,
        };
        if !*use_legacy
            && matches!(
                response.status(),
                reqwest::StatusCode::NOT_FOUND | reqwest::StatusCode::METHOD_NOT_ALLOWED
            )
        {
            *use_legacy = true;
            return Box::pin(fetch_tray_status(client, None, use_legacy)).await;
        }
        if response.status() == reqwest::StatusCode::NOT_MODIFIED {
            return TrayFetch::NotModified;
        }
        if !response.status().is_success() {
            return TrayFetch::Error;
        }
        let next_etag = response
            .headers()
            .get(reqwest::header::ETAG)
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        match response.json::<Value>().await {
            Ok(body) => TrayFetch::Payload {
                body,
                etag: next_etag,
            },
            Err(_) => TrayFetch::Error,
        }
    }

    pub(crate) fn start(app: &tauri::AppHandle) {
        let app = app.clone();
        let wake = app.state::<QuotaIcon>().wake.clone();
        tauri::async_runtime::spawn(async move {
            let mut use_legacy = false;
            loop {
                let mut next_delay = tray_delay(false);
                let desktop = app.state::<DesktopState>();
                let ready = desktop.bootstrap.lock().unwrap()["phase"] == "ready";
                let visible = app
                    .get_webview_window("main")
                    .is_some_and(|w| w.is_visible().unwrap_or(false));
                // 展开时使用 panel_action 返回的同一份数据，收起时只读本机轻量快照。
                if ready && !visible && !desktop.shutdown.load(Ordering::SeqCst) {
                    let (revision, sent_etag) = {
                        let quota = app.state::<QuotaIcon>();
                        let mut state = quota.state.lock().unwrap();
                        let tag = state.etag.as_ref().map(|(t, ..)| t.clone());
                        (state.begin(), tag)
                    };
                    let fetched =
                        fetch_tray_status(&desktop.client, sent_etag.as_deref(), &mut use_legacy)
                            .await;
                    let still_hidden = !app
                        .get_webview_window("main")
                        .is_some_and(|w| w.is_visible().unwrap_or(false));
                    if !desktop.shutdown.load(Ordering::SeqCst) && still_hidden {
                        match fetched {
                            TrayFetch::NotModified => {
                                next_delay = app
                                    .state::<QuotaIcon>()
                                    .state
                                    .lock()
                                    .unwrap()
                                    .not_modified_delay(revision, sent_etag.as_deref());
                            }
                            TrayFetch::Payload { body, etag } => {
                                next_delay = tray_delay(body["syncing"] == true);
                                complete_with_etag(
                                    &app,
                                    revision,
                                    Some(&body),
                                    etag.map(|tag| (tag, next_delay)),
                                    false,
                                );
                            }
                            TrayFetch::Error => {
                                next_delay = Duration::from_secs(5);
                                complete(&app, revision, None);
                            }
                        }
                    }
                } else if !ready {
                    next_delay = Duration::from_secs(3);
                }
                let _ = tokio::time::timeout(next_delay, wake.notified()).await;
            }
        });
    }
}

#[cfg(target_os = "macos")]
pub(super) use runtime::{
    begin, clear, clear_antigravity, clear_codex, complete, start, wake, QuotaIcon,
};

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn status(metrics: Value) -> Value {
        json!({"healthy":true,"access_enabled":true,"dashboard":{
            "account":{"status":"active"},"state":"ready","metrics":metrics}})
    }

    #[test]
    fn session_wins_even_when_weekly_is_lower_and_zero_is_valid() {
        for percent in [0, 25, 100] {
            let reading = Reading::from_status(&status(json!([
                {"metric_type":"weekly","remaining_pct":1},
                {"metric_type":"session","remaining_pct":percent}
            ])));
            assert_eq!(reading.percent, Some(percent));
            assert_eq!(reading.label, "5h 额度");
        }
    }

    #[test]
    fn absent_or_invalid_session_falls_back_to_weekly() {
        assert_eq!(
            Reading::from_status(&status(json!([{"metric_type":"weekly","remaining_pct":0}])))
                .percent,
            Some(0)
        );
        for missing in [Value::Null, json!("unknown"), json!(false)] {
            let reading = Reading::from_status(&status(json!([
                {"metric_type":"session","remaining_pct":missing},
                {"metric_type":"weekly","remaining_pct":47}
            ])));
            assert_eq!(reading.percent, Some(47));
            assert_eq!(reading.label, "周额度");
        }
        assert_eq!(Reading::from_status(&status(json!([]))).percent, None);
    }

    #[test]
    fn actual_window_duration_takes_precedence_over_legacy_type() {
        let reading = Reading::from_status(&status(json!([
            {"metric_type":"session","window_minutes":60,"remaining_pct":90},
            {"metric_type":"custom","window_seconds":604800,"remaining_pct":-10},
            {"metric_type":"custom","window_minutes":300,"remaining_pct":120}
        ])));
        assert_eq!(reading.percent, Some(100));
        assert_eq!(reading.label, "5h 额度");
    }

    #[test]
    fn unavailable_and_disconnected_never_render_zero_or_old_account_data() {
        let source = status(json!([{"metric_type":"weekly","remaining_pct":60}]));
        let mut disconnected = source.clone();
        disconnected["access_enabled"] = json!(false);
        let mut failed = source.clone();
        failed["healthy"] = json!(false);
        let mut expired = source.clone();
        expired["dashboard"]["account"]["status"] = json!("expired");
        let mut switching = source;
        switching["dashboard"]["metrics"] = json!([]);
        for value in [disconnected, failed, expired, switching, Value::Null] {
            assert_eq!(Reading::from_status(&value), Reading::default());
        }
    }

    #[test]
    fn unconfirmed_codex_never_draws_a_ring_or_leaks_into_the_tooltip() {
        let mut value = status(json!([{"metric_type":"session","remaining_pct":88}]));
        value["dashboard"]["providers"]["antigravity"] = json!({
            "availability":"available", "state":"ready",
            "groups":[{"group_id":"gemini","metrics":[{"metric_type":"session","remaining_pct":42}]}]
        });
        for (account, state, provider) in [
            ("active", "source_changed", json!({})),
            ("active", "reauth_required", json!({})),
            ("pending", "ready", json!({})),
            ("expired", "stale", json!({})),
            ("invalid", "ready", json!({})),
            ("active", "ready", json!({"state":"source_changed"})),
            ("active", "stale", json!({"unverified_preview":true})),
            ("active", "ready", json!({"enabled":false})),
        ] {
            value["dashboard"]["account"]["status"] = json!(account);
            value["dashboard"]["state"] = json!(state);
            value["dashboard"]["providers"]["codex"] = provider;
            let reading = Reading::from_status(&value);
            assert_eq!(reading.percent, None);
            assert_eq!(image(reading.percent).rgba(), image(None).rgba());
            assert!(!reading.tooltip().contains("88%"));
            assert!(reading.tooltip().contains("Antigravity Gemini 5h 42%"));
        }
    }

    #[test]
    fn stale_keeps_the_same_percentage_but_labels_it_as_cached() {
        let mut value = status(json!([{"metric_type":"weekly","remaining_pct":60}]));
        let ready = Reading::from_status(&value);
        value["dashboard"]["state"] = json!("stale");
        let stale = Reading::from_status(&value);
        assert_eq!(ready.percent, stale.percent);
        assert!(stale.tooltip().contains("上次同步值"));
        assert!(!ready.tooltip().contains("上次同步值"));
    }

    #[test]
    fn old_reads_cannot_restore_data_after_logout_or_overwrite_newer_sync() {
        let mut state = State::default();
        let old = state.begin();
        let current = state.begin();
        let reading = Reading {
            percent: Some(50),
            label: "5h 额度",
            stale: false,
            agy_gemini: None,
            agy_label: "",
            agy_stale: false,
        };
        assert!(!state.accepts(old, &reading));
        assert!(state.accepts(current, &reading));
        state.displayed = Some(reading.clone());
        assert!(!state.accepts(current, &reading));
        let logout = state.begin();
        assert!(!state.accepts(current, &reading));
        assert!(state.accepts(logout, &Reading::default()));
    }

    #[test]
    fn concurrent_codex_logout_and_antigravity_disable_cannot_resurrect_codex() {
        let mut state = State::default();
        let initial = Reading {
            percent: Some(80),
            label: "5h 额度",
            stale: false,
            agy_gemini: Some(60),
            agy_label: "5h",
            agy_stale: false,
        };
        let rev0 = state.begin();
        assert!(state.set_desired(rev0, &initial, false));
        state.commit_displayed(initial, Some(("\"abc\"".into(), tray_delay(false))));

        // Codex logs out, main thread has NOT applied yet; then Antigravity disables.
        let (rev_codex, after_codex) = state.clear_codex_desired();
        assert_eq!(after_codex.percent, None);
        assert_eq!(after_codex.agy_gemini, Some(60));
        assert_eq!(state.etag, None);

        let (rev_agy, after_both) = state.clear_antigravity_desired();
        assert_eq!(after_both.percent, None);
        assert_eq!(after_both.agy_gemini, None);
        assert_eq!(after_both, Reading::default());
        assert!(!state.accepts(rev_codex, &after_codex));
        assert!(state.accepts(rev_agy, &after_both));
    }

    #[test]
    fn valid_304_keeps_syncing_cadence_until_a_new_payload_confirms_idle() {
        let mut state = State::new_initialized();
        let reading = Reading::from_status(&status(
            json!([{"metric_type":"session","remaining_pct":42}]),
        ));
        for (tag, syncing, seconds) in [("busy", true, 3), ("idle", false, 15)] {
            state.commit_displayed(reading.clone(), Some((tag.into(), tray_delay(syncing))));
            for _ in 0..2 {
                let rev = state.begin();
                assert_eq!(
                    state.not_modified_delay(rev, Some(tag)),
                    Duration::from_secs(seconds)
                );
            }
        }
    }

    #[test]
    fn etag_is_invalidated_by_panel_updates_and_must_match_displayed_reading() {
        let mut state = State::default();
        let initial = Reading {
            percent: Some(50),
            label: "5h 额度",
            stale: false,
            agy_gemini: None,
            agy_label: "",
            agy_stale: false,
        };
        let r1 = state.begin();
        state.set_desired(r1, &initial, false);
        state.commit_displayed(initial.clone(), Some(("\"e1\"".into(), tray_delay(false))));
        assert_eq!(
            state.not_modified_delay(r1, Some("\"e1\"")),
            Duration::from_secs(15)
        );

        // Panel-driven update invalidates ETag so a subsequent 304 cannot skip rendering.
        let updated = Reading {
            percent: Some(40),
            ..initial.clone()
        };
        let r2 = state.begin();
        assert!(state.set_desired(r2, &updated, true));
        assert_eq!(
            state.not_modified_delay(r2, Some("\"e1\"")),
            Duration::from_millis(50)
        );
        assert_eq!(state.etag, None);

        // Even if an ETag is present, a mismatch between its bound reading and displayed must reject 304.
        state.displayed = Some(initial);
        state.etag = Some(("\"e2\"".into(), updated, tray_delay(true)));
        assert_eq!(
            state.not_modified_delay(r2, Some("\"e2\"")),
            Duration::from_millis(50)
        );
        assert!(state.etag.is_none());
    }

    #[test]
    fn losing_verified_identity_replaces_displayed_quota_even_without_preview_flag() {
        let mut value = status(json!([{"metric_type":"session", "remaining_pct":42}]));
        let codex_only = Reading::from_status(&value);
        value["dashboard"]["providers"]["antigravity"] = json!({
            "enabled": true, "availability": "available", "state": "ready",
            "account_label": "old****@example.test",
            "groups": [{"group_id":"gemini", "metrics":[
                {"metric_type":"session", "remaining_pct":97}
            ]}]
        });
        let verified = Reading::from_status(&value);
        assert!(verified.tooltip().contains("Antigravity Gemini 5h 97%"));
        assert_eq!(verified.percent, Some(42));

        for availability in ["probe_failed", "detecting"] {
            let mut state = State::default();
            let initial = state.begin();
            assert!(state.accepts(initial, &verified));
            state.displayed = Some(verified.clone());

            // Keep the old account and quota in the payload without a preview flag.
            value["dashboard"]["providers"]["antigravity"]["availability"] = json!(availability);
            let next = Reading::from_status(&value);
            let revision = state.begin();
            assert!(state.accepts(revision, &next));
            assert_eq!(next, codex_only);
            assert_eq!(image(next.percent).rgba(), image(verified.percent).rgba());
            let tooltip = next.tooltip();
            assert!(tooltip.contains("5h 额度剩余 42%"));
            assert!(!tooltip.contains("Antigravity"));
            assert!(!tooltip.contains("97%"));
            assert!(!tooltip.contains("old****@example.test"));
        }
    }

    #[test]
    fn unverified_history_never_affects_tooltip_or_codex_ring() {
        let mut status = json!({
            "healthy": true,
            "dashboard": {
                "account": {"status": "active"},
                "state": "ready",
                "metrics": [{"metric_type": "session", "remaining_pct": 42}]
            }
        });
        let codex_only = Reading::from_status(&status);
        for availability in ["detecting", "probe_failed", "available"] {
            status["dashboard"]["providers"]["antigravity"] = json!({
                "enabled": true, "availability": availability, "state": "stale",
                "unverified_preview": true, "syncing": true,
                "groups": [{"group_id":"gemini", "metrics":[
                    {"metric_type":"session", "remaining_pct":97}
                ]}]
            });
            let reading = Reading::from_status(&status);
            assert_eq!(reading, codex_only);
            assert_eq!(reading.percent, Some(42));
            assert!(!reading.tooltip().contains("Antigravity"));
            assert!(!reading.tooltip().contains("97%"));
        }
        status["access_enabled"] = json!(false);
        let reading = Reading::from_status(&status);
        assert_eq!(reading.percent, None);
        assert!(!reading.tooltip().contains("Antigravity"));
    }

    #[test]
    fn antigravity_appears_in_tooltip_without_altering_codex_ring_semantics() {
        let with_agy = json!({
            "healthy": true,
            "access_enabled": true,
            "dashboard": {
                "account": {"status": "active"},
                "state": "ready",
                "metrics": [{"metric_type": "session", "remaining_pct": 88}],
                "providers": {
                    "antigravity": {
                        "enabled": true,
                        "availability": "available",
                        "groups": [{
                            "group_id": "gemini",
                            "metrics": [
                                {"metric_type": "weekly", "remaining_pct": 99},
                                {"metric_type": "session", "remaining_pct": 97}
                            ]
                        }]
                    }
                }
            }
        });
        let reading = Reading::from_status(&with_agy);
        assert_eq!(reading.percent, Some(88));
        assert_eq!(reading.agy_gemini, Some(97));
        assert!(reading.tooltip().contains("5h 额度剩余 88%"));
        assert!(reading.tooltip().contains("Antigravity Gemini 5h 97%"));

        let logged_out = json!({
            "healthy": true,
            "access_enabled": false,
            "dashboard": {
                "account": null,
                "state": "empty",
                "metrics": [],
                "providers": {
                    "antigravity": {
                        "enabled": true,
                        "availability": "available",
                        "state": "stale",
                        "groups": [{
                            "group_id": "gemini",
                            "metrics": [{"metric_type": "weekly", "remaining_pct": 99}]
                        }]
                    }
                }
            }
        });
        let agy_only = Reading::from_status(&logged_out);
        assert_eq!(agy_only.percent, None);
        assert_eq!(agy_only.agy_gemini, Some(99));
        assert!(agy_only
            .tooltip()
            .contains("Antigravity Gemini 7d 99%（上次记录）"));
        assert!(!agy_only.tooltip().contains("暂无有效额度"));
    }

    #[test]
    fn ring_preserves_outer_pixels_and_proportion_including_endpoints() {
        let mut previous = 0;
        for percent in [0, 25, 50, 75, 100] {
            let icon = image(Some(percent));
            assert_eq!((icon.width(), icon.height()), (SIZE, SIZE));
            let mut coverage = 0;
            for (index, pixel) in icon.rgba().chunks_exact(4).enumerate() {
                let x = (index % SIZE as usize) as f64 + 0.5 - CENTER.0;
                let y = (index / SIZE as usize) as f64 + 0.5 - CENTER.1;
                if x.hypot(y) >= INNER_BOUNDARY {
                    assert_eq!(pixel, &MENUBAR_TEMPLATE.rgba()[index * 4..index * 4 + 4]);
                } else {
                    coverage += pixel[3] as u32;
                    assert_eq!(&pixel[..3], &[0, 0, 0]);
                }
            }
            if percent == 0 {
                assert_eq!(coverage, 0);
            } else {
                assert!(coverage > previous);
            }
            previous = coverage;
        }
        assert_ne!(image(None).rgba(), image(Some(0)).rgba());
        // 未知态有中线；完整内环仍为空心，而不是实心圆。
        let center = (18 * SIZE as usize + 17) * 4 + 3;
        assert_eq!(image(None).rgba()[center], 255);
        assert_eq!(image(Some(100)).rgba()[center], 0);
    }

    #[test]
    fn arc_starts_at_upper_left_and_expands_clockwise() {
        let alpha = |percent, x, y| image(Some(percent)).rgba()[(y * SIZE as usize + x) * 4 + 3];
        assert!(alpha(25, 17, 9) > 200);
        assert_eq!(alpha(25, 26, 18), 0);
        assert!(alpha(50, 26, 18) > 200);
        assert_eq!(alpha(50, 17, 27), 0);
        assert!(alpha(75, 17, 27) > 200);
        assert_eq!(alpha(75, 8, 18), 0);
        assert!(alpha(100, 8, 18) > 200);
    }

    #[test]
    #[ignore = "显式导出生产渲染结果供本地视觉验收"]
    fn export_quota_icon_preview_when_requested() {
        let directory = std::env::var_os("TOKEN_BI_ICON_QA_DIR").expect("TOKEN_BI_ICON_QA_DIR");
        let directory = std::path::PathBuf::from(directory);
        std::fs::create_dir_all(&directory).unwrap();
        for percent in [
            None,
            Some(0),
            Some(1),
            Some(25),
            Some(50),
            Some(75),
            Some(100),
        ] {
            let name = percent
                .map(|p| p.to_string())
                .unwrap_or_else(|| "unknown".into());
            std::fs::write(
                directory.join(format!("{name}.rgba")),
                image(percent).rgba(),
            )
            .unwrap();
        }
    }
}
