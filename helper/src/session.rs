//! The Windows session at the PC's screen: is it locked, whose is it, and a
//! copy of this program on its lock screen.

use std::ptr::{null, null_mut};

use windows_sys::Win32::Foundation::{LocalFree, SetHandleInformation, HANDLE, HANDLE_FLAG_INHERIT};
use windows_sys::Win32::Security::Authorization::ConvertSidToStringSidW;
use windows_sys::Win32::Security::{
    DuplicateTokenEx, GetTokenInformation, SecurityImpersonation, SetTokenInformation, TokenPrimary, TokenSessionId,
    TokenUIAccess, TokenUser, SECURITY_ATTRIBUTES, TOKEN_ADJUST_DEFAULT, TOKEN_ADJUST_SESSIONID,
    TOKEN_ASSIGN_PRIMARY, TOKEN_DUPLICATE, TOKEN_QUERY, TOKEN_USER,
};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows_sys::Win32::System::Pipes::CreatePipe;
use windows_sys::Win32::System::RemoteDesktop::{
    ProcessIdToSessionId, WTSFreeMemory, WTSGetActiveConsoleSessionId, WTSQuerySessionInformationW, WTSQueryUserToken,
    WTSSessionInfoEx, WTSINFOEXW,
};
use windows_sys::Win32::System::Threading::{
    CreateProcessAsUserW, DeleteProcThreadAttributeList, GetCurrentProcess, GetCurrentProcessId,
    InitializeProcThreadAttributeList, OpenProcessToken, ResumeThread, TerminateProcess, UpdateProcThreadAttribute,
    CREATE_NO_WINDOW, CREATE_SUSPENDED, EXTENDED_STARTUPINFO_PRESENT, PROCESS_INFORMATION,
    PROC_THREAD_ATTRIBUTE_HANDLE_LIST, STARTF_USESTDHANDLES, STARTUPINFOEXW,
};

use crate::win::{last, ok, wide, Fail, Owned};

/// The session at the PC's screen, when there is one.
pub fn at_the_screen() -> Option<u32> {
    // SAFETY: no arguments.
    let session = unsafe { WTSGetActiveConsoleSessionId() };
    (session != u32::MAX).then_some(session)
}

pub fn own() -> Option<u32> {
    let mut session = 0;
    // SAFETY: a place for the result.
    ok(unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }, "ProcessIdToSessionId").ok()?;
    Some(session)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Lock {
    /// None when Windows doesn't say.
    pub locked: Option<bool>,
    pub signed_in_at: i64,
}

/// Windows' own word on whether a session is locked.
pub fn lock(session: u32) -> Lock {
    let mut found: *mut u16 = null_mut();
    let mut size = 0u32;
    // SAFETY: places for the results; freed below.
    let worked = unsafe { WTSQuerySessionInformationW(null_mut(), session, WTSSessionInfoEx, &mut found, &mut size) };
    let mut answer = Lock { locked: None, signed_in_at: 0 };
    if worked == 0 || found.is_null() {
        return answer;
    }
    if size as usize >= size_of::<WTSINFOEXW>() {
        // SAFETY: Windows wrote a WTSINFOEXW there (its size was checked); read without assuming its alignment.
        let info = unsafe { found.cast::<WTSINFOEXW>().read_unaligned() };
        if info.Level == 1 {
            // SAFETY: level 1 is the only one there is.
            let info = unsafe { info.Data.WTSInfoExLevel1 };
            answer.signed_in_at = info.LogonTime;
            answer.locked = match info.SessionFlags {
                0 => Some(true), // WTS_SESSIONSTATE_LOCK
                1 => Some(false),
                _ => None,
            };
        }
    }
    // SAFETY: allocated by the call above.
    unsafe { WTSFreeMemory(found.cast()) };
    answer
}

