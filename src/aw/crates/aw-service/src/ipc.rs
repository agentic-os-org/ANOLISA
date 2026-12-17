//! Length-framed Unix messages share one absolute deadline across connection and I/O.

use serde::{
    de::{self, DeserializeOwned, DeserializeSeed, MapAccess, SeqAccess, Visitor},
    Serialize,
};
use serde_json::{Map, Number, Value};
use std::{
    fmt,
    io::{self, Read, Write},
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::{ffi::OsStrExt, fs::FileTypeExt, net::UnixStream},
    },
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

// A valid maximum-size policy can double through JSON escaping; reserve one
// MiB for its request envelope. Native event and document limits stay separate.
pub(crate) const MAX_FRAME: usize = 2 * aw_config::MAX_DOCUMENT_BYTES + 1024 * 1024;
const MAX_DEPTH: usize = 40;
// A callback can carry both a full native byte array and a normalized event.
// Count the array itself. A dense event such as [0,0,...] needs at least
// two bytes per additional value, including separators or container syntax.
const MAX_NATIVE_ARRAY_VALUES: usize = aw_provider::MAX_MESSAGE_BYTES + 1;
const MAX_EVENT_JSON_VALUES: usize = aw_provider::MAX_MESSAGE_BYTES / 2 + 1;
// Allow for the RPC envelope, environment and diagnostics in the same frame.
const MAX_ENVELOPE_VALUES: usize = 65_536;
const MAX_JSON_VALUES: usize =
    MAX_NATIVE_ARRAY_VALUES + MAX_EVENT_JSON_VALUES + MAX_ENVELOPE_VALUES;

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn remaining(deadline: Instant) -> io::Result<Duration> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|duration| !duration.is_zero())
        .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "socket deadline exceeded"))
}

fn transfer(
    mut stream: &UnixStream,
    buffer: &mut [u8],
    deadline: Instant,
    writing: bool,
    cancelled: Option<&AtomicBool>,
) -> io::Result<()> {
    let mut offset = 0;
    while offset < buffer.len() {
        if cancelled.is_some_and(|flag| flag.load(Ordering::Acquire)) {
            return Err(io::Error::new(
                io::ErrorKind::Interrupted,
                "socket request cancelled",
            ));
        }
        let budget = remaining(deadline)?;
        let budget = if cancelled.is_some() {
            budget.min(Duration::from_millis(20))
        } else {
            budget
        };
        let result = if writing {
            stream.set_write_timeout(Some(budget))?;
            stream.write(&buffer[offset..])
        } else {
            stream.set_read_timeout(Some(budget))?;
            stream.read(&mut buffer[offset..])
        };
        match result {
            Ok(0) => {
                let kind = if writing {
                    io::ErrorKind::WriteZero
                } else {
                    io::ErrorKind::UnexpectedEof
                };
                return Err(io::Error::new(kind, "socket closed before complete frame"));
            }
            Ok(count) => offset += count,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                ) =>
            {
                if cancelled.is_some() {
                    continue;
                }
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "socket deadline exceeded",
                ));
            }
            Err(error) => return Err(error),
        }
    }
    // Kernel socket timeouts round up; a late transfer must not become success.
    remaining(deadline).map(|_| ())
}

#[cfg(test)]
pub(crate) fn read<T: DeserializeOwned>(
    stream: &mut UnixStream,
    deadline: Instant,
) -> io::Result<T> {
    read_cancellable(stream, deadline, None)
}

pub(crate) fn read_cancellable<T: DeserializeOwned>(
    stream: &mut UnixStream,
    deadline: Instant,
    cancelled: Option<&AtomicBool>,
) -> io::Result<T> {
    let mut prefix = [0; 4];
    transfer(stream, &mut prefix, deadline, false, cancelled)?;
    let length = u32::from_be_bytes(prefix) as usize;
    if length > MAX_FRAME {
        return Err(invalid("socket frame exceeds size limit"));
    }
    let mut bytes = vec![0; length];
    transfer(stream, &mut bytes, deadline, false, cancelled)?;
    let result = decode(&bytes)?;
    remaining(deadline)?;
    Ok(result)
}

