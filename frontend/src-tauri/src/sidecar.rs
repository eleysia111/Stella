//! 本地后端 sidecar 的托管（docs/BACKEND-N7-SIDECAR-CONTRACT.md §2、§3、§6）。
//!
//! - 启动：`stella-backend.exe --data-dir <app_data_dir>/stella`，console 程序，隐藏窗口，放进 Job Object。
//! - 密钥：每次启动在内存里生成 48 个随机字节（base64url，64 字符），只经 stdin 的 init 帧交给 sidecar；
//!   不进日志、命令行、环境变量；WebView 只能通过 `backend_connection` 命令拿到。
//! - 就绪：只认 stdout 的 ready 帧，不猜端口、不探 `/healthz`。
//! - 失败：error 帧、EOF、非 0 退出、协议帧非法、宿主超时，都落到 `Failed { code, message }`。
//! - 关闭：shutdown 帧 + 关闭 stdin，最多等 15 秒，超时结束整棵进程树。
//! - 重启：先完整关闭旧进程（进程退出即释放数据目录锁），再换新密钥启动。

use std::io::{BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Map, Value};
use tauri::{AppHandle, Emitter};

use crate::win::{self, ProcessTree};

/// 契约 §2：单帧最多 8192 bytes（含换行）
const MAX_FRAME_BYTES: usize = 8192;
/// 契约 §6：宿主等待退出最多 15 秒
const SHUTDOWN_GRACE: Duration = Duration::from_secs(15);
/// 宿主侧兜底：init 15 秒 + 启动 60 秒之外再留 15 秒余量。sidecar 正常会先给出 INIT_TIMEOUT / STARTUP_TIMEOUT。
const READY_DEADLINE: Duration = Duration::from_secs(90);
/// stdout 到 EOF 后等进程退出码的时间
const EXIT_CODE_WAIT: Duration = Duration::from_secs(5);

pub const STATUS_EVENT: &str = "backend://status";

/// 推给 WebView 的状态，不含密钥。
#[derive(Clone, Debug, Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum Status {
  Starting { generation: u64 },
  Ready { generation: u64, base_url: String, api_prefix: String, scope_id: String },
  Failed { generation: u64, code: String, message: String },
  Stopped { generation: u64 },
}

impl Status {
  fn generation(&self) -> u64 {
    match self {
      Status::Starting { generation }
      | Status::Ready { generation, .. }
      | Status::Failed { generation, .. }
      | Status::Stopped { generation } => *generation,
    }
  }
}

/// `backend_connection` 的返回：ready 之后才有，含本次启动的密钥。
#[derive(Clone, Debug, Serialize)]
pub struct Connection {
  pub generation: u64,
  pub base_url: String,
  pub api_prefix: String,
  pub scope_id: String,
  pub api_key: String,
  /// 契约 ready 帧的 capabilities.channels：桌面版不接聊天渠道（微信）时为 false，前端据此解释联系人为什么是空的
  pub channels: bool,
}

#[derive(Clone, Debug, Serialize)]
pub struct Failure {
  pub code: String,
  pub message: String,
}

struct Shared {
  status: Status,
  /// 只在 Ready 时有值
  connection: Option<Connection>,
  /// 正在由宿主主动关闭的那一代：它的 EOF / 退出不算故障
  stopping: Option<u64>,
}

struct Running {
  generation: u64,
  child: Child,
  stdin: Option<ChildStdin>,
  tree: ProcessTree,
}

pub struct Supervisor {
  app: AppHandle,
  exe: PathBuf,
  data_dir: PathBuf,
  shared: Mutex<Shared>,
  changed: Condvar,
  running: Mutex<Option<Running>>,
  /// 串行化 start / shutdown / restart，避免两次重启交错
  lifecycle: Mutex<u64>,
}

impl Supervisor {
  pub fn new(app: AppHandle, exe: PathBuf, data_dir: PathBuf) -> Arc<Self> {
    Arc::new(Self {
      app,
      exe,
      data_dir,
      shared: Mutex::new(Shared { status: Status::Stopped { generation: 0 }, connection: None, stopping: None }),
      changed: Condvar::new(),
      running: Mutex::new(None),
      lifecycle: Mutex::new(0),
    })
  }

  pub fn status(&self) -> Status {
    self.shared.lock().unwrap().status.clone()
  }

  pub fn data_dir(&self) -> &std::path::Path {
    &self.data_dir
  }

