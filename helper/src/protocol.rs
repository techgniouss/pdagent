//! The messages between the bot, the service and its copy on the lock screen.
//!
//! A request is `command, length (2 bytes), data`; an answer is `result, length
//! (4 bytes), data`. Numbers are little-endian. The same messages go over both
//! pipes, so there is one parser to get right.

use std::io::{self, Read, Write};
use std::sync::atomic::{compiler_fence, Ordering};

/// Raised when an old bot and a new helper (or the other way round) can't understand each other.
pub const VERSION: u8 = 1;

pub const STATUS: u8 = 1;
pub const PICTURE: u8 = 2;
pub const WAKE: u8 = 3;
pub const PIN: u8 = 4;
pub const TURN_OFF: u8 = 5;

pub const MIN_PIN: usize = 4;
pub const MAX_PIN: usize = 64;
/// No command takes more, so a longer one is a mistake or an attack.
const MAX_REQUEST: usize = MAX_PIN;
const MAX_ANSWER: usize = 4 + 4096 * 4096 * 4;

/// What came of a request. The numbers are part of the protocol: never reuse one.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Answer {
    Done = 0,
    /// The PIN was typed and the PC is still locked.
    StillLocked = 1,
    NotLocked = 2,
    /// Two wrong tries; somebody has to unlock the PC there first.
    NoTriesLeft = 3,
    /// Someone other than the person who installed the helper is signed in, or asks.
    OtherUser = 4,
    TurnedOff = 5,
    /// Something else is in front of the lock screen, or Windows didn't let the helper in.
    /// Nothing was typed.
    NoAccess = 6,
    /// Not a request this version knows.
    BadRequest = 7,
}

impl Answer {
    pub fn from_code(code: u8) -> Option<Answer> {
        use Answer::*;
        [Done, StillLocked, NotLocked, NoTriesLeft, OtherUser, TurnedOff, NoAccess, BadRequest]
            .into_iter()
            .find(|answer| *answer as u8 == code)
    }
}

/// Bytes that are overwritten when they are no longer needed.
pub struct Secret(Vec<u8>);

impl Secret {
    pub fn new(size: usize) -> Secret {
        Secret(vec![0; size])
    }
    pub fn bytes(&self) -> &[u8] {
        &self.0
    }
    pub fn bytes_mut(&mut self) -> &mut [u8] {
        &mut self.0
    }
}

impl Drop for Secret {
    fn drop(&mut self) {
        wipe(&mut self.0);
    }
}

pub fn wipe(bytes: &mut [u8]) {
    for byte in bytes.iter_mut() {
        // SAFETY: a valid, exclusive reference. Volatile, or the compiler may leave it out.
        unsafe { std::ptr::write_volatile(byte, 0) };
    }
    compiler_fence(Ordering::SeqCst);
}

pub struct Request {
    pub command: u8,
    pub data: Secret,
}

impl Request {
    /// The PIN of a `PIN` request: digits only. Windows allows letters too, but they
    /// depend on the keyboard layout of the lock screen, and a wrong letter costs a try.
    pub fn pin(&self) -> Option<&[u8]> {
        let pin = self.data.bytes();
        let fits = (MIN_PIN..=MAX_PIN).contains(&pin.len()) && pin.iter().all(u8::is_ascii_digit);
        (self.command == PIN && fits).then_some(pin)
    }
}

