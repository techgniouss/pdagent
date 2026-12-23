//! The Windows service: checks who asks, applies the rules, and passes a
//! request on to its copy on the lock screen.
//!
//! It answers on one local pipe, to one program at a time. It ends by itself
//! when nobody has asked for two minutes, except after a wrong PIN: then it
//! stays until the PC is unlocked, so that it sees that and forgets the tries.

use std::ffi::c_void;
use std::ptr::null_mut;
use std::sync::atomic::{AtomicPtr, AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard, OnceLock, PoisonError};
use std::thread;
use std::time::{Duration, Instant};

use windows_sys::Win32::Foundation::{GetLastError, ERROR_PIPE_CONNECTED, HANDLE, NO_ERROR};
use windows_sys::Win32::Storage::FileSystem::{FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_ACCESS_DUPLEX};
use windows_sys::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, GetNamedPipeClientSessionId, PIPE_READMODE_BYTE,
    PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_WAIT,
};
use windows_sys::Win32::System::RemoteDesktop::WTSSESSION_NOTIFICATION;
use windows_sys::Win32::System::Services::{
    RegisterServiceCtrlHandlerExW, SetServiceStatus, StartServiceCtrlDispatcherW, SERVICE_ACCEPT_SESSIONCHANGE,
    SERVICE_ACCEPT_SHUTDOWN, SERVICE_ACCEPT_STOP, SERVICE_CONTROL_INTERROGATE, SERVICE_CONTROL_SESSIONCHANGE,
    SERVICE_CONTROL_SHUTDOWN, SERVICE_CONTROL_STOP, SERVICE_RUNNING, SERVICE_STATUS, SERVICE_STOPPED,
    SERVICE_TABLE_ENTRYW, SERVICE_WIN32_OWN_PROCESS,
};
use windows_sys::Win32::System::Threading::ExitProcess;

use crate::install::{self, SERVICE};
use crate::protocol::{self, Answer, Request};
use crate::rules::{self, Facts, Tries};
use crate::session;
use crate::win::{ok, wide, Access, Fail, Owned, Pipe};

pub const PIPE: &str = r"\\.\pipe\pdagent-unlock";
const NOBODY_ASKS: Duration = Duration::from_secs(120);
/// Longer than typing the longest PIN and waiting for Windows takes.
const STUCK: Duration = Duration::from_secs(45);
const WATCH_EVERY: Duration = Duration::from_secs(5);
const WTS_SESSION_UNLOCK: u32 = 8;

static STATUS: AtomicPtr<c_void> = AtomicPtr::new(null_mut());
static START: OnceLock<Instant> = OnceLock::new();
/// Seconds after START: when the last request ended, and when the one under way began (0: none).
static LAST_REQUEST: AtomicU64 = AtomicU64::new(0);
static BUSY_SINCE: AtomicU64 = AtomicU64::new(0);
/// The stored tries are read, changed and written under this lock.
static TRIES: Mutex<()> = Mutex::new(());

fn seconds() -> u64 {
    START.get_or_init(Instant::now).elapsed().as_secs() + 1
}

fn tries_lock() -> MutexGuard<'static, ()> {
    TRIES.lock().unwrap_or_else(PoisonError::into_inner)
}

// ── Windows' side of a service ──────────────────────────────────────────
/// Called by Windows' service control. False when a person started the program instead.
pub fn run() -> bool {
    let mut name = wide(SERVICE);
    let table = [
        SERVICE_TABLE_ENTRYW { lpServiceName: name.as_mut_ptr(), lpServiceProc: Some(service_main) },
        SERVICE_TABLE_ENTRYW { lpServiceName: null_mut(), lpServiceProc: None },
    ];
    // SAFETY: a table that ends with an empty entry; the call returns when the service has ended.
    unsafe { StartServiceCtrlDispatcherW(table.as_ptr()) != 0 }
}

fn report(state: u32, error: u32) {
    let status = SERVICE_STATUS {
        dwServiceType: SERVICE_WIN32_OWN_PROCESS,
        dwCurrentState: state,
        dwControlsAccepted: if state == SERVICE_RUNNING {
            SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN | SERVICE_ACCEPT_SESSIONCHANGE
        } else {
            0
        },
        dwWin32ExitCode: error,
        dwServiceSpecificExitCode: 0,
        dwCheckPoint: 0,
        dwWaitHint: 0,
    };
    // SAFETY: the handle that Windows gave for this service.
    unsafe { SetServiceStatus(STATUS.load(Ordering::SeqCst), &status) };
}

/// End the service at once. Its copy on the lock screen is in a job of ours and ends with it.
fn end(error: u32) -> ! {
    report(SERVICE_STOPPED, error);
    // SAFETY: nothing here needs tidying up: the tries are stored before each PIN.
    unsafe { ExitProcess(error) }
}