  /// 等到本代不再是 Starting：Ready 返回连接信息，其余返回失败。
  pub fn wait_connection(&self, timeout: Duration) -> Result<Connection, Failure> {
    let deadline = Instant::now() + timeout;
    let mut shared = self.shared.lock().unwrap();
    loop {
      match &shared.status {
        Status::Ready { .. } => {
          if let Some(connection) = &shared.connection {
            return Ok(connection.clone());
          }
        }
        Status::Failed { code, message, .. } => {
          return Err(Failure { code: code.clone(), message: message.clone() });
        }
        Status::Stopped { .. } => {
          return Err(Failure { code: "HOST_BACKEND_STOPPED".into(), message: "本地服务已停止".into() });
        }
        Status::Starting { .. } => {}
      }
      let now = Instant::now();
      if now >= deadline {
        return Err(Failure { code: "HOST_READY_TIMEOUT".into(), message: "等待本地服务就绪超时".into() });
      }
      shared = self.changed.wait_timeout(shared, deadline - now).unwrap().0;
    }
  }

  /// 启动新的一代。调用方需保证旧进程已关闭（`restart` 会先关）。
  pub fn start(self: &Arc<Self>) {
    let mut lifecycle = self.lifecycle.lock().unwrap();
    self.start_locked(&mut lifecycle);
  }

  /// 先完整关闭旧进程（等它退出、释放数据目录锁），再换新密钥启动。
  pub fn restart(self: &Arc<Self>) {
    let mut lifecycle = self.lifecycle.lock().unwrap();
    self.shutdown_locked();
    self.start_locked(&mut lifecycle);
  }

  /// 退出：shutdown 帧 + 关闭 stdin，最多等 15 秒，超时结束整棵进程树。
  pub fn shutdown(&self) {
    let _lifecycle = self.lifecycle.lock().unwrap();
    self.shutdown_locked();
  }

  fn start_locked(self: &Arc<Self>, lifecycle: &mut u64) {
    *lifecycle += 1;
    let generation = *lifecycle;
    self.set_status(generation, Status::Starting { generation }, None);

    let api_key = match generate_key() {
      Ok(key) => key,
      Err(_) => return self.fail(generation, "HOST_KEY_FAILED", "无法生成本次启动的密钥"),
    };
    if let Err(_) = std::fs::create_dir_all(&self.data_dir) {
      return self.fail(generation, "HOST_DATA_DIR_FAILED", "无法创建本地数据目录");
    }

    let mut command = Command::new(&self.exe);
    command
      .arg("--data-dir")
      .arg(&self.data_dir)
      .stdin(Stdio::piped())
      .stdout(Stdio::piped())
      // 契约：stderr 本版静默；不接管道，避免缓冲区写满反压
      .stderr(Stdio::null());
    {
      use std::os::windows::process::CommandExt;
      command.creation_flags(win::CREATE_NO_WINDOW | win::CREATE_SUSPENDED);
    }
    let mut child = match command.spawn() {
      Ok(child) => child,
      Err(error) => {
        log::error!("sidecar spawn failed: {}", error.kind());
        return self.fail(generation, "HOST_SPAWN_FAILED", "无法启动本地服务程序");
      }
    };
    let tree = match ProcessTree::adopt_suspended(&mut child) {
      Ok(tree) => tree,
      Err(error) => {
        log::error!("sidecar job object failed: {}", error.kind());
        return self.fail(generation, "HOST_SPAWN_FAILED", "无法托管本地服务进程");
      }
    };

    let stdout = child.stdout.take().expect("stdout is piped");
    let mut stdin = child.stdin.take().expect("stdin is piped");
    let init = serde_json::json!({ "type": "init", "protocol": 1, "api_key": api_key });
    let wrote = writeln!(stdin, "{init}").and_then(|_| stdin.flush());

    *self.running.lock().unwrap() = Some(Running { generation, child, stdin: Some(stdin), tree });

    // 先挂读线程：init 写失败时 sidecar 往往已经输出了 error 帧或退出，交给读线程判定
    let this = Arc::clone(self);
    thread::spawn(move || this.read_frames(generation, stdout, api_key));
    let this = Arc::clone(self);
    thread::spawn(move || this.ready_watchdog(generation));

    if wrote.is_err() {
      log::warn!("sidecar init frame write failed");
    }
  }

