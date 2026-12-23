//! `pdagent-unlock`: see the library for what it is.
//!
//! * `install <security ID>` - put the service on this PC (needs an administrator)
//! * `uninstall` - take it off again; Windows' Apps list calls this
//! * `service`, `screen` - started by Windows and by the service, not by people

#![cfg_attr(windows, windows_subsystem = "windows")]

#[cfg(windows)]
fn main() {
    use unlock::{install, screen, service, win};

    win::keep_faults_quiet();
    let arguments: Vec<String> = std::env::args_os().skip(1).map(|text| text.to_string_lossy().into_owned()).collect();
    let arguments: Vec<&str> = arguments.iter().map(String::as_str).collect();
    let worked = match arguments.as_slice() {
        ["service"] => service::run(),
        ["screen"] => screen::run().is_ok(),
        ["install", user] => finish("install", install::install(user)),
        ["uninstall"] => uninstall(),
        _ => {
            tell("This is a part of Pocket Desk Agent. Set it up from the bot: /remote setup, then Unlock with PIN.");
            false
        }
    };
    std::process::exit(i32::from(!worked));
}

/// The bot reads the exit code. A person who started it by hand sees nothing, so say what failed.
#[cfg(windows)]
fn finish(what: &str, result: Result<(), unlock::win::Fail>) -> bool {
    if let Err(fail) = &result {
        tell(&format!("The {what} didn't work: {fail}."));
    }
    result.is_ok()
}

#[cfg(windows)]
fn uninstall() -> bool {
    use unlock::install;

    // Windows' Apps list starts this without full rights, so ask for them first.
    match install::uninstall() {
        Err(fail) if fail.code == 5 && fail.call == "OpenSCManager" => install::run_as_administrator("uninstall"),
        result => finish("removal", result),
    }
}

#[cfg(windows)]
fn tell(text: &str) {
    use unlock::win::wide;
    use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONINFORMATION, MB_OK};
    // SAFETY: zero-terminated strings.
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(), wide(text).as_ptr(), wide("Pocket Desk Agent").as_ptr(), MB_OK | MB_ICONINFORMATION,
        )
    };
}

#[cfg(not(windows))]
fn main() {
    eprintln!("This program is for Windows only.");
    std::process::exit(1);
}