unsafe extern "system" fn service_main(_count: u32, _arguments: *mut windows_sys::core::PWSTR) {
    // SAFETY: a zero-terminated name and a handler of the right kind.
    let status = unsafe { RegisterServiceCtrlHandlerExW(wide(SERVICE).as_ptr(), Some(control), null_mut()) };
    if status.is_null() {
        return;
    }
    STATUS.store(status, Ordering::SeqCst);
    seconds();
    report(SERVICE_RUNNING, NO_ERROR);
    let error = match serve() {
        Ok(()) => NO_ERROR,
        Err(fail) => fail.code.max(1),
    };
    end(error);
}

unsafe extern "system" fn control(code: u32, event: u32, data: *mut c_void, _context: *mut c_void) -> u32 {
    match code {
        SERVICE_CONTROL_STOP | SERVICE_CONTROL_SHUTDOWN => {
            // After this function has answered, or whoever asked gets an error.
            thread::spawn(|| {
                thread::sleep(Duration::from_millis(100));
                end(NO_ERROR)
            });
            NO_ERROR
        }
        SERVICE_CONTROL_SESSIONCHANGE if event == WTS_SESSION_UNLOCK && !data.is_null() => {
            // SAFETY: what Windows sends with this event.
            let session = unsafe { (*data.cast::<WTSSESSION_NOTIFICATION>()).dwSessionId };
            // On a thread of its own, since Windows waits for this function.
            thread::spawn(move || forget_tries_after_unlock(session));
            NO_ERROR
        }
        SERVICE_CONTROL_SESSIONCHANGE | SERVICE_CONTROL_INTERROGATE => NO_ERROR,
        _ => 120, // ERROR_CALL_NOT_IMPLEMENTED
    }
}

/// Somebody unlocked the PC, so Windows' own count of wrong PINs is back to zero too.
fn forget_tries_after_unlock(session: u32) {
    let _guard = tries_lock();
    if install::stored_tries().count != 0 && user_is_right(session) {
        let _ = install::store_tries(Tries { count: 0, signed_in_at: session::lock(session).signed_in_at });
    }
}

// ── The pipe ────────────────────────────────────────────────────────────
fn serve() -> Result<(), Fail> {
    let person = install::stored_user().filter(|user| install::is_person(user)).ok_or(Fail { call: "no user", code: 2 })?;
    let pipe = open_pipe(&person)?;
    let raw = pipe.raw() as usize;
    thread::spawn(move || watch(raw));
    loop {
        // SAFETY: a valid pipe that isn't overlapped.
        let connected = unsafe { ConnectNamedPipe(pipe.raw(), null_mut()) != 0 || GetLastError() == ERROR_PIPE_CONNECTED };
        if connected {
            LAST_REQUEST.store(seconds(), Ordering::SeqCst);
            Visit { pipe: &pipe, copy: None }.answer_all();
        } else {
            thread::sleep(Duration::from_millis(200));
        }
        // SAFETY: as above.
        unsafe { DisconnectNamedPipe(pipe.raw()) };
    }
}

fn open_pipe(person: &str) -> Result<Owned, Fail> {
    // The person's own programs may read and write (0x12019B: everything that needs, without
    // the right to open a second pipe of this name). Nobody over the network, nobody else here.
    let access = Access::new(&format!("D:P(D;;GA;;;NU)(A;;GA;;;SY)(A;;0x0012019B;;;{person})"))?;
    let attributes = access.attributes();
    // SAFETY: a zero-terminated name and attributes that live through the call.
    let pipe = unsafe {
        CreateNamedPipeW(
            wide(PIPE).as_ptr(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1,
            1 << 20,
            4096,
            0,
            &attributes,
        )
    };
    Owned::new(pipe, "CreateNamedPipe")
}

/// Ends the service when nobody needs it, or when a request hangs.
fn watch(pipe: usize) {
    loop {
        thread::sleep(WATCH_EVERY);
        let now = seconds();
        let busy = BUSY_SINCE.load(Ordering::SeqCst);
        if busy != 0 {
            if now.saturating_sub(busy) > STUCK.as_secs() {
                end(1460); // ERROR_TIMEOUT
            }
            continue;
        }
        if now.saturating_sub(LAST_REQUEST.load(Ordering::SeqCst)) > NOBODY_ASKS.as_secs() {
            let used = {
                let _guard = tries_lock();
                install::stored_tries().count
            };
            let unlocked = session::at_the_screen().is_some_and(|session| session::lock(session).locked == Some(false));
            if used == 0 || unlocked {
                end(NO_ERROR);
            }
            // Stays to see the unlock, but a silent program mustn't keep others from the pipe.
            // SAFETY: the pipe lives as long as the service.
            unsafe { DisconnectNamedPipe(pipe as HANDLE) };
            LAST_REQUEST.store(now, Ordering::SeqCst);
        }
    }
}

fn user_is_right(session: u32) -> bool {
    match (session::user(session), install::stored_user()) {
        (Some(there), Some(stored)) => there == stored,
        _ => false,
    }
}

/// One program's time on the pipe, and the copy on the lock screen that it needed.
struct Visit<'a> {
    pipe: &'a Owned,
    copy: Option<(u32, session::Copy)>,
}