  fn shutdown_locked(&self) {
    let Some(mut running) = self.running.lock().unwrap().take() else { return };
    let generation = running.generation;
    self.shared.lock().unwrap().stopping = Some(generation);

    if let Some(mut stdin) = running.stdin.take() {
      let _ = writeln!(stdin, "{}", serde_json::json!({ "type": "shutdown", "protocol": 1 }));
      let _ = stdin.flush();
      // drop 即关闭 stdin，sidecar 收到 EOF 与 shutdown 等价
    }

    let deadline = Instant::now() + SHUTDOWN_GRACE;
    let exited = loop {
      match running.child.try_wait() {
        Ok(Some(_)) => break true,
        Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(100)),
        _ => break false,
      }
    };
    if !exited {
      log::warn!("sidecar did not exit within {}s, terminating process tree", SHUTDOWN_GRACE.as_secs());
      running.tree.terminate();
      let _ = running.child.wait();
    }
    // drop(running.tree) 关闭 Job 句柄：bootloader 退出后若 runtime 仍在，也一并结束
    drop(running);

    let mut shared = self.shared.lock().unwrap();
    if shared.status.generation() == generation && !matches!(shared.status, Status::Failed { .. }) {
      shared.status = Status::Stopped { generation };
      shared.connection = None;
      let status = shared.status.clone();
      drop(shared);
      self.publish(status);
    }
  }

  fn read_frames(self: Arc<Self>, generation: u64, stdout: ChildStdout, api_key: String) {
    let mut reader = BufReader::new(stdout);
    loop {
      match read_frame(&mut reader) {
        Ok(Some(line)) => match parse_frame(&line) {
          Ok(Frame::Ready { base_url, api_prefix, scope_id, channels }) => {
            let connection = Connection {
              generation,
              base_url: base_url.clone(),
              api_prefix: api_prefix.clone(),
              scope_id: scope_id.clone(),
              api_key: api_key.clone(),
              channels,
            };
            self.set_status_if_starting(
              generation,
              Status::Ready { generation, base_url, api_prefix, scope_id },
              Some(connection),
            );
          }
          Ok(Frame::Error { code, message }) => self.fail(generation, &code, &message),
          Ok(Frame::Stopped) => {}
          Err(reason) => {
            log::error!("sidecar protocol violation: {reason}");
            self.fail(generation, "HOST_PROTOCOL_INVALID", "本地服务输出了无法识别的协议数据");
            self.kill_generation(generation);
            return;
          }
        },
        Ok(None) => break,
        Err(_) => {
          log::error!("sidecar stdout frame too large or unreadable");
          self.fail(generation, "HOST_PROTOCOL_INVALID", "本地服务输出了无法识别的协议数据");
          self.kill_generation(generation);
          return;
        }
      }
    }
    self.on_eof(generation);
  }

  /// stdout 结束：宿主主动关闭的不算故障；否则按退出码给出失败（已有 error 帧的保留原码）。
  fn on_eof(&self, generation: u64) {
    if self.shared.lock().unwrap().stopping == Some(generation) {
      return;
    }
    let deadline = Instant::now() + EXIT_CODE_WAIT;
    let exit_code = loop {
      let mut running = self.running.lock().unwrap();
      let Some(current) = running.as_mut().filter(|r| r.generation == generation) else { break None };
      match current.child.try_wait() {
        Ok(Some(status)) => break status.code(),
        Ok(None) if Instant::now() < deadline => {}
        _ => break None,
      }
      drop(running);
      thread::sleep(Duration::from_millis(100));
    };
    let message = match exit_code {
      Some(code) => format!("本地服务意外退出（退出码 {code}）"),
      None => "本地服务意外断开".to_string(),
    };
    self.fail(generation, "HOST_SIDECAR_EXITED", &message);
    self.kill_generation(generation);
  }

  fn ready_watchdog(self: Arc<Self>, generation: u64) {
    let deadline = Instant::now() + READY_DEADLINE;
    let mut shared = self.shared.lock().unwrap();
    loop {
      if shared.status.generation() != generation || !matches!(shared.status, Status::Starting { .. }) {
        return;
      }
      let now = Instant::now();
      if now >= deadline {
        break;
      }
      shared = self.changed.wait_timeout(shared, deadline - now).unwrap().0;
    }
    drop(shared);
    self.fail(generation, "HOST_READY_TIMEOUT", "等待本地服务就绪超时");
    self.kill_generation(generation);
  }

  /// 失败的一代：结束整棵树，释放数据目录锁，等待用户重试。
  fn kill_generation(&self, generation: u64) {
    let taken = {
      let mut running = self.running.lock().unwrap();
      if running.as_ref().map(|r| r.generation) == Some(generation) { running.take() } else { None }
    };
    if let Some(mut running) = taken {
      running.stdin.take();
      running.tree.terminate();
      let _ = running.child.wait();
    }
  }

  fn fail(&self, generation: u64, code: &str, message: &str) {
    let mut shared = self.shared.lock().unwrap();
    // 只记录第一个失败：后续的 EOF / 退出不覆盖已经确定的原始失败码（契约 §3）
    if shared.status.generation() != generation || matches!(shared.status, Status::Failed { .. }) {
      return;
    }
    if shared.stopping == Some(generation) {
      return;
    }
    shared.status = Status::Failed { generation, code: code.to_string(), message: message.to_string() };
    shared.connection = None;
    let status = shared.status.clone();
    drop(shared);
    self.changed.notify_all();
    self.publish(status);
  }

  fn set_status(&self, generation: u64, status: Status, connection: Option<Connection>) {
    let mut shared = self.shared.lock().unwrap();
    shared.status = status.clone();
    shared.connection = connection;
    if shared.stopping.is_some_and(|stopping| stopping < generation) {
      shared.stopping = None;
    }
    drop(shared);
    self.changed.notify_all();
    self.publish(status);
  }

  fn set_status_if_starting(&self, generation: u64, status: Status, connection: Option<Connection>) {
    let mut shared = self.shared.lock().unwrap();
    if shared.status.generation() != generation || !matches!(shared.status, Status::Starting { .. }) {
      return;
    }
    shared.status = status.clone();
    shared.connection = connection;
    drop(shared);
    self.changed.notify_all();
    self.publish(status);
  }

  fn publish(&self, status: Status) {
    // 状态不含密钥，可以广播给 WebView
    let _ = self.app.emit(STATUS_EVENT, status);
  }
}

