//! Shows the lock screen of this PC to Pocket Desk Agent and types the PIN there.
//!
//! Windows lets only its own LocalSystem account near the lock screen, so this
//! is the one part of the bot with full rights. It is kept as small as it can
//! be: four commands, no network, no files, no settings to change from outside.
//!
//! * `protocol` - the messages, and the PIN type that wipes itself.
//! * `rules`    - when a PIN may be typed, and how often. No Windows in there, so it's tested everywhere.
//! * `service`  - the Windows service: checks who asks, applies the rules.
//! * `screen`   - its second copy on the lock screen: takes the picture, presses the keys.
//! * `install`  - puts it on the PC and takes it off again (needs a Yes at the PC).

pub mod protocol;
pub mod rules;

#[cfg(windows)]
pub mod install;
#[cfg(windows)]
pub mod screen;
#[cfg(windows)]
pub mod service;
#[cfg(windows)]
pub mod session;
#[cfg(windows)]
pub mod win;
