//! The per-server in-flight limit and wait queue (spec §9.2).

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use tokio::sync::{OwnedSemaphorePermit, Semaphore};

/// The server cannot take the call now: every permit is taken and the wait
/// queue is full or the wait timed out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Overloaded;

/// A held in-flight slot; dropping it frees the slot.
#[derive(Debug)]
pub struct Permit(#[allow(dead_code)] OwnedSemaphorePermit);

/// `max_in_flight` permits and a FIFO wait queue of `queue_capacity` calls
/// (tokio's semaphore queues waiters first in, first out).
#[derive(Debug)]
pub struct Gate {
    permits: Arc<Semaphore>,
    max_in_flight: usize,
    queue_capacity: usize,
    waiting: AtomicUsize,
}

/// Counts one waiting call and uncounts it when the wait ends, however it ends
/// (a dropped future included).
struct Waiting<'a>(&'a AtomicUsize);

impl Drop for Waiting<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

impl Gate {
    pub fn new(max_in_flight: u32, queue_capacity: u32) -> Self {
        let max_in_flight = max_in_flight as usize;
        Self {
            permits: Arc::new(Semaphore::new(max_in_flight)),
            max_in_flight,
            queue_capacity: queue_capacity as usize,
            waiting: AtomicUsize::new(0),
        }
    }

    /// A permit at once if one is free; otherwise waits in the queue for at
    /// most `queue_timeout`. A full queue refuses without waiting.
    pub async fn acquire(&self, queue_timeout: Duration) -> Result<Permit, Overloaded> {
        if let Ok(permit) = Arc::clone(&self.permits).try_acquire_owned() {
            return Ok(Permit(permit));
        }
        let before = self.waiting.fetch_add(1, Ordering::AcqRel);
        let _waiting = Waiting(&self.waiting);
        if before >= self.queue_capacity {
            return Err(Overloaded);
        }
        match tokio::time::timeout(queue_timeout, Arc::clone(&self.permits).acquire_owned()).await {
            Ok(Ok(permit)) => Ok(Permit(permit)),
            _ => Err(Overloaded),
        }
    }

    /// Calls holding a permit.
    pub fn in_flight(&self) -> usize {
        self.max_in_flight - self.permits.available_permits()
    }

    /// Calls waiting for a permit.
    pub fn queue_depth(&self) -> usize {
        self.waiting.load(Ordering::Acquire)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const MS5: Duration = Duration::from_millis(5);

    #[tokio::test(start_paused = true)]
    async fn calls_beyond_max_in_flight_wait_and_a_full_queue_refuses_at_once() {
        let gate = Arc::new(Gate::new(1, 1));
        let held = gate.acquire(MS5).await.unwrap();
        assert_eq!(gate.in_flight(), 1);
        let waiter = {
            let gate = Arc::clone(&gate);
            tokio::spawn(async move { gate.acquire(MS5).await.map(|_| ()) })
        };
        tokio::task::yield_now().await;
        assert_eq!(gate.queue_depth(), 1);
        // The queue holds one call: the next one is refused without waiting.
        assert_eq!(gate.acquire(MS5).await.unwrap_err(), Overloaded);
        // The queued call gives up after the queue timeout.
        assert_eq!(waiter.await.unwrap(), Err(Overloaded));
        assert_eq!(gate.queue_depth(), 0);
        drop(held);
        assert_eq!(gate.in_flight(), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn a_queue_of_zero_never_waits() {
        let gate = Gate::new(1, 0);
        let _held = gate.acquire(MS5).await.unwrap();
        assert_eq!(gate.acquire(MS5).await.unwrap_err(), Overloaded);
    }

    #[tokio::test(start_paused = true)]
    async fn the_queue_is_first_in_first_out() {
        let gate = Arc::new(Gate::new(1, 4));
        let held = gate.acquire(Duration::from_secs(1)).await.unwrap();
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        for n in 0..3 {
            let (gate, tx) = (Arc::clone(&gate), tx.clone());
            tokio::spawn(async move {
                let permit = gate.acquire(Duration::from_secs(1)).await.unwrap();
                tx.send(n).unwrap();
                drop(permit);
            });
            tokio::task::yield_now().await;
        }
        drop(held);
        let mut order = Vec::new();
        for _ in 0..3 {
            order.push(rx.recv().await.unwrap());
        }
        assert_eq!(order, [0, 1, 2]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_waiter_that_is_dropped_leaves_the_queue() {
        let gate = Arc::new(Gate::new(1, 2));
        let _held = gate.acquire(MS5).await.unwrap();
        let waiter = {
            let gate = Arc::clone(&gate);
            tokio::spawn(async move { gate.acquire(Duration::from_secs(60)).await.map(|_| ()) })
        };
        tokio::task::yield_now().await;
        assert_eq!(gate.queue_depth(), 1);
        waiter.abort();
        let _ = waiter.await;
        assert_eq!(gate.queue_depth(), 0);
    }
}
