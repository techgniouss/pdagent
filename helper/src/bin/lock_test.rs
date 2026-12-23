//! A test to run once on a PC before the unlock helper is trusted there.
//!
//! It answers one question: does this Windows let a service see its lock screen
//! and press keys on it? It locks the PC, takes pictures of the lock screen,
//! types two digits (a PIN has at least four, so Windows never counts that as a
//! try), deletes them, and takes itself off the PC again. It never asks for or
//! sees a PIN: the person unlocks the PC as always.
//!
//! It uses the same code for the lock screen as the helper itself.

#![cfg_attr(windows, windows_subsystem = "windows")]

#[cfg(not(windows))]
fn main() {
    eprintln!("This program is for Windows only.");
    std::process::exit(1);
}

#[cfg(windows)]
fn main() {
    let arguments: Vec<String> = std::env::args_os().skip(1).map(|text| text.to_string_lossy().into_owned()).collect();
    let arguments: Vec<&str> = arguments.iter().map(String::as_str).collect();
    unlock::win::keep_faults_quiet();
    let worked = match arguments.as_slice() {
        [] => unlock::install::run_as_administrator("run"),
        ["run"] => windows::run(true),
        ["run", "--without-asking"] => windows::run(false),
        ["service"] => windows::service(),
        ["look", how] => windows::look(how),
        _ => false,
    };
    std::process::exit(i32::from(!worked));
}

#[cfg(windows)]
mod windows {
    use std::fmt::Write as _;
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::ptr::null_mut;
    use std::sync::atomic::{AtomicPtr, Ordering};
    use std::thread::sleep;
    use std::time::{Duration, Instant};

