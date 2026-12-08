//! Preserve approved argument tokens on the Provider transport alongside the checked projection.
use crate::{parsing, Error, Request, MAX_MESSAGE_BYTES};
use serde::{ser::SerializeMap, Deserialize, Serialize, Serializer};
use serde_json::{value::RawValue, Value};

#[derive(Deserialize)]
struct Response<'a> {
    #[serde(borrow)]
    effects: Vec<Effect<'a>>,
}

#[derive(Deserialize)]
struct Effect<'a> {
    #[serde(borrow)]
    input: Option<&'a RawValue>,
}

pub(crate) fn replacement(bytes: &[u8], checked: &[Value]) -> Result<Option<String>, Error> {
    let Some(index) = checked.iter().position(|e| e["type"] == "replace_input") else {
        return Ok(None);
    };
    let response: Response<'_> =
        serde_json::from_slice(bytes).map_err(|_| Error::Invalid("invalid replacement input"))?;
    let raw = response.effects[index]
        .input
        .ok_or(Error::Invalid("missing replacement input"))?;
    Ok(Some(raw.get().to_owned()))
}

// Serialize an existing validated object, substituting one structured field without
// passing the exact number tokens through serde_json::Value a second time.
struct Field<'a, T: ?Sized>(&'a Value, &'a str, &'a T);

impl<T: Serialize + ?Sized> Serialize for Field<'_, T> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let object = self
            .0
            .as_object()
            .ok_or_else(|| serde::ser::Error::custom("expected object"))?;
        let mut map = serializer.serialize_map(Some(object.len()))?;
        for (name, value) in object {
            if name == self.1 {
                map.serialize_entry(name, self.2)?;
            } else {
                map.serialize_entry(name, value)?;
            }
        }
        map.end()
    }
}

// Approval separately requires a lossless match with the native arguments.
fn checked_projection(text: &str, input: &Value) -> Result<Value, Error> {
    let projected = parsing::parse(text.as_bytes())?;
    if !jsonschema::json::cmp::equal(&projected, input) {
        return Err(Error::Invalid("tool input snapshot mismatch"));
    }
    Ok(projected)
}

// Equivalent JSON numbers can hash differently. Bind what the receiver parses.
pub(crate) fn project_wire_input(request: &mut Value) -> Result<(), Error> {
    let tool = &request["event"]["tool"];
    if let Some(text) = tool["raw_input_json"].as_str() {
        let input = tool
            .get("input")
            .ok_or(Error::Invalid("missing tool input"))?;
        let input = checked_projection(text, input)?;
        request["event"]["tool"]["input"] = input;
    }
    Ok(())
}

impl Request {
    /// Encodes the validated request or the event for a boolean Provider.
    ///
    /// # Errors
    /// Rejects an invalid or inconsistent retained input, or an oversized frame.
    pub fn wire_bytes(&self, event_only: bool) -> Result<Vec<u8>, Error> {
        let request = self.as_value();
        let event = &request["event"];
        let tool = &event["tool"];
        let bytes = if let Some(text) = tool["raw_input_json"].as_str() {
            checked_projection(text, &tool["input"])?;
            let raw: &RawValue = serde_json::from_str(text)
                .map_err(|_| Error::Invalid("invalid tool input snapshot"))?;
            let tool = Field(tool, "input", raw);
            let event = Field(event, "tool", &tool);
            if event_only {
                serde_json::to_vec(&event)
            } else {
                serde_json::to_vec(&Field(request, "event", &event))
            }
        } else {
            serde_json::to_vec(if event_only { event } else { request })
        }
        .map_err(|_| Error::Invalid("request encoding failed"))?;
        if bytes.len() > MAX_MESSAGE_BYTES {
            return Err(Error::Invalid("message size limit"));
        }
        Ok(bytes)
    }
}
