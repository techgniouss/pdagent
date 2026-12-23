//! Puts the helper on the PC and takes it off again.
//!
//! Both need an administrator, so Windows asks at the PC. The program goes to
//! Program Files, where only administrators can change it: a service with full
//! rights must never start a file that something else could have replaced.

use std::path::{Path, PathBuf};
use std::ptr::{null, null_mut};
use std::time::{Duration, Instant};
use std::{fs, thread};

use windows_sys::Win32::Foundation::{ERROR_SERVICE_DOES_NOT_EXIST, ERROR_SERVICE_NOT_ACTIVE, ERROR_SUCCESS};
use windows_sys::Win32::Security::DACL_SECURITY_INFORMATION;
use windows_sys::Win32::Storage::FileSystem::{MoveFileExW, MOVEFILE_DELAY_UNTIL_REBOOT};
use windows_sys::Win32::System::Com::CoTaskMemFree;
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegDeleteTreeW, RegGetValueW, RegSetValueExW, HKEY, HKEY_LOCAL_MACHINE,
    KEY_SET_VALUE, KEY_WOW64_64KEY, REG_BINARY, REG_DWORD, REG_OPTION_NON_VOLATILE, REG_SZ, RRF_RT_REG_BINARY,
    RRF_RT_REG_DWORD, RRF_RT_REG_SZ,
};
use windows_sys::Win32::System::Services::{
    ChangeServiceConfig2W, ChangeServiceConfigW, CloseServiceHandle, ControlService, CreateServiceW, DeleteService,
    OpenSCManagerW, OpenServiceW, QueryServiceStatus, SetServiceObjectSecurity, StartServiceW, SC_HANDLE,
    SC_MANAGER_ALL_ACCESS, SERVICE_ALL_ACCESS, SERVICE_CONFIG_DESCRIPTION, SERVICE_CONFIG_REQUIRED_PRIVILEGES_INFO,
    SERVICE_CONTROL_STOP, SERVICE_DEMAND_START, SERVICE_DESCRIPTIONW, SERVICE_ERROR_NORMAL,
    SERVICE_REQUIRED_PRIVILEGES_INFOW, SERVICE_STATUS, SERVICE_STOPPED, SERVICE_WIN32_OWN_PROCESS,
};
use windows_sys::Win32::UI::Shell::{FOLDERID_ProgramFiles, SHGetKnownFolderPath};

use crate::rules::Tries;
use crate::win::{last, narrow, ok, wide, Access, Fail, Owned};

pub const SERVICE: &str = "PocketDeskUnlock";
pub const FOLDER: &str = "Pocket Desk Agent Helper";
pub const PROGRAM: &str = "pdagent-unlock.exe";
const SHOWN_NAME: &str = "Pocket Desk Agent unlock helper";
const KEY: &str = "SOFTWARE\\Pocket Desk Agent Helper";
const APPS_KEY: &str = "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\PocketDeskUnlock";
const STOP_WAIT: Duration = Duration::from_secs(20);

// ── The folder ──────────────────────────────────────────────────────────
pub fn program_files() -> Result<PathBuf, Fail> {
    let mut found = null_mut();
    // SAFETY: a constant and a place for the result; freed below.
    let result = unsafe { SHGetKnownFolderPath(&FOLDERID_ProgramFiles, 0, null_mut(), &mut found) };
    if result != 0 || found.is_null() {
        return Err(Fail { call: "SHGetKnownFolderPath", code: result as u32 });
    }
    // SAFETY: a zero-terminated string from Windows, freed once.
    let text = unsafe {
        let length = (0..).take_while(|at| *found.add(*at) != 0).count();
        let text = narrow(std::slice::from_raw_parts(found, length));
        CoTaskMemFree(found.cast());
        text
    };
    Ok(text.into())
}

fn file_problem(call: &'static str) -> impl Fn(std::io::Error) -> Fail {
    move |error| Fail { call, code: error.raw_os_error().unwrap_or(0) as u32 }
}

/// Copy this program to `folder` in Program Files, over an older one; the path it has there.
pub fn copy_to(folder: &str, name: &str) -> Result<PathBuf, Fail> {
    let folder = program_files()?.join(folder);
    fs::create_dir_all(&folder).map_err(file_problem("making the folder"))?;
    let target = folder.join(name);
    if target.exists() {
        discard(&target)?;
    }
    let own = std::env::current_exe().map_err(file_problem("finding this program"))?;
    fs::copy(own, &target).map_err(file_problem("copying this program"))?;
    Ok(target)
}

