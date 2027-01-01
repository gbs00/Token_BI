use base64::{engine::general_purpose::STANDARD, Engine};
use semver::Version;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::cmp::Ordering;
use std::io::Write;
use std::sync::{atomic::Ordering::SeqCst, Arc, Condvar, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::{async_runtime::JoinHandle, Emitter, Manager, Url, WebviewWindow};
use tauri_plugin_updater::{Error, Update, UpdaterExt};

use super::{spawn_reserved_services, trusted_window, DesktopState};

const INTERVAL: Duration = Duration::from_secs(6 * 3600);
const STALE: Duration = Duration::from_secs(5 * 60);
const SIGNATURE_ERROR: &str = "更新签名校验失败。请重新检查更新。";

#[derive(Clone, Debug, Eq, PartialEq)]
struct Identity {
    version: Version,
    download_url: Url,
    signature: String,
}

struct Candidate<T> {
    identity: Identity,
    release: T,
}

struct Package {
    identity: Identity,
    file: tempfile::NamedTempFile,
    digest: [u8; 32],
}

impl Package {
    fn save(identity: Identity, bytes: &[u8]) -> Result<Self, String> {
        let mut file = tempfile::NamedTempFile::new().map_err(|e| e.to_string())?;
        file.write_all(bytes).map_err(|e| e.to_string())?;
        file.flush().map_err(|e| e.to_string())?;
        Ok(Self {
            identity,
            file,
            digest: Sha256::digest(bytes).into(),
        })
    }

    fn read_verified(&self, identity: &Identity) -> Result<Vec<u8>, String> {
        if &self.identity != identity {
            return Err("更新包与当前版本信息不一致，请重新下载。".into());
        }
        let bytes = std::fs::read(self.file.path()).map_err(|e| e.to_string())?;
        if <[u8; 32]>::from(Sha256::digest(&bytes)) != self.digest {
            return Err("已下载的更新包发生变化，请重新下载。".into());
        }
        Ok(bytes)
    }
}

#[derive(Clone, Copy)]
struct Now {
    wall: SystemTime,
    mono: Instant,
}

impl Now {
    fn get() -> Self {
        Self {
            wall: SystemTime::now(),
            mono: Instant::now(),
        }
    }
}

#[derive(Clone, Copy, Eq, PartialEq)]
enum Trigger {
    Manual,
    Stale,
    Scheduled,
}

struct Schedule {
    observed: Now,
    elapsed: Duration,
    last_attempt_at: Option<SystemTime>,
    last_success_at: Option<SystemTime>,
    attempt_tick: Duration,
    success_tick: Duration,
    retry_at: Option<Duration>,
    failures: u32,
}

impl Schedule {
    fn new(now: Now) -> Self {
        Self {
            observed: now,
            elapsed: Duration::ZERO,
            last_attempt_at: None,
            last_success_at: None,
            attempt_tick: Duration::ZERO,
            success_tick: Duration::ZERO,
            retry_at: None,
            failures: 0,
        }
    }

    // Sample both clocks so sleep counts even if Instant pauses. Rebase on each
    // observation so a wall clock rollback never leaves a deadline in the future.
    fn observe(&mut self, now: Now) {
        let wall = now
            .wall
            .duration_since(self.observed.wall)
            .unwrap_or_default();
        let mono = now.mono.saturating_duration_since(self.observed.mono);
        self.elapsed = self.elapsed.saturating_add(wall.max(mono));
        self.observed = now;
    }

    fn due(&self, trigger: Trigger) -> bool {
        if trigger == Trigger::Manual {
            return true;
        }
        if trigger == Trigger::Stale
            && self.last_attempt_at.is_some()
            && self.elapsed.saturating_sub(self.attempt_tick) < STALE
        {
            return false;
        }
        if let Some(retry_at) = self.retry_at {
            return self.elapsed >= retry_at;
        }
        trigger == Trigger::Stale
            || self.last_success_at.is_none()
            || self.elapsed.saturating_sub(self.success_tick) >= INTERVAL
    }

    fn attempted(&mut self, now: Now) {
        self.observe(now);
        self.last_attempt_at = Some(now.wall);
        self.attempt_tick = self.elapsed;
    }

    fn succeeded(&mut self, now: Now) {
        self.observe(now);
        self.last_success_at = Some(now.wall);
        self.success_tick = self.elapsed;
        self.retry_at = None;
        self.failures = 0;
    }

    fn failed(&mut self, now: Now) {
        self.observe(now);
        self.failures = self.failures.saturating_add(1);
        let seconds = (60 * (1u64 << self.failures.saturating_sub(1).min(6))).min(3600);
        self.retry_at = Some(self.elapsed + Duration::from_secs(seconds));
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Intent {
    Check,
    Download,
    Install,
}

impl Intent {
    fn phase(self) -> &'static str {
        match self {
            Self::Check => "checking",
            Self::Download => "downloading",
            Self::Install => "installing",
        }
    }

    fn error_phase(self) -> &'static str {
        match self {
            Self::Check => "check_error",
            Self::Download => "download_error",
            Self::Install => "install_error",
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct Operation {
    seq: u64,
    intent: Intent,
    passive: bool,
}

struct Approval {
    operation: Operation,
    identity: Identity,
}

struct CheckFailure {
    message: String,
    temporary: bool,
}

impl CheckFailure {
    fn invalid(message: &str) -> Self {
        Self {
            message: message.into(),
            temporary: false,
        }
    }
}

pub(super) struct Updates(Mutex<Inner<Update>>, Condvar);

struct Inner<T> {
    candidate: Option<Candidate<T>>,
    package: Option<Arc<Package>>,
    revision: u64,
    seq: u64,
    active: Option<Operation>,
    async_task: Option<JoinHandle<()>>,
    exiting: bool,
    launching: bool,
    preparing: bool,
    committing_install: bool,
    approval: Option<Approval>,
    manifest_blocked: bool,
    signature_blocked: Option<Identity>,
    error: Option<(&'static str, String)>,
    received: u64,
    total: Option<u64>,
    schedule: Schedule,
}

impl Default for Updates {
    fn default() -> Self {
        Self(Mutex::new(Inner::new(Now::get())), Condvar::new())
    }
}

impl<T> Inner<T> {
    fn new(now: Now) -> Self {
        Self {
            candidate: None,
            package: None,
            revision: 0,
            seq: 0,
            active: None,
            async_task: None,
            exiting: false,
            launching: false,
            preparing: false,
            committing_install: false,
            approval: None,
            manifest_blocked: false,
            signature_blocked: None,
            error: None,
            received: 0,
            total: None,
            schedule: Schedule::new(now),
        }
    }

    fn ready(&self) -> bool {
        matches!((&self.package, &self.candidate), (Some(package), Some(candidate))
            if package.identity == candidate.identity)
    }

    fn phase(&self) -> &'static str {
        if let Some(op) = self.active {
            // Keep the existing controls visible during a background check.
            if op.intent != Intent::Check || (!op.passive && self.candidate.is_none()) {
                return op.intent.phase();
            }
        }
        if let Some((phase, _)) = &self.error {
            return phase;
        }
        self.candidate_phase()
            .unwrap_or(if self.schedule.last_success_at.is_some() {
                "latest"
            } else {
                "idle"
            })
    }

    fn candidate_phase(&self) -> Option<&'static str> {
        self.candidate
            .as_ref()
            .map(|_| if self.ready() { "ready" } else { "available" })
    }

    fn revision_token(&self) -> String {
        self.revision.to_string()
    }

    fn reserve(
        &mut self,
        intent: Intent,
        trigger: Trigger,
        revision: Option<&str>,
        approval_token: Option<&str>,
        now: Now,
    ) -> Result<Option<Operation>, String> {
        self.schedule.observe(now);
        if self.exiting {
            return Err("应用正在退出。".into());
        }
        if let Some(active) = self.active {
            if trigger != Trigger::Manual {
                return Ok(None);
            }
            return Err(if active.intent == Intent::Check {
                "点击时正在检查更新，请在检查完成后再试。"
            } else {
                "已有更新操作正在进行，请稍候。"
            }
            .into());
        }
        if intent == Intent::Check && !self.schedule.due(trigger) {
            return Ok(None);
        }
        if intent != Intent::Check && self.candidate.is_none() {
            return Err("请先检查更新。".into());
        }
        if intent == Intent::Download && self.ready() {
            return Err("当前版本已下载，请确认后安装或重新检查更新。".into());
        }
        if intent == Intent::Install
            && (!self.ready() || revision != Some(self.revision_token().as_str()))
        {
            return Err("更新信息已变化，请确认当前版本后重试。".into());
        }
        if let Some(token) = approval_token {
            let eligible = self.candidate.as_ref().is_some_and(|candidate| {
                self.can_continue(&candidate.identity)
                    && self.approval.as_ref().is_some_and(|approval| {
                        approval.operation.intent == intent
                            && approval.operation.seq.to_string() == token
                            && approval.identity == candidate.identity
                    })
            });
            if !eligible {
                return Err("继续更新的确认已失效，请重新检查。".into());
            }
        }
        self.seq += 1;
        let op = Operation {
            seq: self.seq,
            intent,
            passive: trigger != Trigger::Manual,
        };
        self.active = Some(op);
        self.preparing = approval_token.is_none() && intent != Intent::Check;
        if intent != Intent::Check {
            self.approval = None;
            self.error = None;
            self.received = 0;
            self.total = None;
        }
        if approval_token.is_none() {
            self.schedule.attempted(now);
        }
        Ok(Some(op))
    }

    fn current(&self, op: Operation) -> bool {
        !self.exiting && self.seq == op.seq && self.active == Some(op)
    }

    fn finish(&mut self, op: Operation) {
        if self.active == Some(op) {
            self.active = None;
            self.async_task = None;
            self.preparing = false;
            self.committing_install = false;
        }
    }

    fn begin_exit(&mut self, restarting: bool) -> bool {
        if self.committing_install && !restarting {
            return false;
        }
        self.mark_exiting();
        true
    }

    fn mark_exiting(&mut self) {
        if !self.exiting {
            self.exiting = true;
            self.seq += 1;
            self.approval = None;
            if let Some(task) = &self.async_task {
                task.abort();
            }
        }
    }

    fn resume_after_exit(&mut self) -> Option<(Operation, JoinHandle<()>)> {
        self.exiting = false;
        // Keep the slot reserved until the aborted future drops its request.
        self.active.zip(self.async_task.take())
    }

    fn can_continue(&self, identity: &Identity) -> bool {
        !self.manifest_blocked && self.signature_blocked.as_ref() != Some(identity)
    }

    fn check_failed(&mut self, op: Operation, failure: CheckFailure, now: Now) {
        self.schedule.failed(now);
        self.manifest_blocked |= !failure.temporary;
        let mut message = failure.message;
        if failure.temporary {
            if let Some(candidate) = &self.candidate {
                let identity = &candidate.identity;
                message = format!(
                    "暂时无法确认最新版本，上次发现版本为 {}。",
                    identity.version
                );
                if !self.can_continue(identity) {
                    message.push_str("请重新检查更新后再继续。");
                } else if op.intent != Intent::Check {
                    self.approval = Some(Approval {
                        operation: op,
                        identity: identity.clone(),
                    });
                }
            }
        }
        let phase = match (op.intent, failure.temporary, self.candidate_phase()) {
            (Intent::Check, true, Some(phase)) => phase,
            _ => op.intent.error_phase(),
        };
        self.error = Some((phase, message));
    }

    fn reconcile(
        &mut self,
        found: Option<Candidate<T>>,
        installed: &Version,
        now: Now,
    ) -> Result<(), CheckFailure> {
        if let (Some(found), Some(current)) = (&found, &self.candidate) {
            if found
                .identity
                .version
                .cmp_precedence(&current.identity.version)
                == Ordering::Less
            {
                return Err(CheckFailure::invalid(
                    "更新清单返回了较旧的版本，已保留上次发现的版本。请重新检查。",
                ));
            }
        }
        let found = found.filter(|candidate| {
            candidate.identity.version.cmp_precedence(installed) == Ordering::Greater
        });
        let previous = self.candidate.as_ref().map(|c| &c.identity);
        let next = found.as_ref().map(|c| &c.identity);
        if previous != next {
            self.package = None;
            self.revision = self.seq;
        }
        self.candidate = found;
        self.manifest_blocked = false;
        self.schedule.succeeded(now);
        Ok(())
    }

    // A preflight may advance a download, but never an installation.
    fn preflight(
        &mut self,
        op: Operation,
        result: Result<Option<Candidate<T>>, CheckFailure>,
        installed: &Version,
        now: Now,
    ) -> bool {
        if !self.current(op) {
            self.finish(op);
            return false;
        }
        self.preparing = false;
        self.approval = None;
        self.error = None;
        let revision = self.revision;
        let result = result.and_then(|found| self.reconcile(found, installed, now));
        if let Err(failure) = result {
            self.check_failed(op, failure, now);
        } else if self.candidate.is_some() {
            match op.intent {
                Intent::Download if !self.ready() => return true,
                Intent::Install if self.revision == revision && self.ready() => return true,
                Intent::Install => {
                    self.error = Some((
                        "available",
                        "更新版本或安装包已变化，请下载当前版本。".into(),
                    ));
                }
                _ => {}
            }
        }
        self.finish(op);
        false
    }

    fn progress(&mut self, op: Operation, chunk: usize, total: Option<u64>) {
        if self.current(op) && op.intent == Intent::Download && !self.preparing {
            self.received += chunk as u64;
            self.total = total;
        }
    }

    fn downloaded(
        &mut self,
        op: Operation,
        identity: Identity,
        result: Result<Package, (String, bool)>,
    ) {
        if self.current(op) {
            match result {
                Ok(package)
                    if package.identity == identity
                        && self
                            .candidate
                            .as_ref()
                            .is_some_and(|c| c.identity == identity) =>
                {
                    self.package = Some(Arc::new(package));
                    if self.signature_blocked.as_ref() == Some(&identity) {
                        self.signature_blocked = None;
                    }
                }
                Ok(_) => {
                    self.error = Some((
                        "download_error",
                        "下载包与当前版本不一致，请重新下载。".into(),
                    ));
                }
                Err((message, blocked)) => {
                    if blocked {
                        self.signature_blocked = Some(identity);
                    }
                    self.error = Some(("download_error", message));
                }
            }
        }
        self.finish(op);
    }

    // Launch, install commit and exit share this lock. Only reserve the work here.
    fn reserve_launch(&mut self, bootstrap: &Mutex<Value>) -> Result<bool, String> {
        if self.exiting
            || self.committing_install
            || self.active.is_some_and(|op| op.intent == Intent::Install)
        {
            return Err("正在安装更新或退出应用，请稍候。".into());
        }
        if self.launching {
            return Ok(false);
        }
        self.launching = true;
        *bootstrap.lock().unwrap() = json!({"phase": "starting"});
        Ok(true)
    }

    fn commit_install(&mut self, op: Operation) -> bool {
        if self.launching || !self.current(op) || op.intent != Intent::Install || self.preparing {
            return false;
        }
        self.committing_install = true;
        true
    }
}

impl Updates {
    pub(super) fn begin_exit(&self, restarting: bool) -> bool {
        self.0.lock().unwrap().begin_exit(restarting)
    }

    pub(super) fn cancel_exit(&self, app: &tauri::AppHandle) {
        let cancelled = self.0.lock().unwrap().resume_after_exit();
        if let Some((op, task)) = cancelled {
            let app = app.clone();
            tauri::async_runtime::spawn(async move {
                let _ = task.await;
                app.state::<Updates>().0.lock().unwrap().finish(op);
            });
        }
    }

    pub(super) fn discard_package(&self) {
        let mut inner = self.0.lock().unwrap();
        inner.mark_exiting();
        inner.package = None;
    }

    pub(super) fn installing(&self) -> bool {
        self.0
            .lock()
            .unwrap()
            .active
            .is_some_and(|op| op.intent == Intent::Install)
    }

    pub(super) fn retry_services(&self, app: &tauri::AppHandle) -> Result<(), String> {
        let state = app.state::<DesktopState>();
        let reserved = self.0.lock().unwrap().reserve_launch(&state.bootstrap)?;
        if reserved {
            spawn_reserved_services(app);
        }
        Ok(())
    }

    pub(super) fn finish_launch(&self) {
        self.0.lock().unwrap().launching = false;
        self.1.notify_all();
    }

    pub(super) fn wait_for_launch_idle(&self) {
        let mut inner = self.0.lock().unwrap();
        while inner.launching {
            inner = self.1.wait(inner).unwrap();
        }
    }

    pub(super) fn snapshot(&self) -> Value {
        let inner = self.0.lock().unwrap();
        let candidate = inner.candidate.as_ref();
        json!({
            "phase": inner.phase(),
            "checking": inner.active.is_some_and(|op| op.intent == Intent::Check),
            "preparing": inner.preparing,
            "error": inner.error.as_ref().map(|(_, error)| error),
            "current_version": env!("CARGO_PKG_VERSION"),
            "version": candidate.map(|c| c.release.version.as_str()),
            "notes": candidate.and_then(|c| c.release.body.as_ref()),
            "available": candidate.is_some(),
            "package_ready": inner.ready(),
            "revision": inner.revision_token(),
            "continue": inner.approval.as_ref().map(|approval| json!({
                "token": approval.operation.seq.to_string(),
                "action": match approval.operation.intent {
                    Intent::Install => "continue_install",
                    _ => "continue_download",
                },
                "version": approval.identity.version.to_string(),
            })),
            "received": inner.received,
            "total": inner.total,
            "checked_at": timestamp(inner.schedule.last_success_at),
            "last_attempt_at": timestamp(inner.schedule.last_attempt_at),
        })
    }
}

fn timestamp(time: Option<SystemTime>) -> u64 {
    time.and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .unwrap_or_default()
        .as_secs()
}

fn emit_update_state(app: &tauri::AppHandle) {
    let _ = app.emit_to("main", "update-state", ());
}

pub(super) fn start_scheduler(app: &tauri::AppHandle) {
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(30)).await;
            let _ = start(&app, Intent::Check, Trigger::Scheduled, None, None);
        }
    });
}