pub(crate) fn decode<T: DeserializeOwned>(bytes: &[u8]) -> io::Result<T> {
    if bytes.len() > MAX_FRAME {
        return Err(invalid("JSON message exceeds size limit"));
    }
    check_tokens(bytes)?;
    let mut decoder = serde_json::Deserializer::from_slice(bytes);
    let mut remaining = MAX_JSON_VALUES;
    let value = Checked {
        depth: 0,
        remaining: &mut remaining,
    }
    .deserialize(&mut decoder)
    .map_err(|_| invalid("expected bounded JSON without duplicate fields"))?;
    decoder
        .end()
        .map_err(|_| invalid("unexpected trailing JSON data"))?;
    serde_json::from_value(value).map_err(|_| invalid("JSON message does not match the protocol"))
}

/// The initial request of a connection may legally fill the whole frame limit.
/// Slow active senders reset the stall budget on every read while idle
/// connections are still shed; the absolute limit bounds the whole window to
/// the protocol's maximum remaining call deadline. Decoding is bounded by the
/// frame size limit, not by when the bytes happened to arrive.
#[cfg(test)]
pub(crate) fn read_initial<T: DeserializeOwned>(
    stream: &UnixStream,
    stall: Duration,
    limit: Instant,
) -> io::Result<T> {
    decode(&read_initial_frame(stream, stall, limit)?)
}

/// Read the complete initial frame without decoding it. An error here means the
/// peer cannot be answered (oversized prefix, short read, stall or deadline); a
/// complete frame that later fails to decode still has a peer waiting for a reply.
pub(crate) fn read_initial_frame(
    stream: &UnixStream,
    stall: Duration,
    limit: Instant,
) -> io::Result<Vec<u8>> {
    if stall.is_zero() || stall > Duration::from_secs(60) {
        return Err(invalid("socket stall budget must be within 1..60000 ms"));
    }
    let mut prefix = [0; 4];
    transfer_stalled(stream, &mut prefix, stall, limit)?;
    let length = u32::from_be_bytes(prefix) as usize;
    if length > MAX_FRAME {
        return Err(invalid("socket frame exceeds size limit"));
    }
    let mut bytes = vec![0; length];
    transfer_stalled(stream, &mut bytes, stall, limit)?;
    Ok(bytes)
}

/// Progress on a legal frame resets the stall budget: a connection that stops
/// making progress is shed after one stall window, while one that keeps
/// sending may take until the absolute limit.
fn transfer_stalled(
    mut stream: &UnixStream,
    buffer: &mut [u8],
    stall: Duration,
    limit: Instant,
) -> io::Result<()> {
    let mut offset = 0;
    let mut idle = Instant::now() + stall;
    while offset < buffer.len() {
        let now = Instant::now();
        let budget = idle
            .checked_duration_since(now)
            .filter(|duration| !duration.is_zero())
            .map(|until_stall| {
                until_stall.min(limit.checked_duration_since(now).unwrap_or(Duration::ZERO))
            })
            .filter(|duration| !duration.is_zero())
            .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "socket deadline exceeded"))?;
        stream.set_read_timeout(Some(budget))?;
        match stream.read(&mut buffer[offset..]) {
            Ok(0) => {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "socket closed before complete frame",
                ));
            }
            Ok(count) => {
                offset += count;
                idle = Instant::now() + stall;
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                ) =>
            {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "socket deadline exceeded",
                ));
            }
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

pub(crate) fn write<T: Serialize>(
    stream: &mut UnixStream,
    value: &T,
    deadline: Instant,
) -> io::Result<()> {
    let mut bytes = write_frame_header(stream, value, deadline)?;
    transfer(stream, &mut bytes.0, deadline, true, None)
}