    use unlock::screen::{self, LockScreen, Picture};
    use unlock::win::{ok, wide, Fail};
    use unlock::{install, session};
    use windows_sys::Win32::System::Services::{
        RegisterServiceCtrlHandlerExW, SetServiceStatus, StartServiceCtrlDispatcherW, SERVICE_RUNNING, SERVICE_STATUS,
        SERVICE_STOPPED, SERVICE_TABLE_ENTRYW, SERVICE_WIN32_OWN_PROCESS,
    };
    use windows_sys::Win32::System::Shutdown::LockWorkStation;
    use windows_sys::Win32::System::Threading::WaitForSingleObject;
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{VK_1, VK_2, VK_BACK};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        MessageBoxW, IDOK, MB_ICONINFORMATION, MB_OK, MB_OKCANCEL, MB_SETFOREGROUND,
    };

    const SERVICE: &str = "PocketDeskLockTest";
    const FOLDER: &str = "Pocket Desk Agent Lock Test";
    const PROGRAM: &str = "pdagent-lock-test.exe";
    const LOCK_WAIT: Duration = Duration::from_secs(20);
    const LOOK_WAIT_MS: u32 = 30_000;
    const WHOLE_WAIT: Duration = Duration::from_secs(100);

    fn say(text: &str, buttons: u32) -> bool {
        // SAFETY: zero-terminated strings.
        let answer = unsafe {
            MessageBoxW(
                null_mut(), wide(text).as_ptr(), wide("Pocket Desk Agent: lock screen test").as_ptr(),
                buttons | MB_ICONINFORMATION | MB_SETFOREGROUND,
            )
        };
        answer == IDOK
    }

    // ── With an administrator's rights, in the person's session ─────────
    pub fn run(ask: bool) -> bool {
        if ask
            && !say(
                "This locks your PC and looks at the lock screen for about half a minute. It types two digits there and \
                 deletes them again. It never needs your PIN.\n\nPress OK, wait until nothing changes any more, then \
                 unlock the PC as always. Afterwards the test removes itself.",
                MB_OKCANCEL,
            )
        {
            return false;
        }
        let results = match new_results_folder() {
            Ok(folder) => folder,
            Err(problem) => {
                say(&format!("I can't make a folder for the results: {problem}"), MB_OK);
                return false;
            }
        };
        let went = test();
        let mut report = match &went {
            Ok(true) => String::from("The test ran to its end.\n"),
            Ok(false) => String::from("The test didn't end in time.\n"),
            Err(fail) => format!("The test could not run: {fail}\n"),
        };
        if let Ok(from) = install::program_files().map(|folder| folder.join(FOLDER)) {
            for file in fs::read_dir(from).into_iter().flatten().flatten() {
                let end = file.path().extension().map(|end| end.to_string_lossy().into_owned()).unwrap_or_default();
                if end == "txt" {
                    report += &fs::read_to_string(file.path()).unwrap_or_default();
                } else if end == "bmp" {
                    let _ = fs::copy(file.path(), results.join(file.file_name()));
                }
            }
        }
        let removed = install::remove_service(SERVICE).and_then(|()| install::remove_folder(FOLDER));
        report += &match removed {
            Ok(()) => String::from("The test took itself off the PC.\n"),
            Err(fail) => format!("Something of the test is left on the PC: {fail}\n"),
        };
        let _ = fs::write(results.join("report.txt"), &report);
        if ask {
            say(&format!("Done. The result is in this folder:\n\n{}", results.display()), MB_OK);
        }
        matches!(went, Ok(true))
    }

    fn new_results_folder() -> std::io::Result<PathBuf> {
        let ticks = std::time::UNIX_EPOCH.elapsed().map(|time| time.as_secs()).unwrap_or(0);
        let own = std::env::current_exe()?;
        let folder = own.parent().unwrap_or(Path::new(".")).join(format!("lock-test-result-{ticks}"));
        fs::create_dir(&folder)?;
        Ok(folder)
    }

    fn test() -> Result<bool, Fail> {
        install::remove_service(SERVICE)?;
        let program = install::copy_to(FOLDER, PROGRAM)?;
        install::make_service(
            SERVICE, "Pocket Desk Agent lock screen test", "Runs once and removes itself.",
            &format!("\"{}\" service", program.display()), "",
        )?;
        install::start_service(SERVICE)?;
        // SAFETY: no arguments. The service waits for the lock before it does anything.
        ok(unsafe { LockWorkStation() }, "LockWorkStation")?;
        install::wait_for_end(SERVICE, WHOLE_WAIT)
    }

    // ── The service ─────────────────────────────────────────────────────
    static STATUS: AtomicPtr<core::ffi::c_void> = AtomicPtr::new(null_mut());

    pub fn service() -> bool {
        let mut name = wide(SERVICE);
        let table = [
            SERVICE_TABLE_ENTRYW { lpServiceName: name.as_mut_ptr(), lpServiceProc: Some(service_main) },
            SERVICE_TABLE_ENTRYW { lpServiceName: null_mut(), lpServiceProc: None },
        ];
        // SAFETY: a table that ends with an empty entry.
        unsafe { StartServiceCtrlDispatcherW(table.as_ptr()) != 0 }
    }

    fn report_state(state: u32) {
        let status = SERVICE_STATUS {
            dwServiceType: SERVICE_WIN32_OWN_PROCESS,
            dwCurrentState: state,
            dwControlsAccepted: 0,
            dwWin32ExitCode: 0,
            dwServiceSpecificExitCode: 0,
            dwCheckPoint: 0,
            dwWaitHint: 0,
        };
        // SAFETY: the handle that Windows gave for this service.
        unsafe { SetServiceStatus(STATUS.load(Ordering::SeqCst), &status) };
    }

    unsafe extern "system" fn control(_: u32, _: u32, _: *mut core::ffi::c_void, _: *mut core::ffi::c_void) -> u32 {
        0 // it ends by itself in a minute and a half at most
    }

    unsafe extern "system" fn service_main(_: u32, _: *mut windows_sys::core::PWSTR) {
        // SAFETY: a zero-terminated name and a handler of the right kind.
        let status = unsafe { RegisterServiceCtrlHandlerExW(wide(SERVICE).as_ptr(), Some(control), null_mut()) };
        if status.is_null() {
            return;
        }
        STATUS.store(status, Ordering::SeqCst);
        report_state(SERVICE_RUNNING);
        let _ = fs::write(beside("service.txt"), look_twice());
        report_state(SERVICE_STOPPED);
    }

    fn beside(name: &str) -> PathBuf {
        std::env::current_exe().map(|own| own.with_file_name(name)).unwrap_or_else(|_| name.into())
    }

    fn look_twice() -> String {
        let mut log = String::new();
        let Some(session) = session::at_the_screen() else { return "There is no session at the PC's screen.\n".into() };
        let end = Instant::now() + LOCK_WAIT;
        while session::lock(session).locked != Some(true) {
            if Instant::now() > end {
                return format!("The PC wasn't locked in time (Windows says {:?}).\n", session::lock(session).locked);
            }
            sleep(Duration::from_millis(250));
        }
        let _ = writeln!(log, "Windows says that the PC is locked. Someone is signed in: {}.", session::user(session).is_some());
        // The way the helper does it; the plain way only when that one shows nothing.
        for (how, ui_access) in [("marked", true), ("plain", false)] {
            match session::copy_on_lock_screen(session, &format!("look {how}"), ui_access) {
                Err(fail) => {
                    let _ = writeln!(log, "[{how}] could not start on the lock screen: {fail}");
                }
                Ok(copy) => {
                    // SAFETY: a valid handle.
                    let ended = unsafe { WaitForSingleObject(copy.process.raw(), LOOK_WAIT_MS) } == 0;
                    let _ = writeln!(log, "[{how}] ran to its end: {ended}");
                }
            }
            if beside(&format!("{how}-saw-digits")).exists() {
                break;
            }
        }
        log
    }

    // ── On the lock screen ──────────────────────────────────────────────
    pub fn look(how: &str) -> bool {
        if how != "marked" && how != "plain" {
            return false;
        }
        let mut log = String::new();
        let result = steps(how, &mut log);
        if let Err(fail) = &result {
            let _ = writeln!(log, "[{how}] stopped: {fail}");
        }
        let _ = fs::write(beside(&format!("{how}.txt")), log);
        result.is_ok()
    }

    fn steps(how: &str, log: &mut String) -> Result<(), Fail> {
        screen::use_real_pixels();
        let end = Instant::now() + Duration::from_secs(8);
        let lock_screen = loop {
            match LockScreen::open() {
                Ok(found) if found.is_in_front() => break found,
                Ok(_) if Instant::now() > end => return Err(Fail { call: "the lock screen isn't in front", code: 0 }),
                Err(fail) if Instant::now() > end => return Err(fail),
                _ => sleep(Duration::from_millis(300)),
            }
        };
        sleep(Duration::from_millis(1500));
        save(how, "1-locked", log)?;
        let _ = writeln!(log, "[{how}] woke the screen: {}", told(lock_screen.wake()));
        sleep(Duration::from_millis(1200));
        let empty = save(how, "2-ready", log)?;
        let typed = lock_screen.press(VK_1).and_then(|()| lock_screen.press(VK_2));
        sleep(Duration::from_millis(600));
        let digits = save(how, "3-two-digits", log)?;
        let deleted = lock_screen.press(VK_BACK).and_then(|()| lock_screen.press(VK_BACK));
        sleep(Duration::from_millis(600));
        let after = save(how, "4-deleted", log)?;
        let _ = writeln!(log, "[{how}] Windows took the digits: {}, and deleting them: {}", told(typed), told(deleted));
        let shown = difference(&empty, &digits);
        let left = difference(&empty, &after);
        let _ = writeln!(log, "[{how}] changed by the digits: {shown:?}; still changed after deleting: {left:?}");
        // The blinking line in the box is a few pixels wide; two dots are wider.
        if typed.is_ok() && shown.is_some_and(|area| area.wide >= 10) {
            let _ = writeln!(log, "[{how}] The digits seem to have arrived. Look at pictures 2, 3 and 4 to be sure.");
            let _ = fs::write(beside(&format!("{how}-saw-digits")), "");
        } else {
            let _ = writeln!(log, "[{how}] The digits don't seem to have arrived.");
        }
        Ok(())
    }

    fn told(result: Result<(), Fail>) -> String {
        result.map_or_else(|fail| fail.to_string(), |()| String::from("yes"))
    }

    #[derive(Debug, Clone, Copy)]
    #[allow(dead_code)] // read through Debug, in the report
    struct Area {
        left: usize,
        top: usize,
        wide: usize,
        high: usize,
        pixels: usize,
    }

    fn difference(one: &Picture, other: &Picture) -> Option<Area> {
        let width = one.width as usize;
        let (mut left, mut top, mut right, mut bottom, mut pixels) = (usize::MAX, usize::MAX, 0, 0, 0);
        for (at, (a, b)) in one.pixels.chunks_exact(4).zip(other.pixels.chunks_exact(4)).enumerate() {
            if (0..3).any(|color| a[color].abs_diff(b[color]) > 40) {
                let (x, y) = (at % width, at / width);
                (left, right) = (left.min(x), right.max(x));
                (top, bottom) = (top.min(y), bottom.max(y));
                pixels += 1;
            }
        }
        (pixels > 0).then(|| Area { left, top, wide: right - left + 1, high: bottom - top + 1, pixels })
    }

    fn save(how: &str, name: &str, log: &mut String) -> Result<Picture, Fail> {
        let picture = screen::picture(1600)?;
        let colors: std::collections::HashSet<&[u8]> =
            picture.pixels.chunks_exact(4).step_by(97).map(|pixel| &pixel[..3]).take(200_000).collect();
        let _ = writeln!(log, "[{how}] picture {name}: {}x{}, {} colors", picture.width, picture.height, colors.len());
        let size = picture.pixels.len() as u32;
        let mut file = Vec::with_capacity(54 + picture.pixels.len());
        file.extend(b"BM");
        for number in [54 + size, 0, 54, 40, picture.width, (picture.height as i32).wrapping_neg() as u32] {
            file.extend(number.to_le_bytes());
        }
        file.extend([1, 0, 32, 0]); // one plane, 32 bits
        for number in [0, size, 0, 0, 0, 0] {
            file.extend(number.to_le_bytes());
        }
        file.extend(&picture.pixels);
        if fs::write(beside(&format!("{how}-{name}.bmp")), file).is_err() {
            let _ = writeln!(log, "[{how}] could not save picture {name}");
        }
        Ok(picture)
    }
}