fn official_https(url: &Url) -> bool {
    url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
}

fn allowed_download(url: &Url) -> bool {
    if !official_https(url)
        || url.host_str() != Some("github.com")
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return false;
    }
    let Some(asset) = url
        .path()
        .strip_prefix("/gbs00/Token_BI/releases/download/")
    else {
        return false;
    };
    let Some((tag, filename)) = asset.split_once('/') else {
        return false;
    };
    [tag, filename].iter().all(|part| {
        !part.is_empty()
            && part
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-+".contains(&c))
    })
}

fn allowed_redirect(url: &Url) -> bool {
    official_https(url)
        && (url.host_str() == Some("github.com")
            && url.path().starts_with("/gbs00/Token_BI/releases/")
            || matches!(
                url.host_str(),
                Some("release-assets.githubusercontent.com" | "objects.githubusercontent.com")
            ))
}

fn decoded_text(value: &str) -> Option<String> {
    String::from_utf8(STANDARD.decode(value).ok()?).ok()
}

fn valid_signature(signature: &str, pubkey: &str) -> bool {
    use minisign_verify::{Error::UnsupportedLegacyMode, PublicKey, Signature};
    let Some(key) = decoded_text(pubkey).and_then(|text| PublicKey::decode(&text).ok()) else {
        return false;
    };
    let Some(signature) = decoded_text(signature).and_then(|text| Signature::decode(&text).ok())
    else {
        return false;
    };
    // This checks the signer ID before an archive is available. The plugin
    // verifies the complete signature over the actual bytes during download.
    matches!(
        key.verify_stream(&signature),
        Ok(_) | Err(UnsupportedLegacyMode)
    )
}