pub(crate) fn write_releasing<T: Serialize>(
    stream: &UnixStream,
    value: &T,
    deadline: Instant,
    mut send: impl FnMut(&[u8]) -> io::Result<usize>,
) -> io::Result<()> {
    let frame = write_frame_header(stream, value, deadline)?;
    let mut pending = frame.0.as_slice();
    while !pending.is_empty() {
        remaining(deadline)?;
        // Linux Unix streams may still accept data with POLLOUT cleared.
        match send(pending) {
            Ok(sent) => pending = &pending[sent..],
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                wait_writable(stream, deadline)?;
            }
            Err(error) => return Err(error),
        }
    }
    remaining(deadline).map(|_| ())
}

pub(crate) fn try_send(stream: &UnixStream, bytes: &[u8]) -> io::Result<usize> {
    // SAFETY: the socket and the borrowed buffer are valid for this send.
    let sent = unsafe {
        libc::send(
            stream.as_raw_fd(),
            bytes.as_ptr().cast(),
            bytes.len(),
            libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
        )
    };
    match sent {
        n if n > 0 => Ok(n as usize),
        0 => Err(io::ErrorKind::WriteZero.into()),
        _ => Err(io::Error::last_os_error()),
    }
}

fn write_frame_header<T: Serialize>(
    stream: &UnixStream,
    value: &T,
    deadline: Instant,
) -> io::Result<BoundedBuffer> {
    remaining(deadline)?;
    let mut bytes = BoundedBuffer(Vec::new());
    serde_json::to_writer(&mut bytes, value)
        .map_err(|_| invalid("socket message cannot be encoded within size limit"))?;
    transfer(
        stream,
        &mut (bytes.0.len() as u32).to_be_bytes(),
        deadline,
        true,
        None,
    )?;
    Ok(bytes)
}

fn wait_writable(stream: &UnixStream, deadline: Instant) -> io::Result<()> {
    let mut fd = libc::pollfd {
        fd: stream.as_raw_fd(),
        events: libc::POLLOUT,
        revents: 0,
    };
    loop {
        let budget = remaining(deadline)?;
        let timeout = i32::try_from(budget.as_millis() + 1).unwrap_or(i32::MAX);
        // The descriptor stays open through the borrow of stream.
        let ready = unsafe { libc::poll(&mut fd, 1, timeout) };
        if ready < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
        if ready == 0 {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "socket deadline exceeded",
            ));
        }
        if fd.revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
            return Err(io::Error::new(
                io::ErrorKind::BrokenPipe,
                "socket closed before complete frame",
            ));
        }
        if fd.revents & libc::POLLOUT != 0 {
            return remaining(deadline).map(|_| ());
        }
    }
}

struct BoundedBuffer(Vec<u8>);

impl Write for BoundedBuffer {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if bytes.len() > MAX_FRAME - self.0.len() {
            return Err(invalid("socket frame exceeds size limit"));
        }
        self.0.extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

pub(crate) fn connect(path: &Path, deadline: Instant) -> io::Result<UnixStream> {
    remaining(deadline)?;
    let bytes = path.as_os_str().as_bytes();
    // All-zero sockaddr_un is valid before its address fields are initialized.
    let mut address = unsafe { std::mem::zeroed::<libc::sockaddr_un>() };
    if !path.is_absolute()
        || bytes.is_empty()
        || bytes.len() >= address.sun_path.len()
        || bytes.contains(&0)
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "expected an absolute Unix socket path within the platform limit",
        ));
    }
    address.sun_family = libc::AF_UNIX as libc::sa_family_t;
    for (target, byte) in address.sun_path.iter_mut().zip(bytes) {
        *target = *byte as libc::c_char;
    }
    let length =
        (std::mem::offset_of!(libc::sockaddr_un, sun_path) + bytes.len() + 1) as libc::socklen_t;
    // A successful descriptor immediately transfers to UnixStream ownership.
    let fd = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let stream = unsafe { UnixStream::from_raw_fd(fd) };
    stream.set_nonblocking(true)?;
    loop {
        let budget = remaining(deadline)?;
        // The pointer references an initialized sockaddr_un of the supplied length.
        let result = unsafe {
            libc::connect(
                stream.as_raw_fd(),
                (&address as *const libc::sockaddr_un).cast(),
                length,
            )
        };
        if result == 0 {
            remaining(deadline)?;
            stream.set_nonblocking(false)?;
            return Ok(stream);
        }
        let error = io::Error::last_os_error();
        if error.kind() == io::ErrorKind::Interrupted {
            continue;
        }
        if error.kind() != io::ErrorKind::WouldBlock {
            if matches!(
                error.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
            ) && !path.ancestors().any(Path::is_symlink)
            {
                // Refusal also covers ordinary files; only missing or stale sockets
                // represent an unavailable service. Preserve other path diagnostics.
                let unavailable = match std::fs::symlink_metadata(path) {
                    Ok(metadata) => metadata.file_type().is_socket(),
                    Err(missing) => {
                        missing.kind() == io::ErrorKind::NotFound
                            && error.kind() == io::ErrorKind::NotFound
                    }
                };
                if unavailable {
                    return Err(io::Error::new(error.kind(), "service_unavailable"));
                }
            }
            return Err(error);
        }
        // Linux AF_UNIX uses EAGAIN for a full backlog, leaving this socket
        // unconnected. Retrying is bounded by the original connection deadline.
        thread::sleep(Duration::from_millis(5).min(budget));
    }
}

