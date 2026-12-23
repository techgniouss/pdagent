//! The copy on the lock screen: takes its picture and presses keys there.
//!
//! It trusts nobody's word that the PC is locked, not even the service's: before
//! every single key it asks Windows again, and it types only while the lock
//! screen is what the person at the PC would be typing into.

use std::io;
use std::ptr::null_mut;
use std::thread::sleep;
use std::time::{Duration, Instant};

use windows_sys::Win32::Graphics::Gdi::{
    CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GdiFlush, GetDC, ReleaseDC, SelectObject,
    SetStretchBltMode, StretchBlt, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, HALFTONE, SRCCOPY,
};
use windows_sys::Win32::System::Power::{SetThreadExecutionState, ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED};
use windows_sys::Win32::System::StationsAndDesktops::{
    CloseDesktop, GetUserObjectInformationW, OpenInputDesktop, SetThreadDesktop, DESKTOP_JOURNALPLAYBACK,
    DESKTOP_READOBJECTS, DESKTOP_WRITEOBJECTS, HDESK, UOI_NAME,
};
use windows_sys::Win32::System::Console::{GetStdHandle, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE};
use windows_sys::Win32::UI::HiDpi::{SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    MapVirtualKeyW, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP, MAPVK_VK_TO_VSC, VK_BACK,
    VK_RETURN, VK_SPACE,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_CXSCREEN, SM_CYSCREEN};

use crate::protocol::{self, Answer, Request};
use crate::session;
use crate::win::{last, narrow, ok, Fail, Owned, Pipe};

/// The curtain slides away before the box for the PIN takes keys.
const CURTAIN: Duration = Duration::from_millis(900);
const BETWEEN_KEYS: Duration = Duration::from_millis(40);
/// Windows submits a PIN by itself when it knows its length, so look before pressing Enter.
const BY_ITSELF: Duration = Duration::from_millis(800);
const UNLOCK_WAIT: Duration = Duration::from_secs(8);
const LARGEST_SIDE: i32 = 4096;
const NOT_IN_FRONT: Fail = Fail { call: "the lock screen isn't in front", code: 0 };

/// The lock screen's desktop, for this thread, and proof that it was in front a moment ago.
pub struct LockScreen {
    desktop: HDESK,
    session: u32,
}

impl LockScreen {
    pub fn open() -> Result<LockScreen, Fail> {
        let session = session::own().ok_or_else(|| last("ProcessIdToSessionId"))?;
        // Windows takes keys only from a thread whose desktop was opened for "journal playback".
        let rights = DESKTOP_READOBJECTS | DESKTOP_WRITEOBJECTS | DESKTOP_JOURNALPLAYBACK;
        // SAFETY: plain values.
        let desktop = unsafe { OpenInputDesktop(0, 0, rights) };
        if desktop.is_null() {
            return Err(last("OpenInputDesktop"));
        }
        let screen = LockScreen { desktop, session };
        if !screen.name_is_right() {
            return Err(NOT_IN_FRONT);
        }
        // SAFETY: a valid desktop, and this thread has no windows or hooks.
        ok(unsafe { SetThreadDesktop(desktop) }, "SetThreadDesktop")?;
        Ok(screen)
    }

    fn name_is_right(&self) -> bool {
        let mut name = [0u16; 64];
        let mut needed = 0;
        // SAFETY: the buffer and its size in bytes.
        let worked = unsafe {
            GetUserObjectInformationW(self.desktop, UOI_NAME, name.as_mut_ptr().cast(), size_of_val(&name) as u32, &mut needed)
        };
        worked != 0 && narrow(&name).eq_ignore_ascii_case("winlogon")
    }

    /// The PC is locked and its lock screen gets the keys, now.
    pub fn is_in_front(&self) -> bool {
        if session::lock(self.session).locked != Some(true) || session::at_the_screen() != Some(self.session) {
            return false; // also when a permission question (UAC) is shown: the PC isn't locked then
        }
        // SAFETY: plain values; closed below.
        let now = unsafe { OpenInputDesktop(0, 0, DESKTOP_READOBJECTS) };
        if now.is_null() {
            return false;
        }
        // Checked by a value that doesn't become this thread's desktop, so it can be closed.
        let there = LockScreen { desktop: now, session: self.session };
        there.name_is_right()
    }

