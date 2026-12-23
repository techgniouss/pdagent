//! Small safe wrappers around the Windows calls that more than one part needs.

use std::fmt;
use std::io::{self, Read, Write};
use std::os::windows::ffi::OsStrExt;
use std::ptr::null_mut;

use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, LocalFree, HANDLE, INVALID_HANDLE_VALUE,
};
use windows_sys::Win32::Security::Authorization::{
    ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
};
use windows_sys::Win32::Security::{PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES};
use windows_sys::Win32::Storage::FileSystem::{FlushFileBuffers, ReadFile, WriteFile};

/// Which call failed, and Windows' number for why. Never holds anything typed.
#[derive(Clone, Copy, Debug)]
pub struct Fail {
    pub call: &'static str,
    pub code: u32,
}

impl fmt::Display for Fail {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} failed ({})", self.call, self.code)
    }
}

impl From<Fail> for io::Error {
    fn from(fail: Fail) -> io::Error {
        io::Error::from_raw_os_error(fail.code as i32)
    }
}

pub fn last(call: &'static str) -> Fail {
    // SAFETY: no arguments.
    Fail { call, code: unsafe { GetLastError() } }
}

/// `Ok` when a call that answers with a BOOL worked.
pub fn ok(result: i32, call: &'static str) -> Result<(), Fail> {
    if result == 0 { Err(last(call)) } else { Ok(()) }
}

/// Text as Windows wants it: UTF-16 with a zero at the end.
pub fn wide(text: impl AsRef<std::ffi::OsStr>) -> Vec<u16> {
    text.as_ref().encode_wide().chain(Some(0)).collect()
}

/// Text from a zero-terminated buffer.
pub fn narrow(text: &[u16]) -> String {
    let end = text.iter().position(|unit| *unit == 0).unwrap_or(text.len());
    String::from_utf16_lossy(&text[..end])
}

/// A handle that is closed when it goes out of use.
pub struct Owned(HANDLE);

// SAFETY: a kernel handle may be used from any thread.
unsafe impl Send for Owned {}
// SAFETY: as above; the kernel does its own locking.
unsafe impl Sync for Owned {}

impl Owned {
    pub fn new(handle: HANDLE, call: &'static str) -> Result<Owned, Fail> {
        if handle.is_null() || handle == INVALID_HANDLE_VALUE { Err(last(call)) } else { Ok(Owned(handle)) }
    }
    pub fn raw(&self) -> HANDLE {
        self.0
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        // SAFETY: ours, and closed once.
        unsafe { CloseHandle(self.0) };
    }
}

/// Reads and writes a pipe. An end of the other side reads as the end of the data.
pub struct Pipe<'a>(pub &'a Owned);

impl Read for Pipe<'_> {
    fn read(&mut self, into: &mut [u8]) -> io::Result<usize> {
        let mut got = 0u32;
        let size = u32::try_from(into.len()).unwrap_or(u32::MAX);
        // SAFETY: the buffer is valid for `size` bytes, and the handle isn't overlapped.
        let result = unsafe { ReadFile(self.0.raw(), into.as_mut_ptr(), size, &mut got, null_mut()) };
        if result == 0 {
            const BROKEN_PIPE: i32 = 109;
            let error = io::Error::last_os_error();
            return if error.raw_os_error() == Some(BROKEN_PIPE) { Ok(0) } else { Err(error) };
        }
        Ok(got as usize)
    }
}

impl Write for Pipe<'_> {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        let mut sent = 0u32;
        let size = u32::try_from(bytes.len()).unwrap_or(u32::MAX);
        // SAFETY: the buffer is valid for `size` bytes, and the handle isn't overlapped.
        ok(unsafe { WriteFile(self.0.raw(), bytes.as_ptr(), size, &mut sent, null_mut()) }, "WriteFile")?;
        Ok(sent as usize)
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Pipe<'_> {
    /// Waits until the other side has read everything, so an answer isn't lost with the connection.
    pub fn drain(&self) {
        // SAFETY: a valid handle.
        unsafe { FlushFileBuffers(self.0.raw()) };
    }
}

/// Who may use something, from Windows' text form (SDDL).
pub struct Access(PSECURITY_DESCRIPTOR);

impl Access {
    pub fn new(sddl: &str) -> Result<Access, Fail> {
        let text = wide(sddl);
        let mut found = null_mut();
        // SAFETY: a terminated string and a place for the result.
        ok(
            unsafe {
                ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    text.as_ptr(), SDDL_REVISION_1, &mut found, null_mut(),
                )
            },
            "ConvertStringSecurityDescriptor",
        )?;
        Ok(Access(found))
    }
    pub fn raw(&self) -> PSECURITY_DESCRIPTOR {
        self.0
    }
    /// For a call that makes something; what it makes isn't inherited by other programs.
    pub fn attributes(&self) -> SECURITY_ATTRIBUTES {
        SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: self.0,
            bInheritHandle: 0,
        }
    }
}

impl Drop for Access {
    fn drop(&mut self) {
        // SAFETY: Windows allocated it for us with LocalAlloc.
        unsafe { LocalFree(self.0.cast()) };
    }
}

/// Before anything else: no pop-ups when something fails, and no copy of the
/// memory (which could hold a PIN) in Windows' error reports.
pub fn keep_faults_quiet() {
    use windows_sys::Win32::System::Diagnostics::Debug::{
        SetErrorMode, SEM_FAILCRITICALERRORS, SEM_NOGPFAULTERRORBOX,
    };
    use windows_sys::Win32::System::ErrorReporting::{WerSetFlags, WER_FAULT_REPORTING_FLAG_NOHEAP};
    // SAFETY: plain flags.
    unsafe {
        SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
        WerSetFlags(WER_FAULT_REPORTING_FLAG_NOHEAP);
    }
}