impl Visit<'_> {
    fn answer_all(&mut self) {
        // Anything unexpected ends the visit, and with it the copy.
        while let Ok(Some(request)) = protocol::read_request(&mut Pipe(self.pipe)) {
            BUSY_SINCE.store(seconds(), Ordering::SeqCst);
            let (answer, data) = self.answer(&request);
            drop(request); // wipes the PIN
            let sent = protocol::write_answer(&mut Pipe(self.pipe), answer, &data);
            LAST_REQUEST.store(seconds(), Ordering::SeqCst);
            BUSY_SINCE.store(0, Ordering::SeqCst);
            if sent.is_err() {
                return;
            }
        }
    }

    fn facts(&self) -> (Option<u32>, Facts) {
        let mut from = 0u32;
        // SAFETY: a connected pipe and a place for the result.
        let known = ok(unsafe { GetNamedPipeClientSessionId(self.pipe.raw(), &mut from) }, "client").is_ok();
        let session = session::at_the_screen();
        let lock = session.map_or(session::Lock { locked: None, signed_in_at: 0 }, session::lock);
        let facts = Facts {
            locked: lock.locked,
            signed_in_at: lock.signed_in_at,
            right_user: session.is_some_and(user_is_right),
            asked_from_there: known && Some(from) == session,
            turned_off: install::turned_off(),
        };
        (session, facts)
    }

    fn answer(&mut self, request: &Request) -> (Answer, Vec<u8>) {
        let nothing = Vec::new();
        let (session, facts) = self.facts();
        match request.command {
            protocol::STATUS => {
                let left = {
                    let _guard = tries_lock();
                    install::stored_tries().now(&facts).left()
                };
                let state = rules::may_touch(&facts).err().unwrap_or(Answer::Done);
                let locked = facts.locked == Some(true);
                (state, vec![protocol::VERSION, u8::from(locked), left as u8])
            }
            protocol::TURN_OFF => {
                // Anyone who may ask may switch it off. Switching it on again needs a Yes at the PC.
                (if install::turn_off().is_ok() { Answer::Done } else { Answer::NoAccess }, nothing)
            }
            protocol::PICTURE | protocol::WAKE => match (rules::may_touch(&facts), session) {
                (Ok(()), Some(session)) => self.pass_on(session, request),
                (Err(why), _) => (why, nothing),
                _ => (Answer::NoAccess, nothing),
            },
            protocol::PIN if request.pin().is_some() => match session {
                Some(session) => self.try_pin(session, &facts, request),
                None => (Answer::NoAccess, nothing),
            },
            _ => (Answer::BadRequest, nothing),
        }
    }

    fn try_pin(&mut self, session: u32, facts: &Facts, request: &Request) -> (Answer, Vec<u8>) {
        let before = {
            let _guard = tries_lock();
            let stored = install::stored_tries();
            if let Err(why) = rules::may_type(facts, stored) {
                return (why, Vec::new());
            }
            let before = stored.now(facts);
            // Counted before the first key, so that nothing that goes wrong later gives a free try.
            if install::store_tries(before.one_more()).is_err() {
                return (Answer::NoAccess, Vec::new());
            }
            before
        };
        let (answer, _) = self.pass_on(session, request);
        let after = match answer {
            Answer::Done => Tries { count: 0, ..before },
            Answer::NoAccess => before, // the copy says that no digit was typed
            _ => before.one_more(),
        };
        {
            let _guard = tries_lock();
            let _ = install::store_tries(after);
        }
        (answer, vec![after.left() as u8])
    }

    fn pass_on(&mut self, session: u32, request: &Request) -> (Answer, Vec<u8>) {
        if !matches!(&self.copy, Some((there, _)) if *there == session) {
            self.copy = None;
            match session::copy_on_lock_screen(session, "screen", true) {
                Ok(copy) => self.copy = Some((session, copy)),
                Err(_) => return (Answer::NoAccess, Vec::new()),
            }
        }
        let Some((_, copy)) = &self.copy else { return (Answer::NoAccess, Vec::new()) };
        if protocol::write_request(&mut Pipe(&copy.to), request.command, request.data.bytes()).is_err() {
            self.copy = None; // it never got the request
            return (Answer::NoAccess, Vec::new());
        }
        match protocol::read_answer(&mut Pipe(&copy.from)) {
            Ok(answer) => answer,
            Err(_) => {
                // It ended half way: a PIN may have been typed, so this counts as a wrong one.
                self.copy = None;
                (if request.command == protocol::PIN { Answer::StillLocked } else { Answer::NoAccess }, Vec::new())
            }
        }
    }
}
