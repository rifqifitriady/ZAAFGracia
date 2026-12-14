//! The plugin executor: a bounded pool of Lua worker threads.

use std::fmt;
use std::sync::Arc;
use std::sync::atomic::{AtomicU8, Ordering};
use std::time::{Duration, Instant};

use serde_json::Value as Json;
use tokio::sync::oneshot;

use crate::bundle::Bundle;
use crate::input::PluginInput;
use crate::output::{HeaderMutation, OutputError};
use crate::pool::{Pool, Worker};
use crate::sandbox::PluginState;

/// Pool sizing from `spec.lua_executor`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ExecutorConfig {
    pub threads: usize,
    pub queue_capacity: usize,
    pub queue_timeout: Duration,
}

/// Why an invocation produced no mutations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginFailure {
    /// The queue was full, the call waited past the queue timeout, or the
    /// executor is shut down. The script did not run.
    Overloaded,
    /// The instruction budget, deadline or memory limit was hit, a library
    /// call was refused as too costly, or the worker did not answer in time.
    Budget,
    /// The script raised an error (or its worker failed).
    Error,
    /// The script returned something that is not a valid result.
    InvalidOutput(OutputError),
}

type CallResult = Result<Vec<HeaderMutation>, PluginFailure>;

/// Time allowed, beyond the queue timeout and the execution deadline, for a
/// worker to answer before `PluginCall::result` gives up on it.
pub const ANSWER_SLACK: Duration = Duration::from_millis(100);

/// Time allowed, beyond the queue timeout and the longest execution
/// deadline, for the threads to finish on shutdown before they are detached.
pub const SHUTDOWN_SLACK: Duration = Duration::from_secs(1);

/// Life of a job. The worker moves it from `QUEUED` to `RUNNING`, a caller
/// that stopped waiting for a queued job moves it to `EXPIRED`; whichever
/// comes first wins, so a job answered as overloaded never runs.
const QUEUED: u8 = 0;
const RUNNING: u8 = 1;
const EXPIRED: u8 = 2;

struct Job {
    bundle: usize,
    input: PluginInput,
    config: Arc<Json>,
    state: Arc<AtomicU8>,
    reply: oneshot::Sender<CallResult>,
}

/// One worker: a Lua state for every bundle, used only by this thread.
struct LuaWorker {
    states: Vec<PluginState>,
}

impl Worker<Job> for LuaWorker {
    fn run(&mut self, job: Job) {
        let started =
            job.state
                .compare_exchange(QUEUED, RUNNING, Ordering::SeqCst, Ordering::SeqCst);
        if started.is_err() || job.reply.is_closed() {
            return; // the caller already gave up on it
        }
        let result = match self.states.get(job.bundle) {
            Some(state) => state.invoke(&job.input, &job.config),
            None => Err(PluginFailure::Error),
        };
        let _ = job.reply.send(result);
    }

    fn expire(&mut self, job: Job) {
        let _ = job.reply.send(Err(PluginFailure::Overloaded));
    }
}

/// Runs plugin invocations on dedicated threads. Request handlers never run
/// Lua themselves: they submit a call and await its result.
pub struct LuaExecutor {
    pool: Pool<Job>,
    bundles: usize,
    queue_timeout: Duration,
    /// Execution deadline of each bundle.
    deadlines: Vec<Duration>,
}

impl fmt::Debug for LuaExecutor {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LuaExecutor")
            .field("bundles", &self.bundles)
            .finish_non_exhaustive()
    }
}