    /// Press one key. When this fails nothing was pressed.
    pub fn press(&self, key: u16) -> Result<(), Fail> {
        if !self.is_in_front() {
            return Err(NOT_IN_FRONT);
        }
        // SAFETY: plain values.
        let scan = unsafe { MapVirtualKeyW(u32::from(key), MAPVK_VK_TO_VSC) } as u16;
        let event = |flags| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 { ki: KEYBDINPUT { wVk: key, wScan: scan, dwFlags: flags, time: 0, dwExtraInfo: 0 } },
        };
        let mut both = [event(0), event(KEYEVENTF_KEYUP)];
        // SAFETY: two events of the size given.
        let sent = unsafe { SendInput(2, both.as_ptr(), size_of::<INPUT>() as i32) };
        let result = if sent == 2 { Ok(()) } else { Err(last("SendInput")) };
        for one in &mut both {
            // SAFETY: a valid, exclusive reference; the key may be part of a PIN.
            unsafe { std::ptr::write_volatile(&mut one.Anonymous.ki.wVk, 0) };
            // SAFETY: as above.
            unsafe { std::ptr::write_volatile(&mut one.Anonymous.ki.wScan, 0) };
        }
        sleep(BETWEEN_KEYS);
        result
    }

    /// Turn the screen on and get past the picture in front of the PIN box, or
    /// past "The PIN is incorrect". Leaves nothing in the box.
    pub fn wake(&self) -> Result<(), Fail> {
        // SAFETY: plain flags.
        unsafe { SetThreadExecutionState(ES_DISPLAY_REQUIRED | ES_SYSTEM_REQUIRED) };
        self.press(VK_SPACE)?;
        sleep(CURTAIN);
        self.press(VK_BACK)
    }

    fn enter(&self, pin: &[u8]) -> Answer {
        if self.wake().is_err() {
            return Answer::NoAccess;
        }
        // Whatever somebody left in the box would make this a wrong try.
        for _ in 0..12 {
            if self.press(VK_BACK).is_err() {
                return Answer::NoAccess;
            }
        }
        for digit in pin {
            // The key codes of the digits are their ASCII codes.
            if self.press(u16::from(*digit)).is_err() {
                // Unlocked, or something came in front. Never press Enter on half a PIN.
                return if self.unlocked_within(BY_ITSELF) { Answer::Done } else { Answer::StillLocked };
            }
        }
        if !self.unlocked_within(BY_ITSELF) {
            let _ = self.press(VK_RETURN); // fails when the PC was unlocked just now
        }
        if self.unlocked_within(UNLOCK_WAIT) { Answer::Done } else { Answer::StillLocked }
    }

    fn unlocked_within(&self, time: Duration) -> bool {
        let end = Instant::now() + time;
        loop {
            if session::lock(self.session).locked == Some(false) {
                return true;
            }
            if Instant::now() >= end {
                return false;
            }
            sleep(Duration::from_millis(100));
        }
    }
}

impl Drop for LockScreen {
    fn drop(&mut self) {
        // SAFETY: ours. While it's this thread's desktop Windows refuses, and it ends with the program.
        unsafe { CloseDesktop(self.desktop) };
    }
}

pub struct Picture {
    pub width: u32,
    pub height: u32,
    /// Blue, green, red, unused; from the top left.
    pub pixels: Vec<u8>,
}