fn temporary_network(error: &reqwest::Error) -> bool {
    if error.is_decode() || error.is_redirect() {
        return false;
    }
    if error.is_timeout() {
        return true;
    }
    if !error.is_connect() {
        return false;
    }
    // A TLS certificate error or redirect-policy rejection cannot grant offline
    // approval. Only recognized transport errors can do that.
    let mut cause = std::error::Error::source(error);
    while let Some(error) = cause {
        // The HTTP connector wraps OS DNS lookup failures in this error.
        if error.to_string() == "dns error" {
            return true;
        }
        if let Some(io) = error.downcast_ref::<std::io::Error>() {
            use std::io::ErrorKind::*;
            return matches!(
                io.kind(),
                ConnectionRefused
                    | ConnectionReset
                    | ConnectionAborted
                    | NotConnected
                    | NetworkUnreachable
                    | HostUnreachable
                    | NetworkDown
                    | TimedOut
            );
        }
        cause = error.source();
    }
    false
}

fn classify_check_error(error: Error) -> CheckFailure {
    // The plugin can wrap JSON decoding as Reqwest and HTTP status failures as
    // ReleaseNotFound. Treat both as hard failures unless transport is confirmed.
    let temporary = matches!(&error, Error::Reqwest(e) if temporary_network(e));
    CheckFailure {
        temporary,
        message: friendly_error(&error),
    }
}

