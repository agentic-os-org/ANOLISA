//! Validate bounded native JSON and decode its structured view. The original
//! text in `rawInputJson` preserves decimal spellings for approval display.

use crate::{canonical::MAX_DOCUMENT_BYTES, Error};
use serde::de::{self, DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Number, Value};
use std::fmt;

#[derive(Clone, Copy)]
struct Checked(usize);

impl Checked {
    fn nested<E: de::Error>(self) -> Result<Self, E> {
        if self.0 >= 32 {
            return Err(E::custom("nesting limit"));
        }
        Ok(Self(self.0 + 1))
    }
}

impl<'de> DeserializeSeed<'de> for Checked {
    type Value = Value;

    fn deserialize<D: Deserializer<'de>>(self, decoder: D) -> Result<Value, D::Error> {
        decoder.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Checked {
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

    fn visit_seq<A: SeqAccess<'de>>(self, mut sequence: A) -> Result<Value, A::Error> {
        let child = self.nested()?;
        let mut values = Vec::new();
        while let Some(value) = sequence.next_element_seed(child)? {
            values.push(value);
        }
        Ok(Value::Array(values))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
        let child = self.nested()?;
        let mut values = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if values.contains_key(&key) {
                return Err(de::Error::custom("duplicate key"));
            }
            values.insert(key, map.next_value_seed(child)?);
        }
        Ok(Value::Object(values))
    }
}

pub(super) fn parse(input: &str) -> Result<Value, Error> {
    let bytes = input.as_bytes();
    if bytes.len() > MAX_DOCUMENT_BYTES {
        return Err(Error::InvalidDocument);
    }
    check_integer_range(bytes)?;
    let mut decoder = serde_json::Deserializer::from_slice(bytes);
    let value = Checked(0)
        .deserialize(&mut decoder)
        .map_err(|_| Error::InvalidDocument)?;
    decoder.end().map_err(|_| Error::InvalidDocument)?;
    Ok(value)
}

fn check_integer_range(bytes: &[u8]) -> Result<(), Error> {
    // serde_json otherwise turns overflowing integer tokens into rounded f64s.
    // Inspect only unquoted tokens; strings containing large IDs remain opaque.
    let mut index = 0;
    while index < bytes.len() {
        match bytes[index] {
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
                    let text = std::str::from_utf8(token).map_err(|_| Error::InvalidDocument)?;
                    let fits = if text.starts_with('-') {
                        text.parse::<i64>().is_ok()
                    } else {
                        text.parse::<u64>().is_ok()
                    };
                    if !fits {
                        return Err(Error::InvalidDocument);
                    }
                }
            }
            _ => index += 1,
        }
    }
    Ok(())
}
