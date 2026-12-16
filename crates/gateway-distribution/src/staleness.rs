//! The staleness limit (C3 spec §10.6). The clock runs from the last message
//! the node received from the control plane on an answered stream (the
//! anchor); the limit is the serving revision's `max_stale_seconds`, 0 for
//! none. Every change republishes the deadline through `publish` (in
//! `gatewayd`, the serve gate), so a per-request check is one load and one
//! compare. `Monitor` logs `config_stale` / `config_fresh` once per change
//! and persists the anchor to `contact.v1` at most every 60 s.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use crate::client::{EventLevel, Events};
use crate::clock::Clock;

/// How often the anchor is written to `contact.v1` at most.
pub const PERSIST_EVERY_MS: i64 = 60_000;
/// How often the monitor looks at the deadline.
pub const MONITOR_TICK: Duration = Duration::from_secs(1);
/// The monitor thread's name.
pub const MONITOR_THREAD: &str = "managed-contact";

/// Where the deadline goes (the serve gate); `None` keeps it open.
pub type Publish = Box<dyn Fn(Option<Instant>) + Send + Sync>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Anchor {
    mono_ms: i64,
    wall_ms: i64,
}

#[derive(Debug, Default)]
struct Inner {
    limit_seconds: u64,
    anchor: Option<Anchor>,
}

/// `anchor + limit`, on the monotonic axis; `None` without a limit or an anchor.
pub fn deadline(anchor_mono_ms: Option<i64>, limit_seconds: u64) -> Option<i64> {
    if limit_seconds == 0 {
        return None;
    }
    let limit_ms = i64::try_from(limit_seconds.saturating_mul(1000)).unwrap_or(i64::MAX);
    anchor_mono_ms.map(|anchor| anchor.saturating_add(limit_ms))
}

/// True when a cached revision whose last contact was at `contact_wall_ms`
/// may still serve at `now_wall_ms` (spec §10.2 check 8).
pub fn fresh_at(contact_wall_ms: i64, now_wall_ms: i64, limit_seconds: u64) -> bool {
    let age = now_wall_ms.saturating_sub(contact_wall_ms).max(0);
    match deadline(Some(0), limit_seconds) {
        Some(limit_ms) => age < limit_ms,
        None => true,
    }
}

pub struct Staleness {
    clock: Arc<dyn Clock>,
    inner: Mutex<Inner>,
    publish: Publish,
}