struct Checked<'a> {
    depth: usize,
    remaining: &'a mut usize,
}

impl Checked<'_> {
    fn child(&mut self) -> Checked<'_> {
        Checked {
            depth: self.depth + 1,
            remaining: self.remaining,
        }
    }
}

impl<'de> DeserializeSeed<'de> for Checked<'_> {
    type Value = Value;

    fn deserialize<D: de::Deserializer<'de>>(self, decoder: D) -> Result<Value, D::Error> {
        *self.remaining = self
            .remaining
            .checked_sub(1)
            .ok_or_else(|| de::Error::custom("JSON value limit"))?;
        decoder.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Checked<'_> {
    type Value = Value;

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("bounded, unambiguous JSON")
    }

    fn visit_bool<E: de::Error>(self, value: bool) -> Result<Value, E> {
        Ok(Value::Bool(value))
    }

    fn visit_unit<E: de::Error>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }

    fn visit_str<E: de::Error>(self, value: &str) -> Result<Value, E> {
        Ok(Value::String(value.into()))
    }

    fn visit_i64<E: de::Error>(self, value: i64) -> Result<Value, E> {
        Ok(Value::Number(value.into()))
    }

    fn visit_u64<E: de::Error>(self, value: u64) -> Result<Value, E> {
        Ok(Value::Number(value.into()))
    }

    fn visit_f64<E: de::Error>(self, value: f64) -> Result<Value, E> {
        Number::from_f64(value)
            .map(Value::Number)
            .ok_or_else(|| de::Error::custom("non-finite number"))
    }

    fn visit_seq<A: SeqAccess<'de>>(mut self, mut sequence: A) -> Result<Value, A::Error> {
        if self.depth >= MAX_DEPTH {
            return Err(de::Error::custom("JSON nesting limit"));
        }
        let mut values = Vec::new();
        while let Some(value) = sequence.next_element_seed(self.child())? {
            values.push(value);
        }
        Ok(Value::Array(values))
    }

    fn visit_map<A: MapAccess<'de>>(mut self, mut map: A) -> Result<Value, A::Error> {
        if self.depth >= MAX_DEPTH {
            return Err(de::Error::custom("JSON nesting limit"));
        }
        let mut values = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if values.contains_key(&key) {
                return Err(de::Error::custom("duplicate JSON field"));
            }
            values.insert(key, map.next_value_seed(self.child())?);
        }
        Ok(Value::Object(values))
    }
}