/// Remove a program file, also one that is running: that one gets another name
/// and goes at the next restart, so a new copy can take its place now.
fn discard(file: &Path) -> Result<(), Fail> {
    if fs::remove_file(file).is_ok() {
        return Ok(());
    }
    let ticks = std::time::UNIX_EPOCH.elapsed().map(|time| time.as_millis()).unwrap_or(0);
    let aside = file.with_extension(format!("{ticks}.old"));
    fs::rename(file, &aside).map_err(file_problem("moving the old program aside"))?;
    if fs::remove_file(&aside).is_err() {
        // SAFETY: a zero-terminated path; no target means delete.
        ok(unsafe { MoveFileExW(wide(&aside).as_ptr(), null(), MOVEFILE_DELAY_UNTIL_REBOOT) }, "MoveFileEx")?;
    }
    Ok(())
}

pub fn remove_folder(folder: &str) -> Result<(), Fail> {
    let folder = program_files()?.join(folder);
    let Ok(files) = fs::read_dir(&folder) else { return Ok(()) };
    for file in files.flatten() {
        if file.path().extension().is_some_and(|end| end == "old") {
            continue; // already on its way out
        }
        discard(&file.path())?;
    }
    if fs::remove_dir(&folder).is_err() {
        // SAFETY: a zero-terminated path; an empty folder goes at the restart, after its files.
        unsafe { MoveFileExW(wide(&folder).as_ptr(), null(), MOVEFILE_DELAY_UNTIL_REBOOT) };
    }
    Ok(())
}

// ── The service ─────────────────────────────────────────────────────────
struct Handle(SC_HANDLE);

impl Handle {
    fn new(handle: SC_HANDLE, call: &'static str) -> Result<Handle, Fail> {
        if handle.is_null() { Err(last(call)) } else { Ok(Handle(handle)) }
    }
}

impl Drop for Handle {
    fn drop(&mut self) {
        // SAFETY: ours, and closed once.
        unsafe { CloseServiceHandle(self.0) };
    }
}

fn manager() -> Result<Handle, Fail> {
    // SAFETY: this PC's own list of services.
    Handle::new(unsafe { OpenSCManagerW(null(), null(), SC_MANAGER_ALL_ACCESS) }, "OpenSCManager")
}

/// The service, or None when there is none.
fn existing(manager: &Handle, name: &str) -> Result<Option<Handle>, Fail> {
    // SAFETY: a zero-terminated name.
    match Handle::new(unsafe { OpenServiceW(manager.0, wide(name).as_ptr(), SERVICE_ALL_ACCESS) }, "OpenService") {
        Ok(service) => Ok(Some(service)),
        Err(fail) if fail.code == ERROR_SERVICE_DOES_NOT_EXIST => Ok(None),
        Err(fail) => Err(fail),
    }
}