fn signature_error(error: &Error) -> bool {
    matches!(
        error,
        Error::Minisign(_) | Error::Base64(_) | Error::SignatureUtf8(_)
    )
}

fn friendly_error(error: &Error) -> String {
    match error {
        error if signature_error(error) => SIGNATURE_ERROR.into(),
        Error::Reqwest(e) if e.is_timeout() => "连接更新服务超时，请稍后重试。".into(),
        Error::Reqwest(e) if e.is_decode() => "更新清单格式无效，请重新检查。".into(),
        Error::Reqwest(e) if e.is_redirect() => {
            "更新服务返回了不允许的跳转地址，请重新检查。".into()
        }
        Error::Reqwest(_) | Error::Network(_) => {
            "无法连接更新服务，请检查网络或代理后重试。".into()
        }
        Error::Io(_) => "无法读写更新文件，请检查磁盘空间和安装目录权限。".into(),
        Error::ReleaseNotFound
        | Error::Serialization(_)
        | Error::TargetNotFound(_)
        | Error::TargetsNotFound(_)
        | Error::Semver(_)
        | Error::UrlParse(_) => "更新清单暂不可用或不支持此设备，请重新检查。".into(),
        _ => "更新未完成，请稍后重试或手动安装官方 Release。".into(),
    }
}

async fn fetch_candidate(
    app: &tauri::AppHandle,
) -> Result<Option<Candidate<Update>>, CheckFailure> {
    let updater = app
        .updater_builder()
        .timeout(Duration::from_secs(8))
        // Validate even releases that the plugin would otherwise hide as None.
        .version_comparator(|_, _| true)
        .configure_client(|client| {
            client.redirect(reqwest::redirect::Policy::custom(|redirect| {
                if redirect.previous().len() < 8 && allowed_redirect(redirect.url()) {
                    redirect.follow()
                } else {
                    redirect.error("unexpected update redirect")
                }
            }))
        })
        .build()
        .map_err(classify_check_error)?;
    let Some(release) = updater.check().await.map_err(classify_check_error)? else {
        return Ok(None);
    };
    if !allowed_download(&release.download_url) {
        return Err(CheckFailure::invalid(
            "更新地址不属于 Token BI 官方发布，请重新检查。",
        ));
    }
    let pubkey = app
        .config()
        .plugins
        .0
        .get("updater")
        .and_then(|config| config["pubkey"].as_str())
        .unwrap_or_default();
    if !valid_signature(&release.signature, pubkey) {
        return Err(CheckFailure::invalid(SIGNATURE_ERROR));
    }
    let version =
        Version::parse(&release.version).map_err(|error| classify_check_error(error.into()))?;
    let identity = Identity {
        version,
        download_url: release.download_url.clone(),
        signature: release.signature.clone(),
    };
    Ok(Some(Candidate { identity, release }))
}

fn start(
    app: &tauri::AppHandle,
    intent: Intent,
    trigger: Trigger,
    revision: Option<&str>,
    approval: Option<&str>,
) -> Result<(), String> {
    let state = app.state::<Updates>();
    let mut inner = state.0.lock().unwrap();
    let op = inner.reserve(intent, trigger, revision, approval, Now::get())?;
    let Some(op) = op else {
        return Ok(());
    };
    let offline = approval.is_some();
    let emit_handle = app.clone();
    let app = app.clone();
    inner.async_task = Some(tauri::async_runtime::spawn(async move {
        {
            let state = app.state::<Updates>();
            let mut inner = state.0.lock().unwrap();
            if !inner.current(op) {
                inner.finish(op);
                return;
            }
        }
        if !offline {
            let result = fetch_candidate(&app).await;
            let state = app.state::<Updates>();
            let installed = &app.package_info().version;
            let keep_going = state
                .0
                .lock()
                .unwrap()
                .preflight(op, result, installed, Now::get());
            emit_update_state(&app);
            if !keep_going {
                return;
            }
        }
        let (identity, release) = {
            let state = app.state::<Updates>();
            let mut inner = state.0.lock().unwrap();
            if !inner.current(op) {
                inner.finish(op);
                return;
            }
            let candidate = inner
                .candidate
                .as_ref()
                .expect("preflight selected a candidate");
            let identity = candidate.identity.clone();
            let release = candidate.release.clone();
            if intent == Intent::Install {
                let package = inner
                    .package
                    .clone()
                    .expect("install reserved a matching package");
                // The blocking worker owns the slot through commit or recovery.
                inner.async_task = None;
                let app = app.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    install(&app, op, identity, release, package)
                });
                return;
            }
            (identity, release)
        };
        download(&app, op, identity, release).await;
    }));
    drop(inner);
    emit_update_state(&emit_handle);
    Ok(())
}

async fn download(app: &tauri::AppHandle, op: Operation, identity: Identity, mut release: Update) {
    release.timeout = Some(Duration::from_secs(15 * 60));
    let state = app.state::<Updates>();
    let last_emit = Mutex::new(Instant::now() - Duration::from_secs(1));
    let bytes = release
        .download(
            |chunk, total| {
                state.0.lock().unwrap().progress(op, chunk, total);
                let mut guard = last_emit.lock().unwrap();
                if guard.elapsed() >= Duration::from_millis(150) {
                    *guard = Instant::now();
                    drop(guard);
                    emit_update_state(app);
                }
            },
            || {},
        )
        .await;
    let result = match bytes {
        Ok(bytes) => Package::save(identity.clone(), &bytes).map_err(|message| (message, false)),
        Err(error) => {
            let blocked =
                signature_error(&error) || matches!(&error, Error::Reqwest(e) if e.is_redirect());
            Err((friendly_error(&error), blocked))
        }
    };
    state.0.lock().unwrap().downloaded(op, identity, result);
    emit_update_state(app);
}

