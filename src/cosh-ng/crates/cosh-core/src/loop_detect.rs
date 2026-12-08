use serde_json::Value;

const LOOP_THRESHOLD: usize = 3;

#[derive(Default)]
pub struct LoopDetector {
    last_action: Option<(String, Value)>,
    consecutive: usize,
}

impl LoopDetector {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn record_action(&mut self, tool_name: &str, arguments: &Value) -> bool {
        if !self
            .last_action
            .as_ref()
            .is_some_and(|(name, input)| name == tool_name && input == arguments)
        {
            self.last_action = Some((tool_name.to_owned(), arguments.clone()));
            self.consecutive = 1;
            return false;
        }

        if self.consecutive == LOOP_THRESHOLD {
            return false;
        }

        self.consecutive += 1;
        self.consecutive == LOOP_THRESHOLD
    }

    pub fn clear(&mut self) {
        *self = Self::default();
    }

    pub fn loop_warning() -> &'static str {
        "You appear to be repeating the same action. Please try a different approach or ask the user for guidance."
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn record(detector: &mut LoopDetector, tool_name: &str, arguments: &str) -> bool {
        detector.record_action(tool_name, &serde_json::from_str(arguments).unwrap())
    }

    #[test]
    fn no_loop_on_different_actions() {
        let mut detector = LoopDetector::new();
        assert!(!record(&mut detector, "shell", r#"{"command":"echo 1"}"#));
        assert!(!record(&mut detector, "shell", r#"{"command":"echo 2"}"#));
        assert!(!record(&mut detector, "shell", r#"{"command":"echo 3"}"#));
    }

    #[test]
    fn warns_once_per_consecutive_streak() {
        let mut detector = LoopDetector::new();
        let arguments = r#"{"command":"echo hello"}"#;
        assert!(!record(&mut detector, "shell", arguments));
        assert!(!record(&mut detector, "shell", arguments));
        assert!(record(&mut detector, "shell", arguments));
        assert!(!record(&mut detector, "shell", arguments));

        assert!(!record(&mut detector, "other_tool", arguments));
        assert!(!record(&mut detector, "shell", arguments));
        assert!(!record(&mut detector, "shell", arguments));
        assert!(record(&mut detector, "shell", arguments));
    }

    #[test]
    fn compares_arguments_beyond_the_first_200_bytes() {
        let mut detector = LoopDetector::new();
        let prefix = "最近一次 OOM 事件 ".repeat(50);
        let first = serde_json::json!({"command": format!("{prefix}first")});
        let second = serde_json::json!({"command": format!("{prefix}second")});
        assert!(!detector.record_action("shell", &first));
        assert!(!detector.record_action("shell", &second));
        assert!(!detector.record_action("shell", &first));
        assert!(!detector.record_action("shell", &first));
        assert!(detector.record_action("shell", &first));
    }

    #[test]
    fn ignores_object_key_order_and_whitespace() {
        let mut detector = LoopDetector::new();
        let ordered = r#"{"query":"hello","options":[{"a":1,"b":2}]}"#;
        let reordered = r#"{ "options": [{ "b": 2, "a": 1 }], "query": "hello" }"#;
        assert!(!record(&mut detector, "search", ordered));
        assert!(!record(&mut detector, "search", reordered));
        assert!(record(&mut detector, "search", ordered));
    }

    #[test]
    fn preserves_array_order() {
        let mut detector = LoopDetector::new();
        let ordered = r#"{"args":["first","second"]}"#;
        let reversed = r#"{"args":["second","first"]}"#;
        assert!(!record(&mut detector, "search", ordered));
        assert!(!record(&mut detector, "search", reversed));
        assert!(!record(&mut detector, "search", ordered));
    }
}
