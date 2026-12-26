impl<F: RuntimeFactory> TaskScheduler<F> {
    fn dispatch_brokered_acknowledgement(
        &mut self,
        actor_id: &ActorId,
        lease: &LeaseClaim,
        brokered: &BrokeredExecutionRef,
        acknowledgement: BrokeredRequestAcknowledgement,
        payload_digest: &Digest,
        prepared: BrokeredRuntimeDispatchRecord,
        now_ms: u64,
    ) -> Result<Option<SchedulerTick>, GatewayDaemonError> {
        if prepared.state != BrokeredRuntimeDispatchState::Prepared {
            return self
                .reject_replayed_brokered_dispatch(prepared, now_ms)
                .map(Some);
        }
        #[cfg(test)]
        if std::mem::take(&mut self.expire_lease_before_brokered_dispatch_start) {
            self.active
                .as_mut()
                .ok_or_else(no_active_run)?
                .lease_expires_at_ms = now_ms;
        }
        let dispatch_now_ms = refreshed_now_ms(now_ms)?;
        self.require_active_lease_time(dispatch_now_ms)?;
        let start_command = brokered_dispatch_command(
            actor_id,
            "start",
            BrokeredRuntimeDispatchKind::Acknowledgement,
            brokered,
            prepared.revision,
            dispatch_now_ms,
        )?;
        let started = match self.coordinator.store.start_brokered_runtime_dispatch(
            &start_command,
            BrokeredRuntimeDispatchKind::Acknowledgement,
            brokered,
            payload_digest,
            prepared.revision,
            lease,
        )? {
            LedgerOutcome::Applied(record) => record,
            LedgerOutcome::Replayed(record) => {
                return self
                    .reject_replayed_brokered_dispatch(record, now_ms)
                    .map(Some)
            }
        };
        let write = self
            .active
            .as_mut()
            .ok_or_else(no_active_run)?
            .handle
            .acknowledge_brokered_request(brokered, acknowledgement);
        #[cfg(test)]
        if std::mem::take(&mut self.expire_lease_after_brokered_dispatch_write) {
            self.active
                .as_mut()
                .ok_or_else(no_active_run)?
                .lease_expires_at_ms = dispatch_now_ms;
        }
        let post_write_now = {
            #[cfg(test)]
            if self.fail_brokered_post_write_clock {
                Err(GatewayDaemonError::Protocol(
                    "injected post-write clock failure".to_owned(),
                ))
            } else {
                refreshed_now_ms(dispatch_now_ms)
            }
            #[cfg(not(test))]
            refreshed_now_ms(dispatch_now_ms)
        };
        let dispatched_at_ms =
            match post_write_now.and_then(|ts| self.require_active_lease_time(ts).map(|()| ts)) {
                Ok(ts) => ts,
                Err(_) => {
                    return self
                        .fail_unknown_brokered_dispatch_with_time(
                            actor_id,
                            lease,
                            &started,
                            runtime_lost_error(
                                "brokered_acknowledgement_lease_lost",
                                "Runtime acknowledgement delivery lost its active lease",
                            )?,
                            dispatch_now_ms,
                            false,
                        )
                        .map(Some);
                }
            };
        if let Err(error) = write {
            return self
                .fail_unknown_brokered_dispatch(actor_id, lease, &started, error, dispatched_at_ms)
                .map(Some);
        }
        let complete_command = brokered_dispatch_command(
            actor_id,
            "complete",
            BrokeredRuntimeDispatchKind::Acknowledgement,
            brokered,
            started.revision,
            dispatched_at_ms,
        )?;
        match self.coordinator.store.complete_brokered_runtime_dispatch(
            &complete_command,
            BrokeredRuntimeDispatchKind::Acknowledgement,
            brokered,
            payload_digest,
            started.revision,
            lease,
        ) {
            Ok(LedgerOutcome::Applied(record))
                if record.state == BrokeredRuntimeDispatchState::Delivered =>
            {
                Ok(None)
            }
            Ok(LedgerOutcome::Applied(record)) | Ok(LedgerOutcome::Replayed(record)) => self
                .reject_replayed_brokered_dispatch(record, dispatched_at_ms)
                .map(Some),
            Err(_) => self
                .fail_unknown_brokered_dispatch(
                    actor_id,
                    lease,
                    &started,
                    runtime_lost_error(
                        "brokered_acknowledgement_receipt_unknown",
                        "Runtime accepted an acknowledgement whose receipt could not be persisted",
                    )?,
                    dispatched_at_ms,
                )
                .map(Some),
        }
    }

    fn dispatch_brokered_result(
        &mut self,
        actor_id: &ActorId,
        lease: &LeaseClaim,
        brokered: &BrokeredExecutionRef,
        delivery: BrokeredExecutionDelivery,
        payload_digest: &Digest,
        prepared: BrokeredRuntimeDispatchRecord,
        now_ms: u64,
    ) -> Result<Option<SchedulerTick>, GatewayDaemonError> {
        if prepared.state != BrokeredRuntimeDispatchState::Prepared {
            return self
                .reject_replayed_brokered_dispatch(prepared, now_ms)
                .map(Some);
        }
        #[cfg(test)]
        if std::mem::take(&mut self.expire_lease_before_brokered_dispatch_start) {
            self.active
                .as_mut()
                .ok_or_else(no_active_run)?
                .lease_expires_at_ms = now_ms;
        }
        let dispatch_now_ms = refreshed_now_ms(now_ms)?;
        self.require_active_lease_time(dispatch_now_ms)?;
        let start_command = brokered_dispatch_command(
            actor_id,
            "start",
            BrokeredRuntimeDispatchKind::Result,
            brokered,
            prepared.revision,
            dispatch_now_ms,
        )?;
        let started = match self.coordinator.store.start_brokered_runtime_dispatch(
            &start_command,
            BrokeredRuntimeDispatchKind::Result,
            brokered,
            payload_digest,
            prepared.revision,
            lease,
        )? {
            LedgerOutcome::Applied(record) => record,
            LedgerOutcome::Replayed(record) => {
                return self
                    .reject_replayed_brokered_dispatch(record, now_ms)
                    .map(Some)
            }
        };
        let write = self
            .active
            .as_mut()
            .ok_or_else(no_active_run)?
            .handle
            .deliver_brokered_result(brokered, delivery);
        #[cfg(test)]
        if std::mem::take(&mut self.expire_lease_after_brokered_dispatch_write) {
            self.active
                .as_mut()
                .ok_or_else(no_active_run)?
                .lease_expires_at_ms = dispatch_now_ms;
        }
        let post_write_now = {
            #[cfg(test)]
            if self.fail_brokered_post_write_clock {
                Err(GatewayDaemonError::Protocol(
                    "injected post-write clock failure".to_owned(),
                ))
            } else {
                refreshed_now_ms(dispatch_now_ms)
            }
            #[cfg(not(test))]
            refreshed_now_ms(dispatch_now_ms)
        };
        let dispatched_at_ms =
            match post_write_now.and_then(|ts| self.require_active_lease_time(ts).map(|()| ts)) {
                Ok(ts) => ts,
                Err(_) => {
                    return self
                        .fail_unknown_brokered_dispatch_with_time(
                            actor_id,
                            lease,
                            &started,
                            runtime_lost_error(
                                "brokered_result_lease_lost",
                                "Runtime brokered result delivery lost its active lease",
                            )?,
                            dispatch_now_ms,
                            false,
                        )
                        .map(Some);
                }
            };
        if let Err(error) = write {
            return self
                .fail_unknown_brokered_dispatch(actor_id, lease, &started, error, dispatched_at_ms)
                .map(Some);
        }
        #[cfg(test)]
        if std::mem::take(&mut self.fail_next_brokered_result_completion) {
            return self
                .fail_unknown_brokered_dispatch(
                    actor_id,
                    lease,
                    &started,
                    runtime_lost_error(
                        "brokered_result_receipt_unknown",
                        "Runtime accepted a brokered result whose receipt could not be persisted",
                    )?,
                    dispatched_at_ms,
                )
                .map(Some);
        }
        let complete_command = brokered_dispatch_command(
            actor_id,
            "complete",
            BrokeredRuntimeDispatchKind::Result,
            brokered,
            started.revision,
            dispatched_at_ms,
        )?;
        match self.coordinator.store.complete_brokered_runtime_dispatch(
            &complete_command,
            BrokeredRuntimeDispatchKind::Result,
            brokered,
            payload_digest,
            started.revision,
            lease,
        ) {
            Ok(LedgerOutcome::Applied(record))
                if record.state == BrokeredRuntimeDispatchState::Delivered =>
            {
                Ok(None)
            }
            Ok(LedgerOutcome::Applied(record)) | Ok(LedgerOutcome::Replayed(record)) => self
                .reject_replayed_brokered_dispatch(record, dispatched_at_ms)
                .map(Some),
            Err(_) => self
                .fail_unknown_brokered_dispatch(
                    actor_id,
                    lease,
                    &started,
                    runtime_lost_error(
                        "brokered_result_receipt_unknown",
                        "Runtime accepted a brokered result whose receipt could not be persisted",
                    )?,
                    dispatched_at_ms,
                )
                .map(Some),
        }
    }

}