/// Make the service, or bring the one that is there up to date. It starts only when asked.
///
/// `starters` may start it although they are no administrators: SDDL entries.
pub fn make_service(name: &str, shown: &str, about: &str, command: &str, starters: &str) -> Result<(), Fail> {
    let manager = manager()?;
    let (command, shown) = (wide(command), wide(shown));
    let service = match existing(&manager, name)? {
        Some(service) => {
            // SAFETY: zero-terminated strings; null leaves a setting alone (the account is LocalSystem already).
            ok(
                unsafe {
                    ChangeServiceConfigW(
                        service.0, SERVICE_WIN32_OWN_PROCESS, SERVICE_DEMAND_START, SERVICE_ERROR_NORMAL, command.as_ptr(),
                        null(), null_mut(), null(), wide("LocalSystem").as_ptr(), null(), shown.as_ptr(),
                    )
                },
                "ChangeServiceConfig",
            )?;
            service
        }
        None => Handle::new(
            // SAFETY: zero-terminated strings; no account name means LocalSystem.
            unsafe {
                CreateServiceW(
                    manager.0, wide(name).as_ptr(), shown.as_ptr(), SERVICE_ALL_ACCESS, SERVICE_WIN32_OWN_PROCESS,
                    SERVICE_DEMAND_START, SERVICE_ERROR_NORMAL, command.as_ptr(), null(), null_mut(), null(), null(), null(),
                )
            },
            "CreateService",
        )?,
    };
    let mut about = wide(about);
    let about = SERVICE_DESCRIPTIONW { lpDescription: about.as_mut_ptr() };
    // Everything else that LocalSystem may do is taken from it: these four are for
    // starting a copy of itself in the session at the PC's screen.
    let mut rights: Vec<u16> =
        ["SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege", "SeChangeNotifyPrivilege"]
            .iter()
            .flat_map(wide)
            .chain(Some(0))
            .collect();
    let rights = SERVICE_REQUIRED_PRIVILEGES_INFOW { pmszRequiredPrivileges: rights.as_mut_ptr() };
    // SYSTEM and administrators as usual, plus `starters`. Nobody else gets anything.
    let access = Access::new(&format!(
        "D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;BA){starters}"
    ))?;
    // SAFETY: each struct is the one its number asks for, and lives long enough.
    unsafe {
        ok(ChangeServiceConfig2W(service.0, SERVICE_CONFIG_DESCRIPTION, (&raw const about).cast()), "ChangeServiceConfig2(description)")?;
        ok(
            ChangeServiceConfig2W(service.0, SERVICE_CONFIG_REQUIRED_PRIVILEGES_INFO, (&raw const rights).cast()),
            "ChangeServiceConfig2(rights)",
        )?;
        ok(SetServiceObjectSecurity(service.0, DACL_SECURITY_INFORMATION, access.raw()), "SetServiceObjectSecurity")
    }
}

pub fn start_service(name: &str) -> Result<(), Fail> {
    let service = existing(&manager()?, name)?.ok_or(Fail { call: "OpenService", code: ERROR_SERVICE_DOES_NOT_EXIST })?;
    // SAFETY: no arguments for the service.
    ok(unsafe { StartServiceW(service.0, 0, null()) }, "StartService")
}

fn has_stopped(service: &Handle, wait: Duration) -> Result<bool, Fail> {
    let end = Instant::now() + wait;
    loop {
        // SAFETY: plain data, and a place for it.
        let mut now: SERVICE_STATUS = unsafe { std::mem::zeroed() };
        // SAFETY: as above.
        ok(unsafe { QueryServiceStatus(service.0, &mut now) }, "QueryServiceStatus")?;
        if now.dwCurrentState == SERVICE_STOPPED {
            return Ok(true);
        }
        if Instant::now() >= end {
            return Ok(false);
        }
        thread::sleep(Duration::from_millis(200));
    }
}

/// True when the service stopped by itself in time.
pub fn wait_for_end(name: &str, wait: Duration) -> Result<bool, Fail> {
    match existing(&manager()?, name)? {
        Some(service) => has_stopped(&service, wait),
        None => Ok(true),
    }
}

/// Stop the service when it runs. Fine when there is none.
pub fn stop_service(name: &str) -> Result<(), Fail> {
    let Some(service) = existing(&manager()?, name)? else { return Ok(()) };
    // SAFETY: plain data, and a place for it.
    let mut now: SERVICE_STATUS = unsafe { std::mem::zeroed() };
    // SAFETY: as above.
    match ok(unsafe { ControlService(service.0, SERVICE_CONTROL_STOP, &mut now) }, "ControlService") {
        Err(fail) if fail.code != ERROR_SERVICE_NOT_ACTIVE => return Err(fail),
        _ => {}
    }
    if has_stopped(&service, STOP_WAIT)? {
        // The program itself is gone a moment after the service says it stopped.
        thread::sleep(Duration::from_millis(300));
        return Ok(());
    }
    Err(Fail { call: "the service didn't stop", code: 0 })
}

pub fn remove_service(name: &str) -> Result<(), Fail> {
    stop_service(name)?;
    let Some(service) = existing(&manager()?, name)? else { return Ok(()) };
    // SAFETY: a valid handle.
    ok(unsafe { DeleteService(service.0) }, "DeleteService")
}

// ── What it remembers (HKEY_LOCAL_MACHINE, for administrators only) ─────
struct Key(HKEY);

