//! A fixed set of worker threads behind one bounded queue.
//!
//! `submit` never blocks: a full queue hands the job straight back. A job
//! that waited longer than the queue timeout is expired instead of run. On
//! drop the queue closes, queued jobs are still delivered (run or expired),
//! and the threads are joined, waiting at most the join timeout. A thread
//! still busy after that (a job that never ends) is detached with a warning
//! (through `set_detach_reporter`, else on stderr) instead of hanging the
//! caller; it ends by itself once its job returns and the queue is drained.

use std::io;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{Receiver, Sender, SyncSender, TrySendError, channel, sync_channel};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

/// Receives the name of a worker thread detached on drop and the join
/// timeout it outlived.
pub type DetachReporter = dyn Fn(&str, Duration) + Send + Sync;

static DETACH_REPORTER: OnceLock<Box<DetachReporter>> = OnceLock::new();

/// Sends the "worker detached" warning to `report` instead of stderr. The
/// first call wins. A pool is dropped on whichever thread releases it last
/// (in `gatewayd serve`, a reload or janitor thread), and a direct stderr
/// write there blocks while nobody reads stderr.
pub fn set_detach_reporter(report: Box<DetachReporter>) {
    let _ = DETACH_REPORTER.set(report);
}

fn report_detached(thread: &str, join_timeout: Duration) {
    match DETACH_REPORTER.get() {
        Some(report) => report(thread, join_timeout),
        None => eprintln!(
            "warning: worker thread {thread} did not stop within {} ms; detaching it",
            join_timeout.as_millis()
        ),
    }
}

pub(crate) trait Worker<J>: Send + 'static {
    /// Runs a job that was picked up in time.
    fn run(&mut self, job: J);
    /// Answers a job that waited longer than the queue timeout.
    fn expire(&mut self, job: J);
}

struct Queued<J> {
    job: J,
    enqueued: Instant,
}

pub(crate) struct Pool<J> {
    sender: Option<SyncSender<Queued<J>>>,
    threads: Vec<JoinHandle<()>>,
    /// Each thread sends its index here when it leaves its loop. (In a
    /// mutex only so that the pool is `Sync`; just `drop` reads it.)
    exited: Mutex<Receiver<usize>>,
    join_timeout: Duration,
    /// Jobs accepted by `submit` and not yet taken by a worker.
    depth: Arc<AtomicUsize>,
}

impl<J: Send + 'static> Pool<J> {
    /// One thread per worker, named `{name}-{index}`. `capacity` is the
    /// number of jobs that may wait; it must be at least 1. Dropping the
    /// pool waits at most `join_timeout` for the threads to finish.
    pub(crate) fn start<W: Worker<J>>(
        name: &str,
        workers: Vec<W>,
        capacity: usize,
        queue_timeout: Duration,
        join_timeout: Duration,
    ) -> io::Result<Self> {
        let (sender, receiver) = sync_channel::<Queued<J>>(capacity.max(1));
        let receiver = Arc::new(Mutex::new(receiver));
        let (exit_sender, exited) = channel();
        let depth = Arc::new(AtomicUsize::new(0));
        let mut pool = Self {
            depth: Arc::clone(&depth),
            sender: Some(sender),
            threads: Vec::with_capacity(workers.len()),
            exited: Mutex::new(exited),
            join_timeout,
        };
        for (i, worker) in workers.into_iter().enumerate() {
            let receiver = Arc::clone(&receiver);
            let exit = exit_sender.clone();
            let depth = Arc::clone(&depth);
            let handle = std::thread::Builder::new()
                .name(format!("{name}-{i}"))
                .spawn(move || work(worker, &receiver, queue_timeout, i, &exit, &depth))?;
            pool.threads.push(handle);
        }
        Ok(pool)
    }

    /// Queues `job`, or returns it when the queue is full or closed.
    pub(crate) fn submit(&self, job: J) -> Result<(), J> {
        let Some(sender) = &self.sender else {
            return Err(job);
        };
        let queued = Queued {
            job,
            enqueued: Instant::now(),
        };
        // Counted before the send, so a worker that takes the job at once
        // cannot decrement first and wrap the counter.
        self.depth.fetch_add(1, Ordering::SeqCst);
        match sender.try_send(queued) {
            Ok(()) => Ok(()),
            Err(TrySendError::Full(q) | TrySendError::Disconnected(q)) => {
                self.depth.fetch_sub(1, Ordering::SeqCst);
                Err(q.job)
            }
        }
    }

    /// Jobs waiting for a worker (not those running).
    pub(crate) fn depth(&self) -> usize {
        self.depth.load(Ordering::SeqCst)
    }
}