enum Frame {
  Ready { base_url: String, api_prefix: String, scope_id: String, channels: bool },
  Error { code: String, message: String },
  Stopped,
}

/// 读一行；超过 8192 bytes（含换行）或没有换行就结束的半帧视为协议错误。
fn read_frame(reader: &mut BufReader<ChildStdout>) -> std::io::Result<Option<String>> {
  let mut buffer = Vec::new();
  let read = reader.by_ref().take(MAX_FRAME_BYTES as u64).read_until(b'\n', &mut buffer)?;
  if read == 0 {
    return Ok(None);
  }
  if buffer.last() != Some(&b'\n') {
    return Err(std::io::Error::new(std::io::ErrorKind::InvalidData, "frame too large or truncated"));
  }
  buffer.pop();
  String::from_utf8(buffer).map(Some).map_err(|_| std::io::Error::new(std::io::ErrorKind::InvalidData, "invalid utf-8"))
}

fn parse_frame(line: &str) -> Result<Frame, &'static str> {
  let value: Value = serde_json::from_str(line).map_err(|_| "not json")?;
  let object = value.as_object().ok_or("not an object")?;
  if object.get("protocol").and_then(Value::as_i64) != Some(1) || !object["protocol"].is_i64() {
    return Err("protocol is not integer 1");
  }
  match object.get("type").and_then(Value::as_str) {
    Some("ready") => parse_ready(object),
    Some("error") => {
      let error = object.get("error").and_then(Value::as_object).ok_or("error without object")?;
      let code = error.get("code").and_then(Value::as_str).ok_or("error without code")?;
      let message = error.get("message").and_then(Value::as_str).ok_or("error without message")?;
      if !is_error_code(code) {
        return Err("error code is not an upper snake case identifier");
      }
      Ok(Frame::Error { code: code.to_string(), message: message.to_string() })
    }
    Some("stopped") => Ok(Frame::Stopped),
    _ => Err("unknown frame type"),
  }
}