impl Key {
    fn open(path: &str) -> Result<Key, Fail> {
        let mut key = null_mut();
        // SAFETY: zero-terminated strings and a place for the result.
        let result = unsafe {
            RegCreateKeyExW(
                HKEY_LOCAL_MACHINE, wide(path).as_ptr(), 0, null(), REG_OPTION_NON_VOLATILE,
                KEY_SET_VALUE | KEY_WOW64_64KEY, null(), &mut key, null_mut(),
            )
        };
        if result == ERROR_SUCCESS { Ok(Key(key)) } else { Err(Fail { call: "RegCreateKeyEx", code: result }) }
    }

    fn set(&self, name: &str, kind: u32, value: &[u8]) -> Result<(), Fail> {
        // SAFETY: a zero-terminated name, and the value with its size.
        let result = unsafe { RegSetValueExW(self.0, wide(name).as_ptr(), 0, kind, value.as_ptr(), value.len() as u32) };
        if result == ERROR_SUCCESS { Ok(()) } else { Err(Fail { call: "RegSetValueEx", code: result }) }
    }

    fn text(&self, name: &str, value: &str) -> Result<(), Fail> {
        let bytes: Vec<u8> = wide(value).iter().flat_map(|unit| unit.to_le_bytes()).collect();
        self.set(name, REG_SZ, &bytes)
    }

    fn number(&self, name: &str, value: u32) -> Result<(), Fail> {
        self.set(name, REG_DWORD, &value.to_le_bytes())
    }
}

impl Drop for Key {
    fn drop(&mut self) {
        // SAFETY: ours, and closed once.
        unsafe { RegCloseKey(self.0) };
    }
}

fn read<const SIZE: usize>(name: &str, kind: u32) -> Result<([u8; SIZE], usize), u32> {
    let mut value = [0u8; SIZE];
    let mut size = SIZE as u32;
    // SAFETY: zero-terminated strings, and the buffer with its size.
    let result = unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE, wide(KEY).as_ptr(), wide(name).as_ptr(), kind, null_mut(), value.as_mut_ptr().cast(), &mut size,
        )
    };
    if result == ERROR_SUCCESS { Ok((value, size as usize)) } else { Err(result) }
}

/// The security ID of the person the helper is for.
pub fn stored_user() -> Option<String> {
    let (bytes, size) = read::<512>("User", RRF_RT_REG_SZ).ok()?;
    let units: Vec<u16> = bytes[..size].chunks_exact(2).map(|pair| u16::from_le_bytes([pair[0], pair[1]])).collect();
    Some(narrow(&units)).filter(|user| !user.is_empty())
}

pub fn turned_off() -> bool {
    // Anything but a readable 0 counts as off.
    read::<4>("Off", RRF_RT_REG_DWORD).map(|(value, _)| value != [0; 4]).unwrap_or(true)
}

pub fn turn_off() -> Result<(), Fail> {
    Key::open(KEY)?.number("Off", 1)
}

/// The wrong tries so far. When they can't be read, none are left.
pub fn stored_tries() -> Tries {
    match read::<12>("Tries", RRF_RT_REG_BINARY) {
        Ok((value, 12)) => {
            let (count, time) = value.split_at(4);
            Tries {
                count: u32::from_le_bytes([count[0], count[1], count[2], count[3]]),
                signed_in_at: i64::from_le_bytes([
                    time[0], time[1], time[2], time[3], time[4], time[5], time[6], time[7],
                ]),
            }
        }
        _ => Tries { count: u32::MAX, signed_in_at: 0 },
    }
}

pub fn store_tries(tries: Tries) -> Result<(), Fail> {
    let mut value = [0u8; 12];
    value[..4].copy_from_slice(&tries.count.to_le_bytes());
    value[4..].copy_from_slice(&tries.signed_in_at.to_le_bytes());
    Key::open(KEY)?.set("Tries", REG_BINARY, &value)
}