fn install(
    app: &tauri::AppHandle,
    op: Operation,
    identity: Identity,
    release: Update,
    package: Arc<Package>,
) {
    let updates = app.state::<Updates>();
    let state = app.state::<DesktopState>();
    {
        let mut inner = updates.0.lock().unwrap();
        if !inner.current(op) {
            inner.finish(op);
            return;
        }
    }
    let verified = package.read_verified(&identity);
    let bad_package = verified.is_err();
    let mut stopped_for_install = false;
    let result = verified.and_then(|bytes| {
        ensure_writable_install()?;
        {
            let mut inner = updates.0.lock().unwrap();
            if !inner.commit_install(op) {
                return Err(if inner.launching {
                    "本地服务正在启动，请稍后重试安装。"
                } else {
                    "应用正在退出。"
                }
                .into());
            }
        }
        if state
            .child
            .lock()
            .map_err(|_| "无法读取后台服务状态。")?
            .is_none()
        {
            return Err("当前后台不归本实例管理，请先退出其来源应用并重新打开 Token BI。".into());
        }
        stopped_for_install = true;
        super::super::stop_app_services_once(&state.child, &state.shutdown)?;
        if !updates.0.lock().unwrap().current(op) {
            return Err("应用正在退出。".into());
        }
        release.install(bytes).map_err(|e| friendly_error(&e))
    });
    drop(package);
    let mut inner = updates.0.lock().unwrap();
    if !inner.current(op) {
        inner.finish(op);
        return;
    }
    match result {
        Ok(()) => {
            inner.package = None;
            // Keep the commit gate closed until the restart event begins.
            drop(inner);
            app.restart();
        }
        Err(message) => {
            if bad_package {
                inner.package = None;
            }
            inner.error = Some((op.intent.error_phase(), message));
            if stopped_for_install {
                // Reset shutdown while install slot is still held so concurrent quit cannot race it.
                state.shutdown.store(false, SeqCst);
            }
            inner.finish(op);
            // Hand the install slot directly to recovery before another install or quit can start.
            let relaunch =
                stopped_for_install && inner.reserve_launch(&state.bootstrap).unwrap_or(false);
            drop(inner);
            if relaunch {
                spawn_reserved_services(app);
            }
            emit_update_state(app);
        }
    }
}

fn ensure_writable_install() -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let bundle = exe
        .ancestors()
        .find(|p| p.extension().is_some_and(|ext| ext == "app"))
        .ok_or("请从已安装的 Token BI.app 执行更新。")?;
    let parent = bundle.parent().ok_or("无法定位安装目录。")?;
    // A DMG/read-only install must be copied into a writable directory first.
    tempfile::NamedTempFile::new_in(parent)
        .map_err(|_| "安装目录不可写，请先将 App 移至可写的应用程序目录。")?;
    Ok(())
}

