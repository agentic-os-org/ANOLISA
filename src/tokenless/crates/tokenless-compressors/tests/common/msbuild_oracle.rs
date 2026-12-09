//! Expand the documented MSBuild diagnostic reference format independently.

use regex::Regex;

pub const REFERENCE_PREFIX: &str = "[MSBuild repeats diagnostic lines ";

pub fn decode(output: &str) -> String {
    let marker = Regex::new(
        r"^\[MSBuild repeats diagnostic lines ([1-9][0-9]*(?:,[1-9][0-9]*)*) with ([0-9]+) leading spaces\.\]$",
    )
    .unwrap();
    let diagnostic =
        Regex::new(r"^[^[:cntrl:]]+: (?:warning|error) [A-Z]+[0-9]+: [^[:cntrl:]]* \[[^[:cntrl:]]*(?i-u:proj|\.sln)\]$")
            .unwrap();
    let mut previous = Vec::new();
    let mut recovered = String::new();
    for row in output.split_inclusive('\n') {
        let body = row.trim_end_matches(['\r', '\n']);
        if body.starts_with(REFERENCE_PREFIX) {
            let reference = marker.captures(body).expect("malformed MSBuild reference");
            let indent = " ".repeat(reference[2].parse().unwrap());
            for ordinal in reference[1].split(',') {
                let index = ordinal.parse::<usize>().unwrap() - 1;
                recovered.push_str(&indent);
                recovered.push_str(previous[index]);
            }
        } else {
            recovered.push_str(row);
            if diagnostic.is_match(body) {
                previous.push(row.trim_start_matches(' '));
            }
        }
    }
    recovered
}
