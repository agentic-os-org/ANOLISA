//! Compare an approval snapshot with the arguments held for execution.

use serde_json::{value::RawValue, Number, Value};
use std::collections::BTreeMap;

/// Checks a contract-validated JSON snapshot against the native input projection.
/// Object order and numeric spelling may differ. The caller retains the raw snapshot.
pub fn approval_input_matches(raw: &str, projected: &Value) -> bool {
    serde_json::from_str::<&RawValue>(raw).is_ok_and(|raw| matches_value(raw, projected))
}

fn matches_value(raw: &RawValue, projected: &Value) -> bool {
    let text = raw.get();
    match projected {
        Value::Object(object) => serde_json::from_str::<BTreeMap<String, &RawValue>>(text)
            .is_ok_and(|fields| {
                fields.len() == object.len()
                    && fields.iter().all(|(key, field)| {
                        object
                            .get(key)
                            .is_some_and(|value| matches_value(field, value))
                    })
            }),
        Value::Array(array) => serde_json::from_str::<Vec<&RawValue>>(text).is_ok_and(|items| {
            items.len() == array.len() && items.iter().zip(array).all(|(a, b)| matches_value(a, b))
        }),
        Value::Number(number) => {
            (text.starts_with('-') || text.as_bytes()[0].is_ascii_digit())
                && matches_number(text, number)
        }
        Value::String(s) => serde_json::from_str::<String>(text).is_ok_and(|value| value == *s),
        Value::Bool(b) => text == if *b { "true" } else { "false" },
        Value::Null => text == "null",
    }
}

fn matches_number(token: &str, projected: &Number) -> bool {
    // A finite binary64 has at most 1074 fractional decimal places. Fixed
    // precision recovers its exact value even when its shortest spelling rounds.
    let decimal = match projected.as_f64().filter(|_| projected.is_f64()) {
        Some(value) if value.fract() == 0.0 => format!("{value:.0}"),
        Some(value) => format!("{value:.1074}"),
        None => projected.to_string(),
    };
    decimal_parts(token).is_some_and(|parts| Some(parts) == decimal_parts(&decimal))
}

// Compare the signed coefficient and decimal scale without expanding a raw exponent.
fn decimal_parts(token: &str) -> Option<(bool, String, i64)> {
    let (mantissa, exponent) = token.split_once(['e', 'E']).unwrap_or((token, "0"));
    let negative = mantissa.starts_with('-');
    let unsigned = mantissa.trim_start_matches('-');
    let (whole, fraction) = unsigned.split_once('.').unwrap_or((unsigned, ""));
    let digits = [whole, fraction].concat();
    let significant = digits.trim_start_matches('0');
    if significant.is_empty() {
        return Some((false, String::new(), 0));
    }
    let coefficient = significant.trim_end_matches('0');
    let scale = exponent
        .parse::<i64>()
        .ok()?
        .checked_sub(fraction.len() as i64)?
        .checked_add((significant.len() - coefficient.len()) as i64)?;
    Some((negative, coefficient.into(), scale))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn equivalent_spellings_preserve_values_and_structure() {
        let raw =
            r#" { "nested": [-0, 1.0, 1e2, 1000.5, null, true, "1"], "id":9007199254740993 } "#;
        let value = json!({"id":9007199254740993_u64,"nested":[0,1,100,1000.5,null,true,"1"]});
        assert!(approval_input_matches(raw, &value));
        assert!(approval_input_matches("-0", &json!(-0.0)));
        assert!(approval_input_matches(
            "0e99999999999999999999999",
            &json!(0)
        ));
    }

    #[test]
    fn rounded_numbers_and_changed_values_are_rejected() {
        for (raw, value) in [
            ("1.0000000000000001", json!(1)),
            ("1.0000000000000001", json!(1.0)),
            ("9007199254740993", json!(9007199254740992_u64)),
            ("1e-400", json!(0.0)),
            ("1000000000000000100", json!(1000000000000000100_f64)),
            ("true", json!(1)),
            ("0", json!(false)),
            ("null", json!("null")),
            (r#"{"items":[true]}"#, json!({"items":[1]})),
            (r#"{"x":null}"#, json!({"y":null})),
            ("[1,2]", json!([2, 1])),
        ] {
            assert!(
                !approval_input_matches(raw, &value),
                "{raw} matched {value}"
            );
        }
    }
}