fn parse_ready(object: &Map<String, Value>) -> Result<Frame, &'static str> {
  let base_url = object.get("base_url").and_then(Value::as_str).ok_or("ready without base_url")?;
  let api_prefix = object.get("api_prefix").and_then(Value::as_str).ok_or("ready without api_prefix")?;
  let capabilities = object.get("capabilities").and_then(Value::as_object).ok_or("ready without capabilities")?;
  let scope_id = capabilities.get("scope_id").and_then(Value::as_str).ok_or("ready without scope_id")?;
  // 只接受本机 loopback 的 origin（契约：只绑定 127.0.0.1:0）。WebView 的 CSP 也只放行这里。
  let port = base_url.strip_prefix("http://127.0.0.1:").ok_or("base_url is not a loopback origin")?;
  if port.is_empty() || port.parse::<u16>().map_or(true, |p| p == 0) {
    return Err("base_url port is invalid");
  }
  if api_prefix != "/api/v1" {
    return Err("unexpected api_prefix");
  }
  if scope_id.is_empty() || scope_id.len() > 128 {
    return Err("scope_id is invalid");
  }
  // 没给 channels 时不替后端断言「没有渠道」，按有渠道处理，界面只显示通用的空状态
  let channels = capabilities.get("channels").and_then(Value::as_bool).unwrap_or(true);
  Ok(Frame::Ready { base_url: base_url.to_string(), api_prefix: api_prefix.to_string(), scope_id: scope_id.to_string(), channels })
}

fn is_error_code(code: &str) -> bool {
  !code.is_empty() && code.len() <= 64 && code.bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
}

/// 48 个随机字节的 base64url（无填充），64 个可打印 ASCII 字符，满足契约 32–4096。
fn generate_key() -> std::io::Result<String> {
  let mut bytes = [0u8; 48];
  win::random_bytes(&mut bytes)?;
  Ok(base64url(&bytes))
}

fn base64url(bytes: &[u8]) -> String {
  const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
  for chunk in bytes.chunks(3) {
    let n = (chunk[0] as u32) << 16 | (*chunk.get(1).unwrap_or(&0) as u32) << 8 | *chunk.get(2).unwrap_or(&0) as u32;
    let symbols = chunk.len() + 1;
    for i in 0..symbols {
      out.push(ALPHABET[(n >> (18 - 6 * i) & 0x3f) as usize] as char);
    }
  }
  out
}

#[cfg(test)]
mod tests {
  use super::*;

  #[test]
  fn base64url_matches_rfc4648_vectors() {
    assert_eq!(base64url(b""), "");
    assert_eq!(base64url(b"f"), "Zg");
    assert_eq!(base64url(b"fo"), "Zm8");
    assert_eq!(base64url(b"foo"), "Zm9v");
    assert_eq!(base64url(b"foobar"), "Zm9vYmFy");
    assert_eq!(base64url(&[0xfb, 0xff]), "-_8");
  }

  #[test]
  fn key_is_64_printable_chars() {
    let key = generate_key().unwrap();
    assert_eq!(key.len(), 64);
    assert!(key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_'));
    assert_ne!(key, generate_key().unwrap());
  }

  #[test]
  fn ready_frame_from_contract_is_accepted() {
    let line = r#"{"type":"ready","protocol":1,"pid":12345,"base_url":"http://127.0.0.1:49152","api_prefix":"/api/v1","capabilities":{"mode":"desktop-local","scope_id":"desktop","management":true,"channels":false,"background_model_tasks":false}}"#;
    match parse_frame(line) {
      Ok(Frame::Ready { base_url, api_prefix, scope_id, channels }) => {
        assert_eq!(base_url, "http://127.0.0.1:49152");
        assert_eq!(api_prefix, "/api/v1");
        assert_eq!(scope_id, "desktop");
        assert!(!channels);
      }
      _ => panic!("contract ready frame rejected"),
    }
  }

  #[test]
  fn non_loopback_or_bad_protocol_is_rejected() {
    let remote = r#"{"type":"ready","protocol":1,"pid":1,"base_url":"http://10.0.0.2:8000","api_prefix":"/api/v1","capabilities":{"scope_id":"desktop"}}"#;
    assert!(parse_frame(remote).is_err());
    let bool_protocol = r#"{"type":"stopped","protocol":true,"reason":"host_shutdown"}"#;
    assert!(parse_frame(bool_protocol).is_err());
    let float_protocol = r#"{"type":"stopped","protocol":1.0,"reason":"host_shutdown"}"#;
    assert!(parse_frame(float_protocol).is_err());
  }

  #[test]
  fn every_contract_error_fixture_parses() {
    let fixtures = include_str!("../tests/sidecar-error-fixtures.jsonl");
    let mut count = 0;
    for line in fixtures.lines().filter(|l| !l.trim().is_empty()) {
      match parse_frame(line) {
        Ok(Frame::Error { code, message }) => {
          assert!(is_error_code(&code));
          assert!(!message.is_empty());
          count += 1;
        }
        _ => panic!("fixture rejected: {line}"),
      }
    }
    assert_eq!(count, 17);
  }
}
