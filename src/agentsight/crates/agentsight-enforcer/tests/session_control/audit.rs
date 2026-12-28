//! Exercise the holder's audit stream across policy changes and worker outages.
use super::*;
use agentsight_enforcer::session_control::SessionExecution;

fn denial(policy: &SessionPolicyRequest) -> SessionAuditEvent {
    SessionAuditEvent {
        sequence: 0,
        registration_id: Some(policy.registration_id),
        authorization_id: None,
        session_key: None,
        identity_digest: policy.session_key.digest().unwrap(),
        security_version: policy.security_version,
        timestamp_ns: "123".into(),
        kernel_pid: 42,
        kernel_tid: 43,
        operation: 1,
        reason: 3,
        source: 1,
    }
}

fn page(holder: &mut dyn SessionExecution, after_sequence: u64) -> SessionAuditPage {
    let response = holder
        .execute(SessionOperation::GetAudit {
            after_sequence,
            limit: 64,
        })
        .unwrap();
    let SessionResponse::Audit(page) = response else {
        panic!("expected an audit page");
    };
    page
}

#[test]
fn delayed_denial_keeps_the_kernel_version_and_requires_both_identity_keys() {
    let (mut holder, instance) = setup();
    let mut policy = request(&instance, "session");
    apply(&mut holder, &policy).unwrap();
    let old = denial(&policy);
    policy.expected_version = 1;
    policy.security_version = 2;
    apply(&mut holder, &policy).unwrap();

    let mut foreign = old.clone();
    foreign.registration_id = Some(Uuid::new_v4());
    let unknown = denial(&request(&instance, "other"));
    holder.kernel_mut().pending = vec![old.clone(), foreign, unknown];
    holder.tick();
    let audit = page(&mut holder, 0);
    assert!(audit.audit_ready);
    assert_eq!(audit.events.len(), 3);
    assert_eq!(
        audit.events[0],
        SessionAuditEvent {
            authorization_id: Some(policy.authorization_id),
            session_key: Some(policy.session_key),
            sequence: 1,
            ..old
        }
    );
    for event in &audit.events[1..] {
        assert_eq!(event.authorization_id, None);
        assert_eq!(event.session_key, None);
    }
}

#[test]
fn bounded_history_reports_loss_and_resumes_at_the_last_delivered_event() {
    let (mut holder, instance) = setup();
    let event = denial(&request(&instance, "session"));
    let empty = page(&mut holder, 0);
    assert_eq!((empty.oldest_sequence, empty.next_sequence), (1, 0));
    assert!(!empty.history_lost);
    holder.kernel_mut().pending = vec![event.clone(); 128];
    holder.tick();
    holder.kernel_mut().pending.push(event);
    let first = page(&mut holder, 0);
    assert!(first.history_lost);
    assert_eq!((first.oldest_sequence, first.next_sequence), (2, 65));
    let second = page(&mut holder, first.next_sequence);
    assert!(!second.history_lost);
    assert_eq!(second.next_sequence, 129);
    let delivered = first
        .events
        .iter()
        .chain(&second.events)
        .map(|event| event.sequence);
    assert!(delivered.eq(2..=129));
    let end = page(&mut holder, second.next_sequence);
    assert!(end.events.is_empty());
    assert_eq!(end.next_sequence, 129);
    for (after_sequence, limit) in [(130, 1), (0, 0), (0, 65)] {
        let error = holder
            .dispatch(SessionOperation::GetAudit {
                after_sequence,
                limit,
            })
            .unwrap_err();
        assert_eq!(error.code, "invalid_request");
    }
}

#[test]
fn audit_failures_remain_visible_after_recovery_without_releasing_protection() {
    let (mut holder, instance) = setup();
    let policy = request(&instance, "session");
    apply(&mut holder, &policy).unwrap();
    holder.kernel_mut().fail_read = true;
    holder.kernel_mut().audit_errors = 7;
    holder.tick();
    holder.kernel_mut().fail_read = false;
    holder.kernel_mut().fail_counter = true;
    holder.kernel_mut().pending = vec![denial(&policy); 129];
    holder.tick();
    holder.kernel_mut().fail_counter = false;
    holder.kernel_mut().audit_errors = 0;
    holder.kernel_mut().pending.push(denial(&policy));

    let recovered = page(&mut holder, 0);
    assert!(!recovered.audit_ready);
    assert_eq!((recovered.kernel_errors, recovered.read_errors), (7, 3));
    assert_eq!(recovered.events.len(), 1);
    assert_eq!(recovered.next_sequence, 1);
    assert!(SessionExecution::depends_on(
        &holder,
        instance.registration_id
    ));
    assert_eq!(
        get(&mut holder, policy.authorization_id).state,
        SessionPolicyState::Enforced
    );
}
