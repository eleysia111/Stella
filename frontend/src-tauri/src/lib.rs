mod sidecar;
mod win;

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::Serialize;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, WindowEvent};

use sidecar::{Connection, Failure, Status, Supervisor};

/// externalBin `binaries/stella-backend` 构建后去掉 target triple，放在主程序同目录（tauri-build copy_binaries）
const SIDECAR_FILE: &str = "stella-backend.exe";
/// 与后端 MAX_ROLE_ZIP_BYTES 一致：超过的文件宿主不读进内存
const MAX_ROLE_PACKAGE_BYTES: u64 = 10 * 1024 * 1024;
const ROLE_PACKAGE_EVENT: &str = "stella://role-package";
const MAIN_WINDOW: &str = "main";

/// 从命令行（文件关联双击、单实例转交）收到、还没被前端取走的角色包
#[derive(Default)]
struct PendingPackages {
  next_id: u32,
  items: Vec<(u32, PathBuf)>,
}

#[derive(Clone, Serialize)]
struct PendingPackage {
  id: u32,
  file_name: String,
}

struct AppState {
  supervisor: Arc<Supervisor>,
  packages: Mutex<PendingPackages>,
}

/// 等本地服务就绪后返回 origin、前缀、scope 与本次密钥；失败返回稳定错误码。
#[tauri::command]
async fn backend_connection(state: tauri::State<'_, AppState>) -> Result<Connection, Failure> {
  let supervisor = Arc::clone(&state.supervisor);
  tauri::async_runtime::spawn_blocking(move || supervisor.wait_connection(Duration::from_secs(120)))
    .await
    .map_err(|_| Failure { code: "HOST_INTERNAL".into(), message: "宿主内部错误".into() })?
}

#[tauri::command]
fn backend_status(state: tauri::State<'_, AppState>) -> Status {
  state.supervisor.status()
}

/// 启动失败页提示用户检查的数据目录（只读展示，前端不能改它）
#[tauri::command]
fn data_dir_path(state: tauri::State<'_, AppState>) -> String {
  state.supervisor.data_dir().display().to_string()
}

/// 用户在启动失败页点「重试」：关掉旧进程（等锁释放）后换新密钥重启
#[tauri::command]
async fn restart_backend(state: tauri::State<'_, AppState>) -> Result<(), ()> {
  let supervisor = Arc::clone(&state.supervisor);
  tauri::async_runtime::spawn_blocking(move || supervisor.restart()).await.map_err(|_| ())
}

#[tauri::command]
fn pending_role_packages(state: tauri::State<'_, AppState>) -> Vec<PendingPackage> {
  let packages = state.packages.lock().unwrap();
  packages
    .items
    .iter()
    .map(|(id, path)| PendingPackage { id: *id, file_name: file_name_of(path) })
    .collect()
}

/// 读出一个待导入的角色包并移出队列。只读宿主从命令行收到的路径，前端不能指定任意文件。
#[tauri::command]
fn take_role_package(id: u32, state: tauri::State<'_, AppState>) -> Result<tauri::ipc::Response, String> {
  let path = {
    let mut packages = state.packages.lock().unwrap();
    let index = packages.items.iter().position(|(item, _)| *item == id).ok_or("这个文件已经处理过了")?;
    packages.items.remove(index).1
  };
  let size = std::fs::metadata(&path).map_err(|_| "读不到这个文件，它可能已被移动或删除".to_string())?.len();
  if size > MAX_ROLE_PACKAGE_BYTES {
    return Err("角色包超过 10 MB，无法导入".into());
  }
  let bytes = std::fs::read(&path).map_err(|_| "读不到这个文件，它可能已被移动或删除".to_string())?;
  Ok(tauri::ipc::Response::new(bytes))
}

#[tauri::command]
fn discard_role_package(id: u32, state: tauri::State<'_, AppState>) {
  state.packages.lock().unwrap().items.retain(|(item, _)| *item != id);
}

fn file_name_of(path: &Path) -> String {
  path.file_name().map(|name| name.to_string_lossy().into_owned()).unwrap_or_else(|| "role.sor".into())
}

fn is_role_package_ext(ext: &std::ffi::OsStr) -> bool {
  ext.eq_ignore_ascii_case("sor") || ext.eq_ignore_ascii_case("stella")
}