/// The security ID of the person signed in to a session. Only LocalSystem may ask.
pub fn user(session: u32) -> Option<String> {
    let mut token: HANDLE = null_mut();
    // SAFETY: a place for the result.
    ok(unsafe { WTSQueryUserToken(session, &mut token) }, "WTSQueryUserToken").ok()?;
    user_of(&Owned::new(token, "WTSQueryUserToken").ok()?)
}

fn user_of(token: &Owned) -> Option<String> {
    // u64s, so that the TOKEN_USER at the start is aligned.
    let mut buffer = [0u64; 32];
    let mut size = 0u32;
    // SAFETY: the buffer and its size.
    ok(
        unsafe {
            GetTokenInformation(token.raw(), TokenUser, buffer.as_mut_ptr().cast(), size_of_val(&buffer) as u32, &mut size)
        },
        "GetTokenInformation",
    )
    .ok()?;
    let mut text: *mut u16 = null_mut();
    // SAFETY: Windows wrote a TOKEN_USER into the buffer, which lives until after this call.
    ok(unsafe { ConvertSidToStringSidW((*buffer.as_ptr().cast::<TOKEN_USER>()).User.Sid, &mut text) }, "ConvertSidToStringSid")
        .ok()?;
    let mut sid = String::new();
    let mut at = text;
    // SAFETY: a zero-terminated string, freed once afterwards.
    unsafe {
        while *at != 0 {
            sid.push(char::from_u32(u32::from(*at))?);
            at = at.add(1);
        }
        LocalFree(text.cast());
    }
    Some(sid)
}

/// A copy of this program on the lock screen. It ends when this value goes out of use.
pub struct Copy {
    pub to: Owned,
    pub from: Owned,
    pub process: Owned,
    // Closing the job ends the copy, also when the service itself was ended.
    _job: Owned,
}

/// Start this program with `argument` on the lock screen's own desktop.
///
/// It keeps the service's account (LocalSystem), because nobody else may go
/// there. `ui_access` marks it as a program that may type into protected
/// windows, the way Windows' own on-screen keyboard is.
pub fn copy_on_lock_screen(session: u32, argument: &str, ui_access: bool) -> Result<Copy, Fail> {
    let token = token_for(session, ui_access)?;
    let (child_reads, to) = pipe(true)?;
    let (from, child_writes) = pipe(false)?;
    let job = job()?;

    let program = std::env::current_exe().map_err(|error| Fail {
        call: "current_exe",
        code: error.raw_os_error().unwrap_or(0) as u32,
    })?;
    let path = wide(&program);
    let mut command = wide(format!("\"{}\" {argument}", program.display()));
    let mut desktop = wide("winsta0\\winlogon");

    // Only these two handles go to the copy, whatever else is open here.
    let handles = [child_reads.raw(), child_writes.raw()];
    let mut size = 0usize;
    // SAFETY: asks for the size only.
    unsafe { InitializeProcThreadAttributeList(null_mut(), 1, 0, &mut size) };
    let mut list = vec![0u64; size.div_ceil(8)];
    // SAFETY: STARTUPINFOEXW is plain data, for which zeros are valid.
    let mut start: STARTUPINFOEXW = unsafe { std::mem::zeroed() };
    start.StartupInfo.cb = size_of::<STARTUPINFOEXW>() as u32;
    start.StartupInfo.lpDesktop = desktop.as_mut_ptr();
    start.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    start.StartupInfo.hStdInput = child_reads.raw();
    start.StartupInfo.hStdOutput = child_writes.raw();
    start.lpAttributeList = list.as_mut_ptr().cast();
    // SAFETY: the list has the size Windows asked for.
    ok(unsafe { InitializeProcThreadAttributeList(start.lpAttributeList, 1, 0, &mut size) }, "InitializeProcThreadAttributeList")?;
    // SAFETY: PROCESS_INFORMATION is plain data.
    let mut made: PROCESS_INFORMATION = unsafe { std::mem::zeroed() };
    // SAFETY: everything the calls point to lives until the list is deleted.
    let result = unsafe {
        let worked = UpdateProcThreadAttribute(
            start.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST as usize, handles.as_ptr().cast(),
            size_of_val(&handles), null_mut(), null(),
        );
        let result = ok(worked, "UpdateProcThreadAttribute").and_then(|()| {
            ok(
                CreateProcessAsUserW(
                    token.raw(), path.as_ptr(), command.as_mut_ptr(), null(), null(), 1,
                    CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT, null(), null(),
                    (&raw const start).cast(), &mut made,
                ),
                "CreateProcessAsUser",
            )
        });
        DeleteProcThreadAttributeList(start.lpAttributeList);
        result
    };
    result?;
    let process = Owned::new(made.hProcess, "CreateProcessAsUser")?;
    let thread = Owned::new(made.hThread, "CreateProcessAsUser")?;
    // SAFETY: valid handles. The copy hasn't run yet, so it can't run outside the job.
    unsafe {
        if let Err(fail) = ok(AssignProcessToJobObject(job.raw(), process.raw()), "AssignProcessToJobObject") {
            TerminateProcess(process.raw(), 1);
            return Err(fail);
        }
        if ResumeThread(thread.raw()) == u32::MAX {
            return Err(last("ResumeThread")); // closing the job ends it
        }
    }
    Ok(Copy { to, from, process, _job: job })
}