/// The next request; None when the other side closed the pipe.
pub fn read_request(from: &mut impl Read) -> io::Result<Option<Request>> {
    let mut head = [0u8; 3];
    match from.read(&mut head[..1])? {
        0 => return Ok(None),
        _ => from.read_exact(&mut head[1..])?,
    }
    let size = usize::from(u16::from_le_bytes([head[1], head[2]]));
    if size > MAX_REQUEST {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut data = Secret::new(size);
    from.read_exact(data.bytes_mut())?;
    Ok(Some(Request { command: head[0], data }))
}

pub fn write_request(to: &mut impl Write, command: u8, data: &[u8]) -> io::Result<()> {
    let size = u16::try_from(data.len()).map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
    // One write, so the PIN isn't spread over several buffers, and this one is wiped.
    let mut whole = Secret::new(3 + data.len());
    whole.bytes_mut()[0] = command;
    whole.bytes_mut()[1..3].copy_from_slice(&size.to_le_bytes());
    whole.bytes_mut()[3..].copy_from_slice(data);
    to.write_all(whole.bytes())?;
    to.flush()
}

pub fn read_answer(from: &mut impl Read) -> io::Result<(Answer, Vec<u8>)> {
    let mut head = [0u8; 5];
    from.read_exact(&mut head)?;
    let size = u32::from_le_bytes([head[1], head[2], head[3], head[4]]) as usize;
    let answer = Answer::from_code(head[0]);
    match answer {
        Some(answer) if size <= MAX_ANSWER => {
            let mut data = vec![0; size];
            from.read_exact(&mut data)?;
            Ok((answer, data))
        }
        _ => Err(io::ErrorKind::InvalidData.into()),
    }
}

pub fn write_answer(to: &mut impl Write, answer: Answer, data: &[u8]) -> io::Result<()> {
    let size = u32::try_from(data.len()).map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
    let mut head = [answer as u8, 0, 0, 0, 0];
    head[1..].copy_from_slice(&size.to_le_bytes());
    to.write_all(&head)?;
    to.write_all(data)?;
    to.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(command: u8, data: &[u8]) -> Request {
        let mut wire = Vec::new();
        write_request(&mut wire, command, data).unwrap();
        read_request(&mut wire.as_slice()).unwrap().unwrap()
    }

    #[test]
    fn a_request_arrives_as_it_was_sent() {
        let got = request(PICTURE, &[0, 5]);
        assert_eq!((got.command, got.data.bytes()), (PICTURE, &[0u8, 5][..]));
        assert!(read_request(&mut [].as_slice()).unwrap().is_none());
    }

    #[test]
    fn only_digits_of_a_sensible_length_are_a_pin() {
        assert_eq!(request(PIN, b"0123").pin(), Some(&b"0123"[..]));
        assert!(request(PIN, &[b'7'; MAX_PIN]).pin().is_some());
        for wrong in [&b""[..], b"123", b"12a4", b"12 4", b"1234\r", "١٢٣٤".as_bytes()] {
            assert!(request(PIN, wrong).pin().is_none(), "{wrong:?}");
        }
        assert!(request(WAKE, b"1234").pin().is_none());
    }

    #[test]
    fn a_request_that_is_too_long_or_cut_off_is_refused() {
        assert!(read_request(&mut [PIN, 65, 0].as_slice()).is_err());
        assert!(read_request(&mut [PIN, 0xff, 0xff].as_slice()).is_err());
        assert!(read_request(&mut [PIN, 4].as_slice()).is_err());
        assert!(read_request(&mut [PIN, 4, 0, b'1'].as_slice()).is_err());
    }

    #[test]
    fn answers_come_back_and_nonsense_does_not() {
        let mut wire = Vec::new();
        write_answer(&mut wire, Answer::StillLocked, b"abc").unwrap();
        assert_eq!(read_answer(&mut wire.as_slice()).unwrap(), (Answer::StillLocked, b"abc".to_vec()));
        assert!(read_answer(&mut [99, 0, 0, 0, 0].as_slice()).is_err());
        assert!(read_answer(&mut [0, 0xff, 0xff, 0xff, 0xff].as_slice()).is_err());
        for code in 0..=7 {
            assert_eq!(Answer::from_code(code).unwrap() as u8, code);
        }
    }

    #[test]
    fn a_secret_is_wiped() {
        let mut bytes = *b"123456";
        wipe(&mut bytes);
        assert_eq!(bytes, [0; 6]);
    }
}