/// Start this program again with an administrator's rights (Windows asks for a Yes)
/// and wait for it; true when it worked.
pub fn run_as_administrator(argument: &str) -> bool {
    use windows_sys::Win32::System::Threading::{GetExitCodeProcess, WaitForSingleObject, INFINITE};
    use windows_sys::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};
    use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    let Ok(program) = std::env::current_exe() else { return false };
    let (verb, program, argument) = (wide("runas"), wide(program), wide(argument));
    // SAFETY: plain data.
    let mut start: SHELLEXECUTEINFOW = unsafe { std::mem::zeroed() };
    start.cbSize = size_of::<SHELLEXECUTEINFOW>() as u32;
    start.fMask = SEE_MASK_NOCLOSEPROCESS;
    start.lpVerb = verb.as_ptr();
    start.lpFile = program.as_ptr();
    start.lpParameters = argument.as_ptr();
    start.nShow = SW_SHOWNORMAL;
    // SAFETY: strings that live through the call; the process handle is owned right after.
    unsafe {
        if ShellExecuteExW(&mut start) == 0 {
            return false;
        }
        let Ok(process) = Owned::new(start.hProcess, "ShellExecuteEx") else { return false };
        let mut code = 1u32;
        WaitForSingleObject(process.raw(), INFINITE);
        GetExitCodeProcess(process.raw(), &mut code) != 0 && code == 0
    }
}

// ── The two commands ────────────────────────────────────────────────────
/// A person's security ID as Windows writes it: no way to add access rules of one's own.
pub fn is_person(sid: &str) -> bool {
    let mut parts = sid.split('-');
    let start = (parts.next(), parts.next(), parts.next(), parts.next());
    let rest: Vec<&str> = parts.collect();
    // S-1-5-21-... is an account of this PC or its domain, S-1-12-1-... one of Entra ID.
    matches!(start, (Some("S"), Some("1"), Some("5"), Some("21")) | (Some("S"), Some("1"), Some("12"), Some("1")))
        && rest.len() == 4
        && rest.iter().all(|part| !part.is_empty() && part.len() <= 10 && part.bytes().all(|b| b.is_ascii_digit()))
}

/// Install or update the helper for the person with this security ID.
pub fn install(user: &str) -> Result<(), Fail> {
    if !is_person(user) {
        return Err(Fail { call: "not a person's security ID", code: 0 });
    }
    stop_service(SERVICE)?;
    let program = copy_to(FOLDER, PROGRAM)?;
    let tries = stored_tries();
    let memory = Key::open(KEY)?;
    memory.text("User", user)?;
    if tries.count == u32::MAX {
        store_tries(Tries::default())?; // the first install: there is nothing to forget
    }
    memory.number("Off", 0)?;

    // The person may start it and see how it's doing; stopping and changing it is for administrators.
    make_service(
        SERVICE,
        SHOWN_NAME,
        "Lets you unlock this PC with your PIN from Pocket Desk Agent's /remote. It runs only while a remote session needs it.",
        &format!("\"{}\" service", program.display()),
        &format!("(A;;CCLCRPLORC;;;{user})"),
    )?;

    let apps = Key::open(APPS_KEY)?;
    apps.text("DisplayName", SHOWN_NAME)?;
    apps.text("DisplayVersion", env!("CARGO_PKG_VERSION"))?;
    apps.text("Publisher", "Pocket Desk Agent")?;
    apps.text("DisplayIcon", &program.display().to_string())?;
    apps.text("UninstallString", &format!("\"{}\" uninstall", program.display()))?;
    apps.number("NoModify", 1)?;
    apps.number("NoRepair", 1)
}

pub fn uninstall() -> Result<(), Fail> {
    remove_service(SERVICE)?;
    for key in [KEY, APPS_KEY] {
        // SAFETY: a zero-terminated path. When it's gone already there is nothing to do.
        unsafe { RegDeleteTreeW(HKEY_LOCAL_MACHINE, wide(key).as_ptr()) };
    }
    remove_folder(FOLDER)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_persons_security_id_is_taken() {
        assert!(is_person("S-1-5-21-1111111111-2222222222-3333333333-1001"));
        assert!(is_person("S-1-12-1-1111111111-2222222222-3333333333-4444444444"));
        for wrong in [
            "", "S-1-1-0", "S-1-5-32-544", "WD", "S-1-5-21-1-2-3", "S-1-5-21-1-2-3-4-5",
            "S-1-5-21-1-2-3-4)(A;;GA;;;WD", "S-1-5-21-1-2-3-", "s-1-5-21-1-2-3-4", "S-1-5-21-1-2-3-99999999999",
        ] {
            assert!(!is_person(wrong), "{wrong}");
        }
    }

    #[test]
    fn what_cannot_be_read_counts_as_off_and_used_up() {
        if stored_user().is_none() {
            assert!(turned_off());
            assert_eq!(stored_tries().left(), 0);
        }
    }
}