impl LuaExecutor {
    /// Builds one Lua state per bundle for each of `config.threads` workers,
    /// then starts the threads (`lua-0`, `lua-1`, ...). Bundle indexes in
    /// `call` refer to positions in `bundles`.
    pub fn start(config: ExecutorConfig, bundles: &[Bundle]) -> Result<Self, String> {
        let mut workers = Vec::with_capacity(config.threads);
        for _ in 0..config.threads.max(1) {
            let states = bundles
                .iter()
                .map(PluginState::new)
                .collect::<mlua::Result<Vec<_>>>()
                .map_err(|_| "a plugin bundle could not be prepared".to_string())?;
            workers.push(LuaWorker { states });
        }
        let deadlines: Vec<_> = bundles
            .iter()
            .map(|b| Duration::from_millis(b.manifest.limits.max_execution_ms))
            .collect();
        let longest = deadlines.iter().max().copied().unwrap_or_default();
        let join_timeout = config.queue_timeout + longest + SHUTDOWN_SLACK;
        let pool = Pool::start(
            "lua",
            workers,
            config.queue_capacity,
            config.queue_timeout,
            join_timeout,
        )
        .map_err(|e| format!("cannot start the Lua executor: {}", e.kind()))?;
        Ok(Self {
            pool,
            bundles: bundles.len(),
            queue_timeout: config.queue_timeout,
            deadlines,
        })
    }

    /// Closes the queue, lets queued and running invocations finish (each is
    /// bounded by its budget), then joins the threads. Dropping the executor
    /// does the same; this makes the wait explicit. The wait is bounded by
    /// the queue timeout plus the longest execution deadline plus
    /// `SHUTDOWN_SLACK`: a thread still busy after that is detached and a
    /// warning is printed on stderr. Blocking: do not call it on an async
    /// runtime thread.
    pub fn shutdown(self) {
        drop(self);
    }

    /// Invocations queued and waiting for a worker thread.
    pub fn queue_depth(&self) -> usize {
        self.pool.depth()
    }

    /// Queues one invocation. Never blocks; a full queue makes the returned
    /// call fail with `Overloaded` without running anything.
    pub fn call(&self, bundle: usize, input: PluginInput, config: Arc<Json>) -> PluginCall {
        let (reply, receiver) = oneshot::channel();
        let state = Arc::new(AtomicU8::new(QUEUED));
        let job = Job {
            bundle,
            input,
            config,
            state: Arc::clone(&state),
            reply,
        };
        let queue_deadline = Instant::now() + self.queue_timeout;
        let deadline = self.deadlines.get(bundle).copied().unwrap_or_default();
        match self.pool.submit(job) {
            Ok(()) => PluginCall(Some(Pending {
                receiver,
                state,
                queue_deadline,
                answer_deadline: queue_deadline + deadline + ANSWER_SLACK,
            })),
            Err(_) => PluginCall(None),
        }
    }
}

/// A submitted invocation.
pub struct PluginCall(Option<Pending>);

struct Pending {
    receiver: oneshot::Receiver<CallResult>,
    state: Arc<AtomicU8>,
    /// When the job must have started.
    queue_deadline: Instant,
    /// When the worker must have answered.
    answer_deadline: Instant,
}

impl PluginCall {
    /// Waits for the worker's answer without blocking the async runtime,
    /// and never longer than the queue timeout plus the bundle's execution
    /// deadline plus `ANSWER_SLACK`:
    ///
    /// - a call still queued at the queue timeout is answered `Overloaded`
    ///   here and will not run, even if no worker is free to expire it;
    /// - a call whose worker has not answered by the end is answered
    ///   `Budget`.
    ///
    /// Needs a Tokio runtime with the time driver enabled.
    pub async fn result(self) -> CallResult {
        let Some(mut call) = self.0 else {
            return Err(PluginFailure::Overloaded);
        };
        let queue_deadline = tokio::time::Instant::from_std(call.queue_deadline);
        if let Ok(answer) = tokio::time::timeout_at(queue_deadline, &mut call.receiver).await {
            return answer.unwrap_or(Err(PluginFailure::Error));
        }
        let expired =
            call.state
                .compare_exchange(QUEUED, EXPIRED, Ordering::SeqCst, Ordering::SeqCst);
        if expired.is_ok() {
            return Err(PluginFailure::Overloaded);
        }
        let answer_deadline = tokio::time::Instant::from_std(call.answer_deadline);
        match tokio::time::timeout_at(answer_deadline, &mut call.receiver).await {
            Ok(answer) => answer.unwrap_or(Err(PluginFailure::Error)),
            Err(_) => Err(PluginFailure::Budget),
        }
    }