#[tauri::command]
pub(super) fn update_action(
    window: WebviewWindow,
    app: tauri::AppHandle,
    action: String,
    revision: Option<String>,
    approval: Option<String>,
) -> Result<(), String> {
    trusted_window(&window)?;
    let (intent, trigger) = match action.as_str() {
        "check" => (Intent::Check, Trigger::Manual),
        "check_if_stale" => (Intent::Check, Trigger::Stale),
        "download" | "continue_download" => (Intent::Download, Trigger::Manual),
        "install" | "continue_install" => (Intent::Install, Trigger::Manual),
        _ => return Err("未知更新操作。".into()),
    };
    if action.starts_with("continue_") != approval.is_some() {
        return Err("请先确认要继续的更新版本。".into());
    }
    start(
        &app,
        intent,
        trigger,
        revision.as_deref(),
        approval.as_deref(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn candidate(version: &str) -> Candidate<&'static str> {
        Candidate {
            identity: Identity {
                version: Version::parse(version).unwrap(),
                download_url: format!(
                    "https://github.com/gbs00/Token_BI/releases/download/v{version}/app.tar.gz"
                )
                .parse()
                .unwrap(),
                signature: "publisher signature".into(),
            },
            release: "original notes",
        }
    }

    fn installed() -> Version {
        Version::new(1, 2, 1)
    }

    fn begin(inner: &mut Inner<&str>, intent: Intent, now: Now) -> Operation {
        let revision = inner.revision_token();
        inner
            .reserve(intent, Trigger::Manual, Some(&revision), None, now)
            .unwrap()
            .unwrap()
    }

    fn check(
        inner: &mut Inner<&str>,
        result: Result<Option<Candidate<&'static str>>, CheckFailure>,
        now: Now,
    ) {
        let op = begin(inner, Intent::Check, now);
        assert!(!inner.preflight(op, result, &installed(), now));
    }

    fn pending(now: Now, ready: bool) -> Inner<&'static str> {
        let mut inner = Inner::new(now);
        check(&mut inner, Ok(Some(candidate("1.2.9"))), now);
        if ready {
            let identity = inner.candidate.as_ref().unwrap().identity.clone();
            let op = begin(&mut inner, Intent::Download, now);
            assert!(inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), now));
            let package = Package::save(identity.clone(), b"verified bytes").unwrap();
            inner.downloaded(op, identity, Ok(package));
        }
        inner
    }

    fn offline() -> CheckFailure {
        CheckFailure {
            message: "offline".into(),
            temporary: true,
        }
    }

    #[test]
    fn download_preflight_uses_newer_candidate_in_the_same_operation() {
        let now = Now::get();
        for newer in ["1.2.10", "1.3.0"] {
            let mut inner = pending(now, false);
            let op = begin(&mut inner, Intent::Download, now);
            assert!(inner.preparing);
            assert!(inner.preflight(op, Ok(Some(candidate(newer))), &installed(), now));
            assert_eq!(inner.active, Some(op));
            assert!(!inner.preparing);
            assert_eq!(
                inner
                    .candidate
                    .as_ref()
                    .unwrap()
                    .identity
                    .version
                    .to_string(),
                newer
            );

            let old = candidate("1.2.9").identity;
            let package = Package::save(old.clone(), b"old").unwrap();
            inner.downloaded(op, old, Ok(package));
            assert!(!inner.ready());
            assert_eq!(inner.phase(), "download_error");
        }
    }

    #[test]
    fn install_never_transfers_confirmation_to_a_different_package() {
        let now = Now::get();
        let mut url_changed = candidate("1.2.9");
        url_changed
            .identity
            .download_url
            .set_path("/gbs00/Token_BI/releases/download/v1.2.9/other.tar.gz");
        let mut signature_changed = candidate("1.2.9");
        signature_changed.identity.signature = "replacement signature".into();
        for changed in [candidate("1.3.0"), url_changed, signature_changed] {
            let mut inner = pending(now, true);
            let old_revision = inner.revision_token();
            let path = inner.package.as_ref().unwrap().file.path().to_owned();
            let op = begin(&mut inner, Intent::Install, now);
            assert!(!inner.preflight(op, Ok(Some(changed)), &installed(), now));
            assert!(!path.exists());
            assert_eq!(inner.phase(), "available");
            assert!(inner.error.as_ref().unwrap().1.contains("请下载"));
            assert!(inner
                .reserve(
                    Intent::Install,
                    Trigger::Manual,
                    Some(&old_revision),
                    None,
                    now
                )
                .is_err());
        }
    }

    #[test]
    fn already_rendered_install_button_cannot_confirm_another_ready_identity() {
        let now = Now::get();
        let mut inner = pending(now, true);
        let old_revision = inner.revision_token();
        check(&mut inner, Ok(Some(candidate("1.3.0"))), now);
        let op = begin(&mut inner, Intent::Download, now);
        assert!(inner.preflight(op, Ok(Some(candidate("1.3.0"))), &installed(), now));
        let identity = inner.candidate.as_ref().unwrap().identity.clone();
        let package = Package::save(identity.clone(), b"verified newer bytes").unwrap();
        inner.downloaded(op, identity, Ok(package));
        assert!(inner.ready());
        assert!(inner
            .reserve(
                Intent::Install,
                Trigger::Manual,
                Some(&old_revision),
                None,
                now
            )
            .is_err());
    }

    #[test]
    fn temporary_recheck_preserves_candidate_phase_and_can_recover() {
        let now = Now::get();
        let later = Now {
            wall: now.wall + STALE,
            mono: now.mono + STALE,
        };
        for ready in [false, true] {
            let mut inner = pending(now, ready);
            let package = inner.package.clone();
            let revision = inner.revision;
            let phase = if ready { "ready" } else { "available" };
            check(&mut inner, Err(offline()), later);
            assert_eq!(inner.ready(), ready);
            assert_eq!(inner.phase(), phase);
            assert!(inner
                .error
                .as_ref()
                .unwrap()
                .1
                .contains("上次发现版本为 1.2.9"));
            assert_eq!(inner.schedule.last_success_at, Some(now.wall));
            assert_eq!(inner.schedule.last_attempt_at, Some(later.wall));
            assert!(inner.approval.is_none());

            let intent = if ready {
                Intent::Install
            } else {
                Intent::Download
            };
            let retry = begin(&mut inner, intent, later);
            assert!(inner.preflight(retry, Ok(Some(candidate("1.2.9"))), &installed(), later));
            inner.finish(retry);
            let mut same = candidate("1.2.9");
            same.release = "refreshed notes";
            check(&mut inner, Ok(Some(same)), later);
            assert_eq!(inner.phase(), phase);
            assert!(inner.error.is_none());
            if let Some(package) = package {
                assert!(Arc::ptr_eq(inner.package.as_ref().unwrap(), &package));
            }
            assert_eq!(inner.candidate.as_ref().unwrap().release, "refreshed notes");
            assert_eq!(inner.revision, revision);
            assert_eq!(inner.schedule.last_success_at, Some(later.wall));
        }
    }

    #[test]
    fn recheck_without_candidate_or_with_hard_error_reports_check_error() {
        let now = Now::get();
        let mut empty = Inner::new(now);
        check(&mut empty, Err(offline()), now);
        assert_eq!(empty.phase(), "check_error");
        for ready in [false, true] {
            let mut inner = pending(now, ready);
            check(&mut inner, Err(CheckFailure::invalid("invalid URL")), now);
            assert_eq!(inner.phase(), "check_error");
            assert_eq!(inner.ready(), ready);
            assert!(inner.approval.is_none());
        }
    }

    #[test]
    fn silent_check_keeps_confirmation_visible_until_any_new_result() {
        let now = Now::get();
        let later = Now {
            wall: now.wall + STALE,
            mono: now.mono + STALE,
        };
        for intent in [Intent::Download, Intent::Install] {
            for result in [Ok(None), Err(offline()), Ok(Some(candidate("1.2.9")))] {
                let ready = intent == Intent::Install;
                let mut inner = pending(now, ready);
                let op = begin(&mut inner, intent, now);
                assert!(!inner.preflight(op, Err(offline()), &installed(), now));
                let approval = inner.approval.as_ref().unwrap().operation.seq.to_string();
                let revision = inner.revision_token();
                let error = inner.error.clone();
                let check = inner
                    .reserve(Intent::Check, Trigger::Stale, None, None, later)
                    .unwrap()
                    .unwrap();
                assert_eq!(inner.phase(), intent.error_phase());
                assert_eq!(inner.error, error);
                assert_eq!(
                    inner.approval.as_ref().unwrap().operation.seq.to_string(),
                    approval
                );
                let rejection = inner
                    .reserve(
                        intent,
                        Trigger::Manual,
                        Some(&revision),
                        Some(&approval),
                        later,
                    )
                    .unwrap_err();
                assert!(rejection.contains("正在检查"));
                let withdrawn = matches!(&result, Ok(None));
                assert!(!inner.preflight(check, result, &installed(), later));
                assert!(inner.approval.is_none());
                if withdrawn {
                    assert_eq!(inner.phase(), "latest");
                    assert!(inner.error.is_none() && inner.package.is_none());
                } else {
                    assert_eq!(inner.phase(), if ready { "ready" } else { "available" });
                }
                assert!(inner
                    .reserve(
                        intent,
                        Trigger::Manual,
                        Some(&revision),
                        Some(&approval),
                        later
                    )
                    .is_err());
            }
        }
    }

    #[test]
    fn lower_manifest_never_replaces_candidate_and_withdrawal_clears_it() {
        let now = Now::get();
        for intent in [Intent::Check, Intent::Download, Intent::Install] {
            let mut inner = pending(now, intent == Intent::Install);
            let op = begin(&mut inner, intent, now);
            assert!(!inner.preflight(op, Ok(Some(candidate("1.2.8"))), &installed(), now));
            assert_eq!(
                inner.candidate.as_ref().unwrap().identity.version,
                Version::new(1, 2, 9)
            );
            assert_eq!(inner.ready(), intent == Intent::Install);
            assert!(inner.manifest_blocked);
            let op = begin(&mut inner, intent, now);
            assert!(!inner.preflight(op, Ok(None), &installed(), now));
            assert_eq!(inner.phase(), "latest");
            assert!(inner.candidate.is_none() && inner.package.is_none());
        }
    }

    #[test]
    fn offline_choice_requires_same_intent_candidate_and_one_time_token() {
        let now = Now::get();
        for intent in [Intent::Download, Intent::Install] {
            let mut inner = pending(now, intent == Intent::Install);
            let op = begin(&mut inner, intent, now);
            assert!(!inner.preflight(op, Err(offline()), &installed(), now));
            assert_eq!(inner.phase(), intent.error_phase());
            let token = inner.approval.as_ref().unwrap().operation.seq.to_string();
            let revision = inner.revision_token();
            let wrong = if intent == Intent::Install {
                Intent::Download
            } else {
                Intent::Install
            };
            assert!(inner
                .reserve(wrong, Trigger::Manual, Some(&revision), Some(&token), now)
                .is_err());
            assert!(inner
                .reserve(intent, Trigger::Manual, Some(&revision), Some("stale"), now)
                .is_err());
            let resume = inner
                .reserve(intent, Trigger::Manual, Some(&revision), Some(&token), now)
                .unwrap()
                .unwrap();
            assert!(!inner.preparing);
            assert_eq!(resume.intent, intent);
            if intent == Intent::Install {
                assert!(inner.commit_install(resume));
            }
            inner.finish(resume);
            assert!(inner
                .reserve(intent, Trigger::Manual, Some(&revision), Some(&token), now)
                .is_err());

            let op = begin(&mut inner, intent, now);
            assert!(!inner.preflight(op, Err(offline()), &installed(), now));
            let token = op.seq.to_string();
            check(&mut inner, Ok(Some(candidate("1.3.0"))), now);
            assert!(inner
                .reserve(intent, Trigger::Manual, Some(&revision), Some(&token), now)
                .is_err());
        }
    }

    #[test]
    fn hard_manifest_errors_and_signature_rejection_cannot_chain_into_offline_approval() {
        let now = Now::get();
        let mut inner = pending(now, false);
        let rejected_url = CheckFailure::invalid("illegal URL");
        check(&mut inner, Err(rejected_url), now);
        for error in [
            classify_check_error(Error::ReleaseNotFound),
            classify_check_error(serde_json::from_str::<Value>("{").unwrap_err().into()),
            offline(),
            offline(),
        ] {
            let op = begin(&mut inner, Intent::Download, now);
            assert!(!inner.preflight(op, Err(error), &installed(), now));
            assert!(inner.manifest_blocked && inner.approval.is_none());
        }
        let op = begin(&mut inner, Intent::Download, now);
        assert!(inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), now));
        inner.downloaded(
            op,
            candidate("1.2.9").identity,
            Err((SIGNATURE_ERROR.into(), true)),
        );
        check(&mut inner, Ok(Some(candidate("1.2.9"))), now);
        let op = begin(&mut inner, Intent::Download, now);
        assert!(!inner.preflight(op, Err(offline()), &installed(), now));
        assert!(inner.approval.is_none());
    }

    #[test]
    fn stale_check_leaves_ready_actions_visible_and_busy_clicks_get_feedback() {
        let now = Now::get();
        for ready in [false, true] {
            let mut inner = pending(now, ready);
            let revision = inner.revision_token();
            assert_eq!(
                inner
                    .reserve(Intent::Check, Trigger::Stale, None, None, now)
                    .unwrap(),
                None
            );
            let later = Now {
                wall: now.wall + STALE,
                mono: now.mono + STALE,
            };
            let op = inner
                .reserve(Intent::Check, Trigger::Stale, None, None, later)
                .unwrap()
                .unwrap();
            assert_eq!(inner.phase(), if ready { "ready" } else { "available" });
            let intent = if ready {
                Intent::Install
            } else {
                Intent::Download
            };
            let message = inner
                .reserve(intent, Trigger::Manual, Some(&revision), None, later)
                .unwrap_err();
            assert!(message.contains("正在检查"));
            assert_eq!(
                inner
                    .reserve(Intent::Check, Trigger::Scheduled, None, None, later)
                    .unwrap(),
                None
            );
            assert!(!inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), later));
            let user_op = begin(&mut inner, intent, later);
            assert!(inner.preflight(user_op, Ok(Some(candidate("1.2.9"))), &installed(), later));
        }
    }

    #[test]
    fn sequence_blocks_stale_results_and_progress_even_after_cancelled_exit() {
        let now = Now::get();
        let mut inner = pending(now, false);
        let op = begin(&mut inner, Intent::Download, now);
        assert!(inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), now));
        inner.progress(op, 42, Some(100));
        assert_eq!(inner.received, 42);
        assert!(inner.begin_exit(false));
        inner.progress(op, 30, Some(100));
        assert_eq!(inner.received, 42);
        assert!(inner.resume_after_exit().is_none()); // Blocking handoff has no async task.
        assert!(inner
            .reserve(Intent::Check, Trigger::Manual, None, None, now)
            .is_err());
        let identity = candidate("1.2.9").identity;
        let package = Package::save(identity.clone(), b"stale").unwrap();
        let path = package.file.path().to_owned();
        inner.downloaded(op, identity, Ok(package));
        assert!(!inner.ready() && !path.exists());
        let next = begin(&mut inner, Intent::Check, now);
        assert!(next.seq > op.seq);
        assert!(!inner.preflight(op, Ok(None), &installed(), now));
        assert_eq!(inner.active, Some(next));
        assert!(inner.candidate.is_some());
        assert!(inner.begin_exit(false));
        assert!(!inner.preflight(next, Ok(None), &installed(), now));
        assert!(inner.candidate.is_some());
    }

    #[test]
    fn failed_exit_aborts_async_download_before_releasing_slot() {
        tauri::async_runtime::block_on(async {
            let now = Now::get();
            let mut inner = pending(now, false);
            let op = begin(&mut inner, Intent::Download, now);
            assert!(inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), now));
            let temporary = tempfile::NamedTempFile::new().unwrap();
            let path = temporary.path().to_owned();
            inner.async_task = Some(tauri::async_runtime::spawn(async move {
                let _temporary = temporary;
                std::future::pending::<()>().await;
            }));
            assert!(inner.begin_exit(false));
            let (cancelled, task) = inner.resume_after_exit().unwrap();
            assert_eq!(cancelled, op);
            assert!(inner
                .reserve(Intent::Check, Trigger::Manual, None, None, now)
                .is_err());
            assert!(tokio::time::timeout(Duration::from_secs(2), task)
                .await
                .expect("aborted download should stop promptly")
                .is_err());
            assert!(!path.exists());
            inner.finish(cancelled);
            let next = begin(&mut inner, Intent::Check, now);
            assert!(next.seq > op.seq);
            assert!(!inner.preflight(op, Ok(None), &installed(), now));
            assert_eq!(inner.active, Some(next));
        });
    }

    #[test]
    fn quitting_discards_the_downloaded_package() {
        let updates = Updates::default();
        let package = Package::save(candidate("1.2.9").identity, b"verified archive").unwrap();
        let path = package.file.path().to_owned();
        updates.0.lock().unwrap().package = Some(Arc::new(package));
        assert!(updates.begin_exit(false));
        assert!(updates.0.lock().unwrap().resume_after_exit().is_none());
        assert!(path.exists());
        assert!(updates.begin_exit(false));
        updates.discard_package();
        assert!(!path.exists());
        assert!(updates.0.lock().unwrap().package.is_none());
    }

    #[test]
    fn retry_reservation_excludes_install_commit_in_both_orders() {
        let now = Now::get();
        let mut inner = pending(now, true);
        let boot = Mutex::new(json!({"phase": "error"}));
        assert!(inner.reserve_launch(&boot).unwrap());
        assert!(!inner.reserve_launch(&boot).unwrap());
        assert_eq!(boot.lock().unwrap()["phase"], "starting");
        let op = begin(&mut inner, Intent::Install, now);
        assert!(inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), now));
        // Even a ready notification cannot open the gate before the worker exits.
        *boot.lock().unwrap() = json!({"phase": "ready"});
        assert!(!inner.commit_install(op));
        inner.launching = false;
        assert!(inner.reserve_launch(&boot).is_err());
        assert!(inner.commit_install(op));
        assert!(inner.reserve_launch(&boot).is_err());
        assert_eq!(boot.lock().unwrap()["phase"], "ready");
        inner.finish(op);
        assert!(inner.reserve_launch(&boot).unwrap());
        assert_eq!(boot.lock().unwrap()["phase"], "starting");
    }

    #[test]
    fn quit_drains_reserved_launch_and_failed_quit_allows_retry() {
        let updates = Updates::default();
        let boot = Mutex::new(json!({"phase": "idle"}));
        assert!(updates.0.lock().unwrap().reserve_launch(&boot).unwrap());
        let (started, exiting) = std::sync::mpsc::channel();
        std::thread::scope(|scope| {
            let launch = super::super::LaunchGuard(&updates);
            let quit = scope.spawn(|| {
                assert!(updates.begin_exit(false));
                started.send(()).unwrap();
                updates.wait_for_launch_idle();
            });
            exiting.recv_timeout(Duration::from_secs(2)).unwrap();
            assert!(updates.0.lock().unwrap().reserve_launch(&boot).is_err());
            assert!(!quit.is_finished());
            drop(launch);
            quit.join().unwrap();
        });
        let mut inner = updates.0.lock().unwrap();
        assert!(!inner.launching);
        assert!(inner.reserve_launch(&boot).is_err());
        assert!(inner.resume_after_exit().is_none());
        assert!(inner.reserve_launch(&boot).unwrap());
    }

    #[test]
    fn installation_commit_protects_service_pause_and_allows_restart() {
        let now = Now::get();
        let mut inner = pending(now, true);
        let op = begin(&mut inner, Intent::Install, now);
        assert!(!inner.commit_install(op));
        assert!(inner.preflight(op, Ok(Some(candidate("1.2.9"))), &installed(), now));
        assert!(inner.commit_install(op));
        assert!(!inner.begin_exit(false));
        assert!(inner.current(op));
        assert!(inner.begin_exit(true));
        assert!(!inner.current(op));
    }

    #[test]
    fn schedule_counts_sleep_and_monotonic_time_after_wall_clock_rollback() {
        let now = Now::get();
        let mut schedule = Schedule::new(now);
        schedule.attempted(now);
        schedule.succeeded(now);
        let asleep = Now {
            wall: now.wall + INTERVAL,
            mono: now.mono + Duration::from_secs(10),
        };
        schedule.observe(asleep);
        assert!(schedule.due(Trigger::Scheduled));
        schedule.attempted(asleep);
        schedule.succeeded(asleep);
        let rollback = Now {
            wall: now.wall - INTERVAL,
            mono: asleep.mono + STALE,
        };
        schedule.observe(rollback);
        assert!(!schedule.due(Trigger::Scheduled));
        assert!(schedule.due(Trigger::Stale));
        let elapsed = Now {
            wall: rollback.wall + INTERVAL - STALE,
            mono: rollback.mono,
        };
        schedule.observe(elapsed);
        assert!(schedule.due(Trigger::Scheduled));
    }

    #[test]
    fn schedule_separates_attempt_success_and_bounded_retry() {
        let now = Now::get();
        let mut schedule = Schedule::new(now);
        schedule.succeeded(now);
        for seconds in [60, 120, 240, 480, 960, 1920, 3600, 3600] {
            schedule.attempted(schedule.observed);
            schedule.failed(schedule.observed);
            let delay = Duration::from_secs(seconds);
            assert_eq!(schedule.retry_at, Some(schedule.elapsed + delay));
            assert_eq!(schedule.last_success_at, Some(now.wall));
            assert!(!schedule.due(Trigger::Scheduled) && !schedule.due(Trigger::Stale));
            assert!(schedule.due(Trigger::Manual));
            let retry = Now {
                wall: schedule.observed.wall + delay,
                mono: schedule.observed.mono,
            };
            schedule.observe(Now {
                wall: retry.wall - Duration::from_secs(1),
                ..retry
            });
            assert!(!schedule.due(Trigger::Scheduled));
            schedule.observe(retry);
            assert!(schedule.due(Trigger::Scheduled));
            assert_eq!(schedule.due(Trigger::Stale), delay >= STALE);
        }
        schedule.succeeded(schedule.observed);
        assert_eq!(schedule.failures, 0);
        assert!(schedule.retry_at.is_none());
        assert!(!schedule.due(Trigger::Scheduled));
    }

    #[test]
    fn official_addresses_and_signature_envelopes_are_checked() {
        for url in [
            "http://github.com/gbs00/Token_BI/releases/download/v1/app.tar.gz",
            "https://github.com/other/repo/releases/download/v1/app.tar.gz",
            "https://github.com.evil.test/gbs00/Token_BI/releases/download/v1/app.tar.gz",
            "https://user@github.com/gbs00/Token_BI/releases/download/v1/app.tar.gz",
            "https://github.com:8443/gbs00/Token_BI/releases/download/v1/app.tar.gz",
            "https://github.com/gbs00/Token_BI/releases/download/v1/%2fasset",
            "https://github.com/gbs00/Token_BI/releases/download/v1/asset?other=1",
        ] {
            assert!(!allowed_download(&url.parse().unwrap()), "{url}");
        }
        assert!(allowed_download(&candidate("1.2.9").identity.download_url));
        assert!(allowed_redirect(
            &"https://release-assets.githubusercontent.com/path?token=x"
                .parse()
                .unwrap()
        ));
        assert!(!allowed_redirect(
            &"https://github.com/other/repo/releases/download/v1/app"
                .parse()
                .unwrap()
        ));

        let mut key = [0u8; 42];
        key[..2].copy_from_slice(b"Ed");
        let key = STANDARD.encode(format!(
            "untrusted comment: test key\n{}",
            STANDARD.encode(key)
        ));
        let mut signature = [0u8; 74];
        signature[..2].copy_from_slice(b"ED");
        let envelope = |sig: &[u8]| {
            STANDARD.encode(format!(
                "untrusted comment: test\n{}\ntrusted comment: test\n{}",
                STANDARD.encode(sig),
                STANDARD.encode([0u8; 64])
            ))
        };
        assert!(valid_signature(&envelope(&signature), &key));
        signature[2] = 1;
        assert!(!valid_signature(&envelope(&signature), &key));
        assert!(!valid_signature("broken", &key));
    }

    #[test]
    fn package_read_rejects_wrong_identity_and_tampering() {
        let identity = candidate("1.2.9").identity;
        let package = Package::save(identity.clone(), b"verified archive").unwrap();
        assert_eq!(
            package.read_verified(&identity).unwrap(),
            b"verified archive"
        );
        assert!(package.read_verified(&candidate("1.3.0").identity).is_err());
        std::fs::write(package.file.path(), b"changed").unwrap();
        assert!(package.read_verified(&identity).is_err());
    }
}
