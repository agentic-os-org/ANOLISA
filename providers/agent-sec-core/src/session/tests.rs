#[path = "../../tests/support/session_dir.rs"]
mod session_dir;
use super::*;
use session_dir::SessionDir;
use std::cell::Cell;

fn start() -> Value {
    json!({"name":"session.start", "session_id":"one", "cwd":"/workspace",
           "agent":{"adapter":"qwenpaw", "binding_id":"app", "instance_id":"first"},
           "native":{"session_epoch":"epoch"}})
}

fn identity() -> Value {
    json!({"instance":{"instance_id":"first"},
        "session":{"binding_generation":"binding"}})
}

// Expire the injected budget only after the prepared snapshot exists, or
// immediately after a daemon acknowledgement. No filesystem timing assumptions.
#[test]
fn expiration_before_publication_leaves_no_active_slot() {
    for (notify_daemon, expire_at_rename) in [(false, true), (true, false), (true, true)] {
        let dir = SessionDir::new();
        let path = dir.path().join("sessions");
        let config = Session {
            registry_path: path.clone(),
            notify_daemon,
        };
        let acknowledged = Cell::new(false);
        let remaining = || {
            let prepared = dir.path().read_dir().unwrap().any(|entry| {
                let file = entry.unwrap().path();
                file != path && file != path.with_added_extension("lock")
            });
            if (!notify_daemon || acknowledged.get()) && (!expire_at_rename || prepared) {
                return Err("deadline_exceeded");
            }
            Ok(Duration::from_secs(1))
        };
        assert_eq!(
            bind(&config, &start(), &identity(), remaining, |_| {
                acknowledged.set(true);
                Ok(())
            }),
            Err("deadline_exceeded")
        );
        assert_eq!(acknowledged.get(), notify_daemon);
        if notify_daemon {
            let row = &Registry::load(&path).unwrap().sessions["first\0one"];
            assert!(row.pending && !row.active);
            assert_eq!(row.slot, 1);
        } else {
            assert!(!path.exists());
        }
        // Replay both a timed-out start and a committed one whose reply was lost.
        for _ in 0..2 {
            assert_eq!(
                bind(
                    &config,
                    &start(),
                    &identity(),
                    || Ok(Duration::from_secs(1)),
                    |_| Ok(())
                ),
                Ok("session_bound")
            );
        }
        let registry = Registry::load(&path).unwrap();
        let row = &registry.sessions["first\0one"];
        assert!(row.active && !row.pending);
        assert_eq!((row.slot, registry.next_slot), (1, 2));
    }
}