impl Staleness {
    pub fn new(clock: Arc<dyn Clock>, publish: Publish) -> Self {
        Self {
            clock,
            inner: Mutex::new(Inner::default()),
            publish,
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Republishes the deadline; called with the lock held, so two changes
    /// never publish out of order.
    fn republish(&self, inner: &Inner) {
        let at = deadline(inner.anchor.map(|a| a.mono_ms), inner.limit_seconds);
        (self.publish)(at.map(|ms| self.clock.instant_at(ms)));
    }

    /// A message arrived from the control plane now.
    pub fn contact(&self) {
        let anchor = Anchor {
            mono_ms: self.clock.mono_ms(),
            wall_ms: self.clock.wall_ms(),
        };
        let mut inner = self.lock();
        inner.anchor = Some(anchor);
        self.republish(&inner);
    }

    /// After a restart: the persisted last contact. A time in the future is
    /// clamped to now; the return value is true when it was.
    pub fn restore(&self, wall_ms: i64) -> bool {
        let now_wall = self.clock.wall_ms();
        let skewed = wall_ms > now_wall;
        let wall_ms = wall_ms.min(now_wall);
        let anchor = Anchor {
            mono_ms: self.clock.mono_ms() - (now_wall - wall_ms),
            wall_ms,
        };
        let mut inner = self.lock();
        inner.anchor = Some(anchor);
        self.republish(&inner);
        skewed
    }

    /// The serving revision's limit; a new revision applies its own limit
    /// to the current anchor.
    pub fn set_limit(&self, seconds: u64) {
        let mut inner = self.lock();
        inner.limit_seconds = seconds;
        self.republish(&inner);
    }

    pub fn limit_seconds(&self) -> u64 {
        self.lock().limit_seconds
    }

    pub fn last_contact_wall_ms(&self) -> Option<i64> {
        self.lock().anchor.map(|a| a.wall_ms)
    }

    /// True when a revision with this limit may still serve now on this
    /// tracker's clock (spec §10.2 check 8, §10.6 "at startup"). Without
    /// any contact, a limited revision is stale.
    pub fn fresh_for(&self, limit_seconds: u64) -> bool {
        let contact = self.last_contact_wall_ms().unwrap_or(0);
        fresh_at(contact, self.clock.wall_ms(), limit_seconds)
    }

    /// Wall time at which the node turns stale, when a limit applies.
    pub fn stale_at_wall_ms(&self) -> Option<i64> {
        let inner = self.lock();
        deadline(inner.anchor.map(|a| a.wall_ms), inner.limit_seconds)
    }

    /// Milliseconds since the last contact.
    pub fn age_ms(&self) -> Option<i64> {
        let now = self.clock.mono_ms();
        self.lock().anchor.map(|a| (now - a.mono_ms).max(0))
    }

    pub fn is_stale(&self) -> bool {
        let now = self.clock.mono_ms();
        let inner = self.lock();
        deadline(inner.anchor.map(|a| a.mono_ms), inner.limit_seconds).is_some_and(|d| now >= d)
    }

    /// The `staleness` object of `/v1/status`.
    pub fn to_json(&self) -> Value {
        let stale = self.is_stale();
        let inner = self.lock();
        json!({
            "max_stale_seconds": inner.limit_seconds,
            "last_contact_at_ms": inner.anchor.map(|a| a.wall_ms),
            "stale_at_ms": deadline(inner.anchor.map(|a| a.wall_ms), inner.limit_seconds),
            "stale": stale,
        })
    }
}

/// What one `Persist` call did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Persisted {
    /// `contact.v1` now holds the anchor.
    Written,
    /// The write was tried and failed: retried at most every
    /// `PERSIST_EVERY_MS` (and always at shutdown).
    Failed,
    /// Nothing to write yet (nothing serves, plan decision 7, or no cache):
    /// no write was tried, and the next tick tries again.
    Skipped,
}

/// Writes the anchor to `contact.v1`.
pub type Persist = Box<dyn Fn(i64) -> Persisted + Send>;

/// One monitor step's memory: the last state logged, the last anchor
/// written and when a write last failed.
#[derive(Debug, Default)]
pub struct Watch {
    stale: bool,
    persisted_ms: Option<i64>,
    /// Monotonic time of the last write error, cleared by a write: a failing
    /// `Persist` is retried at most every `PERSIST_EVERY_MS`, not on every
    /// tick. A skipped write never sets it.
    failed_mono_ms: Option<i64>,
}

impl Watch {
    /// Logs a change of state once, and persists the anchor when it is at
    /// least `PERSIST_EVERY_MS` newer than the one written last, and no
    /// write failed in the last `PERSIST_EVERY_MS` (`force`: whenever it
    /// changed since the last write, at clean shutdown, however recent a
    /// failure).
    pub fn tick(&mut self, staleness: &Staleness, persist: &Persist, events: &Events, force: bool) {
        let stale = staleness.is_stale();
        if stale != self.stale {
            self.stale = stale;
            let fields = json!({
                "last_contact_at_ms": staleness.last_contact_wall_ms(),
                "max_stale_seconds": staleness.limit_seconds(),
            });
            if stale {
                events(EventLevel::Warn, "config_stale", fields);
            } else {
                events(EventLevel::Info, "config_fresh", fields);
            }
        }
        let Some(latest) = staleness.last_contact_wall_ms() else {
            return;
        };
        let due = match self.persisted_ms {
            None => true,
            Some(written) if force => latest != written,
            Some(written) => latest - written >= PERSIST_EVERY_MS,
        };
        let now = staleness.clock.mono_ms();
        let recent = self
            .failed_mono_ms
            .is_some_and(|at| now - at < PERSIST_EVERY_MS);
        if !due || (recent && !force) {
            return;
        }
        match persist(latest) {
            Persisted::Written => {
                self.persisted_ms = Some(latest);
                self.failed_mono_ms = None;
            }
            Persisted::Failed => self.failed_mono_ms = Some(now),
            Persisted::Skipped => {}
        }
    }
}

/// The `managed-contact` thread.
pub struct Monitor {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Monitor {
    pub fn spawn(
        staleness: Arc<Staleness>,
        persist: Persist,
        events: Events,
        tick: Duration,
    ) -> std::io::Result<Monitor> {
        let stop = Arc::new(AtomicBool::new(false));
        let stopping = Arc::clone(&stop);
        let thread = std::thread::Builder::new()
            .name(MONITOR_THREAD.into())
            .spawn(move || {
                let mut watch = Watch::default();
                loop {
                    let last = stopping.load(Ordering::SeqCst);
                    watch.tick(&staleness, &persist, &events, last);
                    if last {
                        return;
                    }
                    std::thread::park_timeout(tick);
                }
            })?;
        Ok(Monitor {
            stop,
            thread: Some(thread),
        })
    }