/// 命令行参数里的角色包（跳过程序本身）。文件关联只注册 .sor（F-V8）；
/// 旧的 .stella 用「打开方式」或拖到程序上时仍然接受，导入接口两种都认（V1-B3）
fn role_packages_in(args: &[String]) -> Vec<PathBuf> {
  args
    .iter()
    .skip(1)
    .map(PathBuf::from)
    .filter(|path| path.extension().is_some_and(is_role_package_ext) && path.is_file())
    .collect()
}

fn queue_role_packages(app: &AppHandle, paths: Vec<PathBuf>) {
  if paths.is_empty() {
    return;
  }
  let state = app.state::<AppState>();
  {
    let mut packages = state.packages.lock().unwrap();
    for path in paths {
      packages.next_id += 1;
      let id = packages.next_id;
      packages.items.push((id, path));
    }
  }
  let _ = app.emit(ROLE_PACKAGE_EVENT, ());
}

fn show_main_window(app: &AppHandle) {
  if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
    let _ = window.unminimize();
    let _ = window.show();
    let _ = window.set_focus();
  }
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
  let show = MenuItem::with_id(app, "show", "显示 Stella", true, None::<&str>)?;
  let quit = MenuItem::with_id(app, "quit", "退出 Stella", true, None::<&str>)?;
  let menu = Menu::with_items(app, &[&show, &quit])?;
  let mut builder = TrayIconBuilder::with_id("main")
    .tooltip("Stella")
    .menu(&menu)
    .show_menu_on_left_click(false)
    .on_menu_event(|app, event| match event.id.as_ref() {
      "show" => show_main_window(app),
      "quit" => app.exit(0),
      _ => {}
    })
    .on_tray_icon_event(|tray, event| {
      if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
        show_main_window(tray.app_handle());
      }
    });
  if let Some(icon) = app.default_window_icon() {
    builder = builder.icon(icon.clone());
  }
  builder.build(app)?;
  Ok(())
}

fn sidecar_path() -> std::io::Result<PathBuf> {
  let exe = std::env::current_exe()?;
  let dir = exe.parent().ok_or_else(|| std::io::Error::other("executable has no parent directory"))?;
  Ok(dir.join(SIDECAR_FILE))
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
  let app = tauri::Builder::default()
    // 单实例必须第一个注册（插件 README）：第二次启动（含双击 .sor）把参数交给已打开的窗口后退出
    .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
      show_main_window(app);
      queue_role_packages(app, role_packages_in(&argv));
    }))
    // 导入已有数据时选源目录；权限只开 dialog:allow-open（capabilities/default.json）
    .plugin(tauri_plugin_dialog::init())
    // 微信发送暂停时推送桌面通知（G27 / K29）；权限只开发通知和查询、申请授权（capabilities/default.json）
    .plugin(tauri_plugin_notification::init())
    .invoke_handler(tauri::generate_handler![
      backend_connection,
      backend_status,
      data_dir_path,
      restart_backend,
      pending_role_packages,
      take_role_package,
      discard_role_package
    ])
    .setup(|app| {
      if cfg!(debug_assertions) {
        app.handle().plugin(tauri_plugin_log::Builder::default().level(log::LevelFilter::Info).build())?;
      }

      let data_dir = app.path().app_data_dir()?.join("stella");
      let supervisor = Supervisor::new(app.handle().clone(), sidecar_path()?, data_dir);
      app.manage(AppState { supervisor: Arc::clone(&supervisor), packages: Mutex::new(PendingPackages::default()) });
      supervisor.start();

      // 首次启动就是双击 .sor 打开的：先排队，前端就绪后来取
      let args: Vec<String> = std::env::args().collect();
      queue_role_packages(app.handle(), role_packages_in(&args));

      build_tray(app.handle())?;
      Ok(())
    })
    .on_window_event(|window, event| {
      // 关闭窗口 = 隐藏到托盘，后台服务继续运行；从托盘菜单「退出 Stella」才真正退出
      if let WindowEvent::CloseRequested { api, .. } = event {
        if window.label() == MAIN_WINDOW {
          api.prevent_close();
          let _ = window.hide();
        }
      }
    })
    .build(tauri::generate_context!())
    .expect("error while building tauri application");

  app.run(|app, event| {
    if let RunEvent::Exit = event {
      // shutdown 帧 + 关闭 stdin，最多 15 秒，超时结束整棵进程树
      app.state::<AppState>().supervisor.shutdown();
    }
  });
}
