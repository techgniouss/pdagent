//! When the helper may do something, and how often a PIN may be tried.
//!
//! Windows itself asks for a phrase after three wrong PINs and for a restart
//! after more. A restart leaves nobody signed in and the bot not running, so
//! the helper stops after two, and only an unlock ends that.

use crate::protocol::Answer;

pub const MAX_TRIES: u32 = 2;

/// Wrong tries since the PC was last unlocked. Kept where only administrators can write.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Tries {
    pub count: u32,
    /// When the person signed in to Windows. Another time means a new sign-in at the PC.
    pub signed_in_at: i64,
}

impl Tries {
    /// The tries that still count for the session of now.
    pub fn now(self, facts: &Facts) -> Tries {
        let same = self.signed_in_at == facts.signed_in_at;
        let unlocked = facts.locked == Some(false);
        Tries { count: if same && !unlocked { self.count } else { 0 }, signed_in_at: facts.signed_in_at }
    }

    pub fn left(self) -> u32 {
        MAX_TRIES.saturating_sub(self.count)
    }

    pub fn one_more(self) -> Tries {
        Tries { count: self.count.saturating_add(1), ..self }
    }
}

/// What Windows says about the PC right now.
#[derive(Clone, Copy, Debug)]
pub struct Facts {
    /// None when Windows doesn't say.
    pub locked: Option<bool>,
    pub signed_in_at: i64,
    /// The person at the PC's screen is the one the helper was installed for.
    pub right_user: bool,
    /// The program that asks runs in the session at the PC's screen.
    pub asked_from_there: bool,
    pub turned_off: bool,
}

/// May the helper look at the lock screen or press a key there?
pub fn may_touch(facts: &Facts) -> Result<(), Answer> {
    if facts.turned_off {
        Err(Answer::TurnedOff)
    } else if !facts.right_user || !facts.asked_from_there {
        Err(Answer::OtherUser)
    } else {
        match facts.locked {
            Some(true) => Ok(()),
            Some(false) => Err(Answer::NotLocked),
            None => Err(Answer::NoAccess),
        }
    }
}

/// May a PIN be typed? `tries` are the stored ones.
pub fn may_type(facts: &Facts, tries: Tries) -> Result<(), Answer> {
    may_touch(facts)?;
    if tries.now(facts).left() == 0 {
        return Err(Answer::NoTriesLeft);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const LOCKED: Facts =
        Facts { locked: Some(true), signed_in_at: 5, right_user: true, asked_from_there: true, turned_off: false };

    #[test]
    fn only_the_locked_session_of_the_right_person_is_touched() {
        assert_eq!(may_touch(&LOCKED), Ok(()));
        for (facts, answer) in [
            (Facts { locked: Some(false), ..LOCKED }, Answer::NotLocked),
            (Facts { locked: None, ..LOCKED }, Answer::NoAccess),
            (Facts { right_user: false, ..LOCKED }, Answer::OtherUser),
            (Facts { asked_from_there: false, ..LOCKED }, Answer::OtherUser),
            (Facts { turned_off: true, ..LOCKED }, Answer::TurnedOff),
        ] {
            assert_eq!(may_touch(&facts), Err(answer));
            assert_eq!(may_type(&facts, Tries::default()), Err(answer));
        }
    }

    #[test]
    fn two_wrong_tries_are_the_end_until_somebody_unlocks_the_pc() {
        let first = Tries::default().now(&LOCKED).one_more();
        assert_eq!((may_type(&LOCKED, first), first.left()), (Ok(()), 1));
        let second = first.now(&LOCKED).one_more();
        assert_eq!((may_type(&LOCKED, second), second.left()), (Err(Answer::NoTriesLeft), 0));
        assert_eq!(second.one_more().left(), 0);
        // Unlocked, or signed in again after a restart.
        assert_eq!(second.now(&Facts { locked: Some(false), ..LOCKED }).count, 0);
        assert_eq!(may_type(&Facts { signed_in_at: 6, ..LOCKED }, second), Ok(()));
        // "Windows doesn't say" is no unlock.
        assert_eq!(second.now(&Facts { locked: None, ..LOCKED }).count, 2);
    }
}