    /// Writes the anchor once more and ends the thread.
    pub fn shutdown(mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(thread) = self.thread.take() {
            thread.thread().unpark();
            let _ = thread.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::TestClock;

    type Seen = Arc<Mutex<Vec<(EventLevel, String, Value)>>>;

    fn sink() -> (Events, Seen) {
        let seen: Seen = Arc::new(Mutex::new(Vec::new()));
        let s = Arc::clone(&seen);
        (
            Arc::new(move |level, name, fields| {
                s.lock().unwrap().push((level, name.to_string(), fields))
            }),
            seen,
        )
    }

    fn staleness(clock: &Arc<TestClock>) -> (Arc<Staleness>, Arc<Mutex<Option<Instant>>>) {
        let published = Arc::new(Mutex::new(None));
        let p = Arc::clone(&published);
        let s = Staleness::new(
            Arc::clone(clock) as Arc<dyn Clock>,
            Box::new(move |at| *p.lock().unwrap() = at),
        );
        (Arc::new(s), published)
    }

    #[test]
    fn deadlines_need_a_limit_and_an_anchor() {
        assert_eq!(deadline(Some(5), 0), None);
        assert_eq!(deadline(None, 1800), None);
        assert_eq!(deadline(Some(5), 1800), Some(1_800_005));
        assert_eq!(deadline(Some(i64::MAX - 1), u64::MAX), Some(i64::MAX));
        assert!(fresh_at(0, 1_799_999, 1800));
        assert!(!fresh_at(0, 1_800_000, 1800));
        assert!(fresh_at(0, i64::MAX, 0));
        assert!(fresh_at(10, 0, 1800), "a future contact counts as age 0");
    }

    #[test]
    fn the_limit_runs_from_the_last_contact_and_a_message_reopens() {
        let clock = TestClock::new(1_000_000);
        let (s, published) = staleness(&clock);
        s.contact();
        assert!(!s.is_stale());
        assert_eq!(*published.lock().unwrap(), None, "no limit yet");
        s.set_limit(1800);
        assert_eq!(
            *published.lock().unwrap(),
            Some(clock.instant_at(1_800_000))
        );
        clock.advance(Duration::from_millis(1_799_999));
        assert!(!s.is_stale());
        clock.advance(Duration::from_millis(1));
        assert!(s.is_stale());
        assert_eq!(s.to_json()["stale"], true);
        assert_eq!(s.to_json()["stale_at_ms"], 1_000_000 + 1_800_000);
        s.contact();
        assert!(!s.is_stale());
        assert_eq!(
            *published.lock().unwrap(),
            Some(clock.instant_at(1_800_000 + 1_800_000))
        );
        s.set_limit(0);
        assert_eq!(*published.lock().unwrap(), None);
        assert_eq!(s.to_json()["stale_at_ms"], Value::Null);
    }

    #[test]
    fn a_restored_contact_keeps_its_age_and_a_future_one_is_clamped() {
        let clock = TestClock::new(10_000_000);
        let (s, _) = staleness(&clock);
        assert!(!s.restore(10_000_000 - 1_790_000));
        s.set_limit(1800);
        assert_eq!(s.age_ms(), Some(1_790_000));
        assert!(!s.is_stale());
        clock.advance(Duration::from_secs(10));
        assert!(s.is_stale());
        assert!(s.restore(99_000_000), "a future contact is clamped");
        assert_eq!(s.last_contact_wall_ms(), Some(clock.wall_ms()));
        assert_eq!(s.age_ms(), Some(0));
    }

    #[test]
    fn the_watch_logs_each_change_once_and_persists_at_most_every_minute() {
        let clock = TestClock::new(5_000_000);
        let (s, _) = staleness(&clock);
        let (events, seen) = sink();
        let written: Arc<Mutex<Vec<i64>>> = Arc::new(Mutex::new(Vec::new()));
        let w = Arc::clone(&written);
        let persist: Persist = Box::new(move |ms| {
            w.lock().unwrap().push(ms);
            Persisted::Written
        });
        let mut watch = Watch::default();
        watch.tick(&s, &persist, &events, false);
        assert!(written.lock().unwrap().is_empty(), "no contact yet");
        s.contact();
        s.set_limit(1800);
        watch.tick(&s, &persist, &events, false);
        clock.advance(Duration::from_secs(30));
        s.contact();
        watch.tick(&s, &persist, &events, false);
        clock.advance(Duration::from_secs(30));
        s.contact();
        watch.tick(&s, &persist, &events, false);
        assert_eq!(*written.lock().unwrap(), [5_000_000, 5_060_000]);
        clock.advance(Duration::from_secs(1800));
        watch.tick(&s, &persist, &events, false);
        watch.tick(&s, &persist, &events, false);
        s.contact();
        watch.tick(&s, &persist, &events, true);
        let names: Vec<String> = seen.lock().unwrap().iter().map(|e| e.1.clone()).collect();
        assert_eq!(names, ["config_stale", "config_fresh"]);
        let stale = &seen.lock().unwrap()[0];
        assert_eq!(stale.0, EventLevel::Warn);
        assert_eq!(stale.2["max_stale_seconds"], 1800);
        assert_eq!(stale.2["last_contact_at_ms"], 5_060_000);
        assert_eq!(
            written.lock().unwrap().last(),
            Some(&(5_060_000 + 1_800_000))
        );
    }

    #[test]
    fn a_failing_persist_is_retried_at_most_every_minute_and_at_shutdown() {
        let clock = TestClock::new(7_000_000);
        let (s, _) = staleness(&clock);
        let (events, _) = sink();
        let tried: Arc<Mutex<Vec<i64>>> = Arc::new(Mutex::new(Vec::new()));
        let t = Arc::clone(&tried);
        let persist: Persist = Box::new(move |ms| {
            t.lock().unwrap().push(ms);
            Persisted::Failed
        });
        let mut watch = Watch::default();
        s.contact();
        watch.tick(&s, &persist, &events, false);
        assert_eq!(*tried.lock().unwrap(), [7_000_000]);
        // One tick a second, with and without new contact: no retry flood.
        for second in 1..60 {
            clock.advance(Duration::from_secs(1));
            if second % 2 == 0 {
                s.contact();
            }
            watch.tick(&s, &persist, &events, false);
        }
        assert_eq!(tried.lock().unwrap().len(), 1, "retried within a minute");
        // A minute after the attempt: tried again, even with no new contact.
        clock.advance(Duration::from_secs(1));
        watch.tick(&s, &persist, &events, false);
        assert_eq!(*tried.lock().unwrap(), [7_000_000, 7_058_000]);
        watch.tick(&s, &persist, &events, false);
        assert_eq!(tried.lock().unwrap().len(), 2);
        // Shutdown always tries, however recent the last attempt.
        watch.tick(&s, &persist, &events, true);
        assert_eq!(*tried.lock().unwrap(), [7_000_000, 7_058_000, 7_058_000]);
    }

    #[test]
    fn a_skipped_persist_is_retried_on_the_next_tick() {
        // After a restart nothing serves yet: the write is skipped, not
        // failed, and the first tick after the node serves writes at once.
        let clock = TestClock::new(9_000_000);
        let (s, _) = staleness(&clock);
        let (events, _) = sink();
        let serving = Arc::new(AtomicBool::new(false));
        let written: Arc<Mutex<Vec<i64>>> = Arc::new(Mutex::new(Vec::new()));
        let (on, w) = (Arc::clone(&serving), Arc::clone(&written));
        let persist: Persist = Box::new(move |ms| {
            if !on.load(Ordering::SeqCst) {
                return Persisted::Skipped;
            }
            w.lock().unwrap().push(ms);
            Persisted::Written
        });
        let mut watch = Watch::default();
        assert!(!s.restore(9_000_000 - 3_600_000), "an old contact.v1");
        watch.tick(&s, &persist, &events, false);
        assert!(written.lock().unwrap().is_empty());
        clock.advance(Duration::from_secs(1));
        s.contact();
        serving.store(true, Ordering::SeqCst);
        watch.tick(&s, &persist, &events, false);
        assert_eq!(*written.lock().unwrap(), [9_001_000], "not written at once");
    }

    #[test]
    fn the_monitor_thread_persists_once_more_at_shutdown() {
        let clock = TestClock::new(1_000);
        let (s, _) = staleness(&clock);
        let (events, _) = sink();
        let written: Arc<Mutex<Vec<i64>>> = Arc::new(Mutex::new(Vec::new()));
        let w = Arc::clone(&written);
        s.contact();
        let monitor = Monitor::spawn(
            Arc::clone(&s),
            Box::new(move |ms| {
                w.lock().unwrap().push(ms);
                Persisted::Written
            }),
            events,
            Duration::from_secs(3600),
        )
        .unwrap();
        // The first tick writes the anchor at once.
        while written.lock().unwrap().is_empty() {
            std::thread::sleep(Duration::from_millis(5));
        }
        clock.advance(Duration::from_secs(5));
        s.contact();
        monitor.shutdown();
        assert_eq!(*written.lock().unwrap(), [1_000, 6_000]);
    }
}