impl<J> Drop for Pool<J> {
    fn drop(&mut self) {
        self.sender.take();
        let deadline = Instant::now() + self.join_timeout;
        let exited = self.exited.lock().unwrap_or_else(|e| e.into_inner());
        let mut finished = vec![false; self.threads.len()];
        let mut waiting = self.threads.len();
        while waiting > 0 {
            let left = deadline.saturating_duration_since(Instant::now());
            match exited.recv_timeout(left) {
                Ok(i) => {
                    finished[i] = true;
                    waiting -= 1;
                }
                Err(_) => break, // timed out
            }
        }
        for (handle, finished) in self.threads.drain(..).zip(finished) {
            if finished || handle.is_finished() {
                // The thread has left its loop: joining it is immediate.
                let _ = handle.join();
            } else {
                report_detached(handle.thread().name().unwrap_or("?"), self.join_timeout);
            }
        }
    }
}

fn work<J, W: Worker<J>>(
    mut worker: W,
    receiver: &Mutex<Receiver<Queued<J>>>,
    timeout: Duration,
    index: usize,
    exit: &Sender<usize>,
    depth: &AtomicUsize,
) {
    loop {
        // Only the thread holding the lock waits in `recv`; the others wait
        // for the lock. Either way an idle worker takes the next job.
        let next = receiver.lock().unwrap_or_else(|e| e.into_inner()).recv();
        let Ok(queued) = next else {
            let _ = exit.send(index);
            return; // queue closed and drained
        };
        depth.fetch_sub(1, Ordering::SeqCst);
        if queued.enqueued.elapsed() > timeout {
            worker.expire(queued.job);
            continue;
        }
        // A panicking job drops its reply channel (the caller sees a
        // failure); the worker thread itself keeps serving.
        let _ = catch_unwind(AssertUnwindSafe(|| worker.run(queued.job)));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::RecvTimeoutError;

    /// Join timeout for pools whose jobs all end.
    const JOIN: Duration = Duration::from_secs(60);
    /// Generous bound for answers that should come at once.
    const ANSWER: Duration = Duration::from_secs(30);

    /// A job that announces it started, optionally blocks until released,
    /// then reports how it ended.
    struct Job {
        started: Option<Sender<()>>,
        release: Option<Receiver<()>>,
        done: Sender<&'static str>,
        panic: bool,
    }

    struct TestWorker;

    impl Worker<Job> for TestWorker {
        fn run(&mut self, job: Job) {
            if let Some(started) = job.started {
                let _ = started.send(());
            }
            if let Some(release) = job.release {
                let _ = release.recv();
            }
            if job.panic {
                panic!("job panicked");
            }
            let _ = job.done.send("ran");
        }

        fn expire(&mut self, job: Job) {
            let _ = job.done.send("expired");
        }
    }

    fn quick(done: &Sender<&'static str>) -> Job {
        Job {
            started: None,
            release: None,
            done: done.clone(),
            panic: false,
        }
    }

    /// A job that blocks its worker; returns (job, started, release).
    fn blocking(done: &Sender<&'static str>) -> (Job, Receiver<()>, Sender<()>) {
        let (started_tx, started_rx) = channel();
        let (release_tx, release_rx) = channel();
        let job = Job {
            started: Some(started_tx),
            release: Some(release_rx),
            done: done.clone(),
            panic: false,
        };
        (job, started_rx, release_tx)
    }

    #[test]
    fn a_full_queue_hands_the_job_back() {
        let pool = Pool::start("t", vec![TestWorker], 1, Duration::from_secs(60), JOIN).unwrap();
        let (done, results) = channel();
        let (running, started, release) = blocking(&done);
        assert!(pool.submit(running).is_ok());
        started.recv().unwrap(); // the only worker is now busy and the queue empty
        assert!(
            pool.submit(quick(&done)).is_ok(),
            "one job fits in the queue"
        );
        assert!(
            pool.submit(quick(&done)).is_err(),
            "a second waiting job is refused"
        );
        release.send(()).unwrap();
        assert_eq!(results.recv().unwrap(), "ran");
        assert_eq!(results.recv().unwrap(), "ran");
    }

    #[test]
    fn depth_counts_queued_jobs_not_running_ones() {
        let pool = Pool::start("t", vec![TestWorker], 4, Duration::from_secs(60), JOIN).unwrap();
        let (done, results) = channel();
        assert_eq!(pool.depth(), 0);
        let (running, started, release) = blocking(&done);
        assert!(pool.submit(running).is_ok());
        started.recv().unwrap(); // taken by the only worker: not queued
        assert_eq!(pool.depth(), 0);
        for queued in 1..=3 {
            assert!(pool.submit(quick(&done)).is_ok());
            assert_eq!(pool.depth(), queued);
        }
        release.send(()).unwrap();
        for _ in 0..4 {
            assert_eq!(results.recv_timeout(ANSWER), Ok("ran"));
        }
        assert_eq!(pool.depth(), 0);
    }

    #[test]
    fn a_refused_job_is_not_counted() {
        let pool = Pool::start("t", vec![TestWorker], 1, Duration::from_secs(60), JOIN).unwrap();
        let (done, results) = channel();
        let (running, started, release) = blocking(&done);
        assert!(pool.submit(running).is_ok());
        started.recv().unwrap();
        assert!(pool.submit(quick(&done)).is_ok());
        assert!(pool.submit(quick(&done)).is_err());
        assert_eq!(pool.depth(), 1);
        release.send(()).unwrap();
        for _ in 0..2 {
            results.recv_timeout(ANSWER).unwrap();
        }
    }

    #[test]
    fn a_job_that_waited_too_long_is_expired_not_run() {
        // The blocker is queued under the same timeout, so the timeout must
        // be long enough for even a slow, descheduled worker to take it
        // (it is not a measurement: the second job simply waits twice as long).
        let timeout = Duration::from_millis(500);
        let pool = Pool::start("t", vec![TestWorker], 4, timeout, JOIN).unwrap();
        let (done, results) = channel();
        let (blocker, started, release) = blocking(&done);
        assert!(pool.submit(blocker).is_ok());
        started.recv().unwrap();
        assert!(pool.submit(quick(&done)).is_ok());
        std::thread::sleep(timeout * 2); // the queued job waits past its timeout
        release.send(()).unwrap();
        assert_eq!(results.recv().unwrap(), "ran");
        assert_eq!(results.recv().unwrap(), "expired");
    }

    #[test]
    fn a_panicking_job_does_not_kill_the_worker() {
        let pool = Pool::start("t", vec![TestWorker], 4, Duration::from_secs(60), JOIN).unwrap();
        let (done, results) = channel();
        let (failed_tx, failed_rx) = channel::<&'static str>();
        let panicking = Job {
            started: None,
            release: None,
            done: failed_tx,
            panic: true,
        };
        assert!(pool.submit(panicking).is_ok());
        assert!(pool.submit(quick(&done)).is_ok());
        assert_eq!(results.recv_timeout(ANSWER), Ok("ran"));
        assert_eq!(
            failed_rx.recv_timeout(ANSWER),
            Err(RecvTimeoutError::Disconnected),
            "the panicked job's reply channel is dropped"
        );
    }

    #[test]
    fn drop_detaches_a_worker_that_never_finishes() {
        // The only test that detaches a worker, so it owns the reporter. The
        // pool is shared the way generations share an executor: releasing
        // one holder reports nothing; the last holder's drop joins (and
        // detaches the stuck worker).
        static DETACHED: Mutex<Vec<(String, Duration)>> = Mutex::new(Vec::new());
        set_detach_reporter(Box::new(|thread, timeout| {
            DETACHED.lock().unwrap().push((thread.to_string(), timeout));
        }));
        let (done, results) = channel();
        let (stuck, started, release) = blocking(&done);
        let (dropped_tx, dropped_rx) = channel();
        let dropper = std::thread::spawn(move || {
            let pool = Arc::new(
                Pool::start(
                    "t",
                    vec![TestWorker, TestWorker],
                    4,
                    Duration::from_secs(60),
                    Duration::from_millis(50),
                )
                .unwrap(),
            );
            let older = Arc::clone(&pool);
            assert!(pool.submit(stuck).is_ok());
            started.recv().unwrap();
            assert!(pool.submit(quick(&done)).is_ok());
            drop(older);
            assert!(
                DETACHED.lock().unwrap().is_empty(),
                "a holder that is not the last one joins nothing"
            );
            drop(pool);
            let _ = dropped_tx.send(());
        });
        assert_eq!(
            dropped_rx.recv_timeout(ANSWER),
            Ok(()),
            "dropping the pool must not wait for a stuck job"
        );
        dropper.join().unwrap();
        let detached = DETACHED.lock().unwrap().clone();
        assert_eq!(detached.len(), 1, "{detached:?}");
        // Either worker may have taken the stuck job.
        assert!(detached[0].0.starts_with("t-"), "{detached:?}");
        assert_eq!(detached[0].1, Duration::from_millis(50));
        assert_eq!(
            results.recv_timeout(ANSWER),
            Ok("ran"),
            "the healthy worker drained the queue"
        );
        // Let the detached thread finish.
        release.send(()).unwrap();
        assert_eq!(results.recv_timeout(ANSWER), Ok("ran"));
    }

    #[test]
    fn dropping_the_pool_delivers_queued_jobs_and_joins() {
        let (done, results) = channel();
        {
            let pool = Pool::start(
                "t",
                vec![TestWorker, TestWorker],
                8,
                Duration::from_secs(60),
                JOIN,
            )
            .unwrap();
            for _ in 0..5 {
                assert!(pool.submit(quick(&done)).is_ok());
            }
        }
        drop(done);
        assert_eq!(results.iter().count(), 5);
    }
}
