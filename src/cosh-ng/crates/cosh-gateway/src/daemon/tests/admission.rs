use super::*;

#[test]
fn drip_fed_frames_cannot_extend_connection_admission() {
    for drip_header in [true, false] {
        let root = private_tempdir();
        let socket_dir = private_directory(&root, "runtime");
        let mut daemon = GatewayDaemon::bind(daemon_config(
            socket_dir.join("gateway.sock"),
            root.path().join("gateway.db"),
        ))
        .unwrap();
        let (stream, mut peer) = UnixStream::pair().unwrap();
        peer.set_write_timeout(Some(CONNECTION_ADMISSION_QUANTUM))
            .unwrap();
        let mut wire = 128_u32.to_be_bytes().to_vec();
        wire.extend_from_slice(&[b' '; 20]);
        let offset = if drip_header {
            0
        } else {
            peer.write_all(&wire[..4]).unwrap();
            4
        };
        let writer = std::thread::spawn(move || {
            // Each gap is well below the socket timeout, but the complete
            // frame outlives the serial handler's admission quantum.
            for byte in &wire[offset..] {
                std::thread::sleep(Duration::from_millis(50));
                if peer.write_all(&[*byte]).is_err() {
                    break;
                }
            }
        });

        let started = Instant::now();
        let result = daemon.handle_connection(stream);
        let elapsed = started.elapsed();
        writer.join().unwrap();

        assert!(
            matches!(
                result,
                Err(GatewayDaemonError::Io(ref error))
                    if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut)
            ),
            "drip_header={drip_header}: {result:?}"
        );
        assert!(
            elapsed < Duration::from_millis(750),
            "drip_header={drip_header}: admission took {elapsed:?}"
        );
    }
}