fn token_for(session: u32, ui_access: bool) -> Result<Owned, Fail> {
    let (mut mine, mut token): (HANDLE, HANDLE) = (null_mut(), null_mut());
    let rights = TOKEN_QUERY | TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_ADJUST_DEFAULT | TOKEN_ADJUST_SESSIONID;
    // SAFETY: places for the results; each handle is owned right after.
    unsafe {
        ok(OpenProcessToken(GetCurrentProcess(), rights, &mut mine), "OpenProcessToken")?;
        let mine = Owned::new(mine, "OpenProcessToken")?;
        ok(DuplicateTokenEx(mine.raw(), rights, null(), SecurityImpersonation, TokenPrimary, &mut token), "DuplicateTokenEx")?;
    }
    let token = Owned::new(token, "DuplicateTokenEx")?;
    let yes = 1u32;
    // SAFETY: each value is a u32, as these two want.
    unsafe {
        ok(SetTokenInformation(token.raw(), TokenSessionId, (&raw const session).cast(), 4), "SetTokenInformation(session)")?;
        if ui_access {
            ok(SetTokenInformation(token.raw(), TokenUIAccess, (&raw const yes).cast(), 4), "SetTokenInformation(uiaccess)")?;
        }
    }
    Ok(token)
}

/// (end to read, end to write); the copy's end can be inherited.
fn pipe(copy_reads: bool) -> Result<(Owned, Owned), Fail> {
    let (mut read, mut write): (HANDLE, HANDLE) = (null_mut(), null_mut());
    let none: *const SECURITY_ATTRIBUTES = null();
    // SAFETY: places for the results.
    ok(unsafe { CreatePipe(&mut read, &mut write, none, 0) }, "CreatePipe")?;
    let (read, write) = (Owned::new(read, "CreatePipe")?, Owned::new(write, "CreatePipe")?);
    let copys = if copy_reads { &read } else { &write };
    // SAFETY: a valid handle.
    ok(unsafe { SetHandleInformation(copys.raw(), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT) }, "SetHandleInformation")?;
    Ok((read, write))
}

fn job() -> Result<Owned, Fail> {
    // SAFETY: a new job without a name.
    let job = Owned::new(unsafe { CreateJobObjectW(null(), null()) }, "CreateJobObject")?;
    // SAFETY: plain data.
    let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    // SAFETY: the struct this kind of information wants.
    ok(
        unsafe {
            SetInformationJobObject(
                job.raw(), JobObjectExtendedLimitInformation, (&raw const limits).cast(),
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
        },
        "SetInformationJobObject",
    )?;
    Ok(job)
}