    /// Blocking variant for threads outside an async runtime (tests, tools).
    /// It waits for the worker without a time limit.
    pub fn blocking_result(self) -> CallResult {
        match self.0 {
            Some(call) => call
                .receiver
                .blocking_recv()
                .unwrap_or(Err(PluginFailure::Error)),
            None => Err(PluginFailure::Overloaded),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::Limits;

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap()
    }

    /// A call whose job is in `state`; the returned sender stands in for the
    /// worker, which never answers unless the test makes it.
    fn pending(state: u8) -> (PluginCall, oneshot::Sender<CallResult>, Arc<AtomicU8>) {
        let (reply, receiver) = oneshot::channel();
        let state = Arc::new(AtomicU8::new(state));
        let now = Instant::now();
        let call = PluginCall(Some(Pending {
            receiver,
            state: Arc::clone(&state),
            queue_deadline: now + Duration::from_millis(20),
            answer_deadline: now + Duration::from_millis(40),
        }));
        (call, reply, state)
    }

    /// Waits for `call` with an outer bound, so a call that never gives up
    /// fails the test instead of hanging it.
    fn wait(call: PluginCall) -> CallResult {
        runtime()
            .block_on(async { tokio::time::timeout(Duration::from_secs(30), call.result()).await })
            .expect("result() must give up by itself")
    }

    fn job(state: &Arc<AtomicU8>) -> (Job, oneshot::Receiver<CallResult>) {
        let (reply, receiver) = oneshot::channel();
        let job = Job {
            bundle: 0,
            input: PluginInput::new("GET", "/", "r", "req-1", []),
            config: Arc::new(Json::Null),
            state: Arc::clone(state),
            reply,
        };
        (job, receiver)
    }

    fn worker() -> LuaWorker {
        let limits = Limits {
            max_instructions: 100_000,
            max_memory_bytes: 8 * 1024 * 1024,
            max_execution_ms: 10,
        };
        let script = "return { before_upstream = function() return {} end }";
        LuaWorker {
            states: vec![PluginState::with_limits("t", script, limits).unwrap()],
        }
    }

    #[test]
    fn the_executor_can_be_shared_between_request_handlers() {
        fn shareable<T: Send + Sync>() {}
        shareable::<LuaExecutor>();
        shareable::<PluginCall>();
    }

    #[test]
    fn a_call_still_queued_at_the_queue_timeout_is_overloaded_and_never_runs() {
        let (call, _worker_side, state) = pending(QUEUED);
        assert_eq!(wait(call), Err(PluginFailure::Overloaded));
        assert_eq!(state.load(Ordering::SeqCst), EXPIRED);
        // When a worker reaches the job later, it neither runs nor answers it.
        let (job, mut answer) = job(&state);
        worker().run(job);
        assert_eq!(answer.try_recv(), Err(oneshot::error::TryRecvError::Closed));
    }

    #[test]
    fn a_worker_that_never_answers_is_given_up_on() {
        let (call, _worker_side, _) = pending(RUNNING);
        assert_eq!(wait(call), Err(PluginFailure::Budget));
    }

    #[test]
    fn an_answer_in_time_is_returned() {
        let (call, worker_side, _) = pending(RUNNING);
        worker_side.send(Ok(vec![])).unwrap();
        assert_eq!(wait(call), Ok(vec![]));
        // A queued job is run by the worker as usual.
        let state = Arc::new(AtomicU8::new(QUEUED));
        let (job, mut answer) = job(&state);
        worker().run(job);
        assert_eq!(answer.try_recv(), Ok(Ok(vec![])));
        assert_eq!(state.load(Ordering::SeqCst), RUNNING);
    }
}