/// The main monitor, where Windows puts the PIN box, no wider than asked.
pub fn picture(widest: u32) -> Result<Picture, Fail> {
    // SAFETY: plain values.
    let (full_w, full_h) = unsafe { (GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)) };
    if full_w <= 0 || full_h <= 0 {
        return Err(Fail { call: "no screen", code: 0 });
    }
    let widest = i32::try_from(widest).unwrap_or(LARGEST_SIDE).clamp(320, LARGEST_SIDE);
    let width = full_w.min(widest);
    let height = (i64::from(full_h) * i64::from(width) / i64::from(full_w)).clamp(1, i64::from(LARGEST_SIDE)) as i32;

    // SAFETY: every object made here is checked before use and given back at the end, in reverse order.
    unsafe {
        let screen = GetDC(null_mut());
        if screen.is_null() {
            return Err(last("GetDC"));
        }
        let memory = CreateCompatibleDC(screen);
        let mut info: BITMAPINFO = std::mem::zeroed();
        info.bmiHeader = BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: width,
            biHeight: -height, // from the top
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB,
            ..std::mem::zeroed()
        };
        let mut bits = null_mut();
        let bitmap = CreateDIBSection(memory, &info, DIB_RGB_COLORS, &mut bits, null_mut(), 0);
        let result = if memory.is_null() || bitmap.is_null() || bits.is_null() {
            Err(last("CreateDIBSection"))
        } else {
            let before = SelectObject(memory, bitmap);
            SetStretchBltMode(memory, HALFTONE);
            let copied = ok(
                StretchBlt(memory, 0, 0, width, height, screen, 0, 0, full_w, full_h, SRCCOPY),
                "StretchBlt",
            );
            GdiFlush();
            let size = width as usize * height as usize * 4;
            let taken = copied.map(|()| Picture {
                width: width as u32,
                height: height as u32,
                pixels: std::slice::from_raw_parts(bits.cast::<u8>(), size).to_vec(),
            });
            SelectObject(memory, before);
            taken
        };
        DeleteObject(bitmap);
        DeleteDC(memory);
        ReleaseDC(null_mut(), screen);
        result
    }
}

/// Real pixels, also when Windows shows everything larger.
pub fn use_real_pixels() {
    // SAFETY: a constant.
    unsafe { SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
}

fn answer(screen: &LockScreen, request: &Request) -> (Answer, Vec<u8>) {
    if !screen.is_in_front() {
        return (Answer::NoAccess, Vec::new());
    }
    match request.command {
        protocol::PICTURE => {
            let widest = match request.data.bytes() {
                [low, high] => u32::from(u16::from_le_bytes([*low, *high])),
                _ => return (Answer::BadRequest, Vec::new()),
            };
            match picture(widest) {
                Ok(taken) => {
                    let mut data = Vec::with_capacity(8 + taken.pixels.len());
                    data.extend(taken.width.to_le_bytes());
                    data.extend(taken.height.to_le_bytes());
                    data.extend(taken.pixels);
                    (Answer::Done, data)
                }
                Err(_) => (Answer::NoAccess, Vec::new()),
            }
        }
        protocol::WAKE => (if screen.wake().is_ok() { Answer::Done } else { Answer::NoAccess }, Vec::new()),
        protocol::PIN => match request.pin() {
            Some(pin) => (screen.enter(pin), Vec::new()),
            None => (Answer::BadRequest, Vec::new()),
        },
        _ => (Answer::BadRequest, Vec::new()),
    }
}

/// The pipes that the service gave this copy.
pub fn pipes() -> Result<(Owned, Owned), Fail> {
    // SAFETY: constants. Both handles are ours alone from here on.
    unsafe {
        Ok((
            Owned::new(GetStdHandle(STD_INPUT_HANDLE), "GetStdHandle")?,
            Owned::new(GetStdHandle(STD_OUTPUT_HANDLE), "GetStdHandle")?,
        ))
    }
}

/// Answer the service until it closes the pipe.
pub fn run() -> io::Result<()> {
    use_real_pixels();
    let (from, to) = pipes()?;
    // One for good: a thread can't give back the desktop that it's on.
    let mut screen: Option<LockScreen> = None;
    while let Some(request) = protocol::read_request(&mut Pipe(&from))? {
        if screen.is_none() {
            screen = LockScreen::open().ok();
        }
        let (result, data) = match &screen {
            Some(screen) => answer(screen, &request),
            None => (Answer::NoAccess, Vec::new()),
        };
        drop(request); // wipes the PIN before anything else happens
        protocol::write_answer(&mut Pipe(&to), result, &data)?;
    }
    Ok(())
}