fn check_tokens(bytes: &[u8]) -> io::Result<()> {
    // Match the Provider boundary: overflowing integer tokens cannot silently
    // become rounded floats; numeric-looking strings remain opaque.
    let mut index = 0;
    let mut commas = 0;
    while index < bytes.len() {
        match bytes[index] {
            b',' => {
                // Reject very wide frames before allocating a tree. A comma implies
                // a container, its first value and one more value per separator.
                // Checked accounts for every value, including nested containers.
                commas += 1;
                if commas + 2 > MAX_JSON_VALUES {
                    return Err(invalid("JSON value limit"));
                }
                index += 1;
            }
            b'"' => {
                index += 1;
                while index < bytes.len() && bytes[index] != b'"' {
                    index += if bytes[index] == b'\\' { 2 } else { 1 };
                }
                index += 1;
            }
            b'-' | b'0'..=b'9' => {
                let start = index;
                while index < bytes.len()
                    && matches!(bytes[index], b'0'..=b'9' | b'-' | b'+' | b'.' | b'e' | b'E')
                {
                    index += 1;
                }
                let token = &bytes[start..index];
                let digits = token.strip_prefix(b"-").unwrap_or(token);
                // Leave malformed tokens and floating-point syntax to the JSON parser.
                if !digits.is_empty() && digits.iter().all(u8::is_ascii_digit) {
                    let token =
                        std::str::from_utf8(token).map_err(|_| invalid("invalid numeric token"))?;
                    let fits = if token.starts_with('-') {
                        token.parse::<i64>().is_ok()
                    } else {
                        token.parse::<u64>().is_ok()
                    };
                    if !fits {
                        return Err(invalid("integer is outside the supported range"));
                    }
                }
            }
            _ => index += 1,
        }
    }
    Ok(())
}

#[test]
fn open_hook_event_accepts_dense_event_and_full_native_input_together() {
    use crate::{Identity, Operation, Request, VERSION};

    let limit = aw_provider::MAX_MESSAGE_BYTES;
    let mut event = serde_json::json!({
        "name": "tool.before",
        "agent": {"adapter": "qoder", "binding_id": "qoder", "instance_id": "instance"},
        "session_id": "session",
        "tool": {"name": "test", "native_name": "test", "call_id": "call",
                 "input": {"items": []}, "result": null},
        "native": {},
    });
    let count = (limit - serde_json::to_vec(&event).unwrap().len()) / 2;
    event["tool"]["input"]["items"] = Value::Array(vec![Value::from(0); count]);
    let mut native_input = serde_json::to_vec(&event["tool"]["input"]).unwrap();
    assert!((limit - 2..=limit).contains(&serde_json::to_vec(&event).unwrap().len()));
    native_input.resize(limit, b' ');
    let request = Request {
        api_version: VERSION.into(),
        identity: Some(Identity {
            generation: "generation".into(),
            config_revision: "revision".into(),
        }),
        deadline_ns: 1,
        operation: Operation::OpenHookEvent {
            instance_id: "instance".into(),
            event,
            native_input,
        },
    };
    let frame = serde_json::to_vec(&request).unwrap();
    assert!(frame.len() < MAX_FRAME);
    let decoded = decode::<Request>(&frame).unwrap();
    assert_eq!(serde_json::to_vec(&decoded).unwrap(), frame);
}

#[test]
fn json_value_budget_spans_all_containers_and_scalars() {
    // The root, two arrays and the null consume four values. Quoted commas
    // must not trigger the early rejection at the exact limit.
    let zeros = "0,".repeat(MAX_JSON_VALUES - 4);
    let at_limit = format!(r#"{{"a":[{zeros}null],"b,,,":[]}}"#);
    assert!(decode::<de::IgnoredAny>(at_limit.as_bytes()).is_ok());
    let over_limit = format!(r#"{{"a":[{zeros}null],"b,,,":[true]}}"#);
    let wide = format!("[{}0]", "0,".repeat(MAX_JSON_VALUES - 1));
    assert!(check_tokens(over_limit.as_bytes()).is_ok());
    assert!(check_tokens(wide.as_bytes()).is_err());
    for frame in [over_limit, wide] {
        assert!(frame.len() < MAX_FRAME);
        let error = decode::<de::IgnoredAny>(frame.as_bytes()).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
    }
}

#[cfg(test)]
mod tests;
