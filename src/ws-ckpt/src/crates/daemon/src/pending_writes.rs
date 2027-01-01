//! Keep metadata writes alive in the shutdown drain after their caller is cancelled.

use std::future::Future;
use tokio::sync::watch;
use tokio::task::JoinHandle;

tokio::task_local! {
    static WRITER: watch::Receiver<()>;
}

/// Per-daemon lifetime fence. Only receiver lifetimes matter, no values are sent.
pub(crate) struct WriteDrain(watch::Sender<()>);

impl WriteDrain {
    pub(crate) fn new() -> Self {
        Self(watch::Sender::new(()))
    }

    /// Register before spawning so even a task cancelled before its first poll
    /// holds a receiver until it is dropped. Child tasks must register separately.
    pub(crate) fn track<F: Future>(&self, task: F) -> impl Future<Output = F::Output> {
        WRITER.scope(self.0.subscribe(), task)
    }

    /// Call only after the listener has stopped accepting new connections and
    /// the scheduler has been told to stop. Every outstanding task and any
    /// blocking work it handed off must drop its receiver before the final flush.
    pub(crate) async fn wait(&self) {
        self.0.closed().await;
    }
}

/// Spawn cleanup that must outlive its cancelled caller. Capture the lifetime
/// fence before spawning, exactly like `spawn_blocking`, so shutdown waits for
/// both the async cleanup and any blocking work it starts.
pub(crate) fn spawn<F, T>(task: F) -> JoinHandle<T>
where
    F: Future<Output = T> + Send + 'static,
    T: Send + 'static,
{
    let receiver = WRITER.try_with(Clone::clone).ok();
    tokio::spawn(async move {
        let _receiver = receiver;
        task.await
    })
}

/// A dropped JoinHandle does not cancel a queued or running blocking operation.
/// Move the receiver into the closure before submission. Startup and the final
/// flush run outside a tracked producer and await their own writes directly.
pub(crate) fn spawn_blocking<F, T>(write: F) -> JoinHandle<T>
where
    F: FnOnce() -> T + Send + 'static,
    T: Send + 'static,
{
    let receiver = WRITER.try_with(Clone::clone).ok();
    tokio::task::spawn_blocking(move || {
        let _receiver = receiver;
        write()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::index_store;
    use std::{sync::mpsc, time::Duration};
    use ws_ckpt_common::SnapshotIndex;

    #[tokio::test]
    async fn aborting_a_handler_keeps_spawned_cleanup_in_shutdown_drain() {
        let writes = WriteDrain::new();
        let mut handlers = tokio::task::JoinSet::new();
        let (started, ready) = tokio::sync::oneshot::channel();
        let (release, gate) = tokio::sync::oneshot::channel();
        handlers.spawn(writes.track(async move {
            spawn(async move {
                started.send(()).unwrap();
                gate.await.unwrap();
            })
            .await
            .unwrap();
        }));
        ready.await.unwrap();
        handlers.abort_all();
        assert!(handlers
            .join_next()
            .await
            .unwrap()
            .unwrap_err()
            .is_cancelled());
        assert!(
            tokio::time::timeout(Duration::from_millis(20), writes.wait())
                .await
                .is_err()
        );
        release.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(1), writes.wait())
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn aborting_a_handler_cannot_release_a_running_write() {
        let writes = WriteDrain::new();
        let mut handlers = tokio::task::JoinSet::new();
        let (started, ready) = tokio::sync::oneshot::channel();
        let (release, gate) = mpsc::channel();
        handlers.spawn(writes.track(async move {
            spawn_blocking(move || {
                started.send(()).unwrap();
                gate.recv_timeout(Duration::from_secs(10)).unwrap();
            })
            .await
            .unwrap();
        }));
        ready.await.unwrap();
        handlers.abort_all();
        assert!(handlers
            .join_next()
            .await
            .unwrap()
            .unwrap_err()
            .is_cancelled());

        let early = tokio::select! {
            biased;
            _ = writes.wait() => true,
            _ = std::future::ready(()) => false,
        };
        release.send(()).unwrap();
        assert!(!early, "the blocking worker was still running");
        tokio::time::timeout(Duration::from_secs(5), writes.wait())
            .await
            .unwrap();
    }

    #[test]
    fn cancelled_index_writes_drain_before_final_flush() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .max_blocking_threads(1)
            .enable_time()
            .build()
            .unwrap();
        runtime.block_on(async {
            for durable in [false, true] {
                let dir = tempfile::tempdir().unwrap();
                let writes = WriteDrain::new();
                let old = SnapshotIndex::new("/old".into());
                let current = SnapshotIndex::new("/current".into());
                // Hold the only worker, then poll the real save exactly once.
                let (started, ready) = tokio::sync::oneshot::channel();
                let (release, gate) = mpsc::channel();
                let blocker = tokio::task::spawn_blocking(move || {
                    started.send(()).unwrap();
                    gate.recv_timeout(Duration::from_secs(10)).unwrap();
                });
                ready.await.unwrap();
                let operation = writes.track(async {
                    if durable {
                        index_store::save_durable(dir.path(), &old).await
                    } else {
                        index_store::save(dir.path(), &old).await
                    }
                });
                tokio::select! {
                    biased;
                    result = operation => panic!("blocked save returned {result:?}"),
                    _ = std::future::ready(()) => {}
                }

                // The handler future has been dropped but the writer is still queued.
                let early = tokio::select! {
                    biased;
                    _ = writes.wait() => true,
                    _ = std::future::ready(()) => false,
                };
                release.send(()).unwrap();
                blocker.await.unwrap();
                assert!(
                    !early,
                    "drain returned before the writer ran, durable={durable}"
                );
                tokio::time::timeout(Duration::from_secs(5), writes.wait())
                    .await
                    .unwrap();
                assert_eq!(
                    index_store::load(dir.path()).await.unwrap().workspace_path,
                    old.workspace_path
                );
                index_store::save(dir.path(), &current).await.unwrap();
                assert_eq!(
                    index_store::load(dir.path()).await.unwrap().workspace_path,
                    current.workspace_path
                );
            }
        });
    }
}
