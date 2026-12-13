//! The plugin executor: a bounded pool of Lua worker threads.

use std::fmt;
use std::sync::Arc;
use std::time::Duration;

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
    /// The instruction budget, deadline or memory limit was hit.
    Budget,
    /// The script raised an error (or its worker failed).
    Error,
    /// The script returned something that is not a valid result.
    InvalidOutput(OutputError),
}

type CallResult = Result<Vec<HeaderMutation>, PluginFailure>;

struct Job {
    bundle: usize,
    input: PluginInput,
    config: Arc<Json>,
    reply: oneshot::Sender<CallResult>,
}

/// One worker: a Lua state for every bundle, used only by this thread.
struct LuaWorker {
    states: Vec<PluginState>,
}

impl Worker<Job> for LuaWorker {
    fn run(&mut self, job: Job) {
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
        let pool = Pool::start("lua", workers, config.queue_capacity, config.queue_timeout)
            .map_err(|e| format!("cannot start the Lua executor: {}", e.kind()))?;
        Ok(Self {
            pool,
            bundles: bundles.len(),
        })
    }

    /// Closes the queue, lets queued and running invocations finish (each is
    /// bounded by its budget), then joins the threads. Dropping the executor
    /// does the same; this makes the wait explicit. Blocking: do not call it
    /// on an async runtime thread.
    pub fn shutdown(self) {
        drop(self);
    }

    /// Queues one invocation. Never blocks; a full queue makes the returned
    /// call fail with `Overloaded` without running anything.
    pub fn call(&self, bundle: usize, input: PluginInput, config: Arc<Json>) -> PluginCall {
        let (reply, receiver) = oneshot::channel();
        let job = Job {
            bundle,
            input,
            config,
            reply,
        };
        match self.pool.submit(job) {
            Ok(()) => PluginCall(Some(receiver)),
            Err(_) => PluginCall(None),
        }
    }
}

/// A submitted invocation.
pub struct PluginCall(Option<oneshot::Receiver<CallResult>>);

impl PluginCall {
    /// Waits for the worker's answer without blocking the async runtime.
    pub async fn result(self) -> CallResult {
        match self.0 {
            Some(receiver) => receiver.await.unwrap_or(Err(PluginFailure::Error)),
            None => Err(PluginFailure::Overloaded),
        }
    }

    /// Blocking variant for threads outside an async runtime (tests, tools).
    pub fn blocking_result(self) -> CallResult {
        match self.0 {
            Some(receiver) => receiver
                .blocking_recv()
                .unwrap_or(Err(PluginFailure::Error)),
            None => Err(PluginFailure::Overloaded),
        }
    }
}
