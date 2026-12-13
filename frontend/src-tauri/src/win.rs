//! Windows 系统调用：进程树托管与安全随机数。
//!
//! 直接声明需要的几个 Win32 / NT 函数，不为此引入 `windows-sys`（新增依赖需用户批准）。
//!
//! 进程树：sidecar 是 PyInstaller onefile，启动后 bootloader 还会再起一个 Python runtime 子进程。
//! 契约要求宿主能结束整棵树，宿主崩溃时也不能留下进程。做法是：
//! 1. 以 `CREATE_SUSPENDED` 启动，在任何代码运行之前把进程放进一个 Job Object，再恢复运行；
//!    之后它创建的子进程自动属于同一个 Job，不存在「先起子进程、后进 Job」的竞态。
//! 2. Job 设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，句柄只有宿主持有、不可继承。
//!    宿主正常退出、崩溃或被强制结束，系统关闭句柄时整棵树都会被结束。
//! 3. 关闭超时时用 `TerminateJobObject` 结束整棵树，而不是只结束 ready 帧里的 pid。

use std::ffi::c_void;
use std::io;
use std::os::windows::io::AsRawHandle;
use std::process::Child;

type Handle = *mut c_void;

const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: i32 = 9;
const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x2000;
const BCRYPT_USE_SYSTEM_PREFERRED_RNG: u32 = 0x0000_0002;

pub const CREATE_SUSPENDED: u32 = 0x0000_0004;
pub const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[repr(C)]
#[derive(Default)]
struct JobObjectBasicLimitInformation {
  per_process_user_time_limit: i64,
  per_job_user_time_limit: i64,
  limit_flags: u32,
  minimum_working_set_size: usize,
  maximum_working_set_size: usize,
  active_process_limit: u32,
  affinity: usize,
  priority_class: u32,
  scheduling_class: u32,
}

#[repr(C)]
#[derive(Default)]
struct IoCounters {
  read_operation_count: u64,
  write_operation_count: u64,
  other_operation_count: u64,
  read_transfer_count: u64,
  write_transfer_count: u64,
  other_transfer_count: u64,
}

#[repr(C)]
#[derive(Default)]
struct JobObjectExtendedLimitInformation {
  basic_limit_information: JobObjectBasicLimitInformation,
  io_info: IoCounters,
  process_memory_limit: usize,
  job_memory_limit: usize,
  peak_process_memory_used: usize,
  peak_job_memory_used: usize,
}

#[link(name = "kernel32")]
unsafe extern "system" {
  fn CreateJobObjectW(attributes: *mut c_void, name: *const u16) -> Handle;
  fn SetInformationJobObject(job: Handle, class: i32, info: *mut c_void, length: u32) -> i32;
  fn AssignProcessToJobObject(job: Handle, process: Handle) -> i32;
  fn TerminateJobObject(job: Handle, exit_code: u32) -> i32;
  fn CloseHandle(handle: Handle) -> i32;
}

#[link(name = "ntdll")]
unsafe extern "system" {
  fn NtResumeProcess(process: Handle) -> i32;
}

#[link(name = "bcrypt")]
unsafe extern "system" {
  fn BCryptGenRandom(algorithm: *mut c_void, buffer: *mut u8, length: u32, flags: u32) -> i32;
}

/// 只由宿主持有的 Job Object；drop 时关闭句柄，系统结束其中全部进程。
pub struct ProcessTree {
  job: Handle,
}

// 句柄只是一个内核对象引用，跨线程使用是安全的；所有调用都是线程安全的 Win32 API。
unsafe impl Send for ProcessTree {}
unsafe impl Sync for ProcessTree {}

impl ProcessTree {
  /// 接管一个以 `CREATE_SUSPENDED` 启动的进程：放进新的 Job 后恢复运行。
  /// 任何一步失败都结束该进程并返回错误，不让一个不受控的 sidecar 留在系统里。
  pub fn adopt_suspended(child: &mut Child) -> io::Result<Self> {
    let result = Self::create().and_then(|tree| {
      let process = child.as_raw_handle() as Handle;
      if unsafe { AssignProcessToJobObject(tree.job, process) } == 0 {
        return Err(io::Error::last_os_error());
      }
      let status = unsafe { NtResumeProcess(process) };
      if status < 0 {
        return Err(io::Error::other(format!("NtResumeProcess failed: NTSTATUS 0x{status:08X}")));
      }
      Ok(tree)
    });
    if result.is_err() {
      let _ = child.kill();
      let _ = child.wait();
    }
    result
  }

  fn create() -> io::Result<Self> {
    let job = unsafe { CreateJobObjectW(std::ptr::null_mut(), std::ptr::null()) };
    if job.is_null() {
      return Err(io::Error::last_os_error());
    }
    let tree = Self { job };
    let mut info = JobObjectExtendedLimitInformation::default();
    info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    let ok = unsafe {
      SetInformationJobObject(
        tree.job,
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        &mut info as *mut _ as *mut c_void,
        std::mem::size_of::<JobObjectExtendedLimitInformation>() as u32,
      )
    };
    if ok == 0 {
      return Err(io::Error::last_os_error());
    }
    Ok(tree)
  }

  /// 结束整棵进程树（bootloader 与 Python runtime 一起）。
  pub fn terminate(&self) {
    unsafe {
      TerminateJobObject(self.job, 1);
    }
  }
}

impl Drop for ProcessTree {
  fn drop(&mut self) {
    unsafe {
      CloseHandle(self.job);
    }
  }
}

/// 系统首选的密码学安全随机源（BCryptGenRandom）。
pub fn random_bytes(buffer: &mut [u8]) -> io::Result<()> {
  let status = unsafe {
    BCryptGenRandom(std::ptr::null_mut(), buffer.as_mut_ptr(), buffer.len() as u32, BCRYPT_USE_SYSTEM_PREFERRED_RNG)
  };
  if status < 0 {
    return Err(io::Error::other(format!("BCryptGenRandom failed: NTSTATUS 0x{status:08X}")));
  }
  Ok(())
}
