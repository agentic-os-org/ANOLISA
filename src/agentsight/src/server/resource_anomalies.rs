//! Process-level diagnostics also cover background work after the last LLM call.

use actix_web::post;
use actix_web::{HttpResponse, get, web};
use serde::Deserialize;
use serde_json::json;

#[cfg(target_os = "linux")]
use super::AppState;
#[cfg(target_os = "macos")]
use super::LocalState as AppState;

#[cfg(target_os = "linux")]
impl AppState {
    fn resource_store(&self) -> Option<std::sync::Arc<crate::storage::sqlite::GenAISqliteStore>> {
        self.genai_store.clone()
    }
}

#[derive(Deserialize)]
struct Query {
    start_ns: Option<i64>,
    end_ns: Option<i64>,
    pid: Option<i32>,
    agent_name: Option<String>,
    limit: Option<u32>,
}

/// Returns the most recent observations first, including simultaneous rule changes.
#[cfg_attr(target_os = "linux", get("/metrics/resource-anomalies"))]
#[cfg_attr(target_os = "macos", get("/api/metrics/resource-anomalies"))]
pub(crate) async fn list(data: web::Data<AppState>, query: web::Query<Query>) -> HttpResponse {
    let query = query.into_inner();
    let end = query.end_ns.unwrap_or_else(|| {
        i64::try_from(crate::utils::epoch_nanos(std::time::SystemTime::now())).unwrap_or(i64::MAX)
    });
    let start = query
        .start_ns
        .unwrap_or(end.saturating_sub(86_400_000_000_000).max(0));
    let limit = query.limit.unwrap_or(100);
    if start < 0 || start > end || query.pid.is_some_and(|p| p <= 0) || !(1..=500).contains(&limit)
    {
        return HttpResponse::BadRequest().json(json!({
            "error": "require 0 <= start_ns <= end_ns, positive pid and limit between 1 and 500"
        }));
    }
    let Some(store) = data.resource_store() else {
        return HttpResponse::ServiceUnavailable()
            .json(json!({"error": "GenAI store unavailable"}));
    };
    let result = web::block(move || {
        store
            .resource_anomalies(start, end, query.pid, query.agent_name.as_deref(), limit)
            .map_err(|error| error.to_string())
    })
    .await;
    match result {
        Ok(Ok(mut items)) => {
            // Preserve the numeric API while giving browsers a lossless inode identifier.
            for item in &mut items {
                if let Some(files) = item
                    .pointer_mut("/file_diagnosis/top_files")
                    .and_then(serde_json::Value::as_array_mut)
                {
                    for file in files {
                        if let Some(ino) = file["inode"].as_u64() {
                            file["inode_text"] = json!(ino.to_string());
                        }
                    }
                }
            }
            HttpResponse::Ok().json(json!({"observations": items}))
        }
        error => {
            log::error!("Resource anomaly query failed: {error:?}");
            HttpResponse::InternalServerError().json(json!({"error": "resource query failed"}))
        }
    }
}

/// List recently sampled process generations eligible for an explicit request.
#[cfg_attr(target_os = "linux", get("/metrics/resource-targets"))]
#[cfg_attr(target_os = "macos", get("/api/metrics/resource-targets"))]
pub(crate) async fn targets(data: web::Data<AppState>) -> HttpResponse {
    let Some(store) = data.resource_store() else {
        return HttpResponse::ServiceUnavailable().json(json!({"error":"GenAI store unavailable"}));
    };
    let now = crate::utils::epoch_nanos(std::time::SystemTime::now()) as i64;
    match web::block(move || {
        store
            .recent_resource_targets(now)
            .map_err(|e| e.to_string())
    })
    .await
    {
        Ok(Ok(targets)) => HttpResponse::Ok().json(json!({"targets":targets})),
        error => {
            log::error!("Could not list live resource targets: {error:?}");
            HttpResponse::InternalServerError()
                .json(json!({"error":"could not list resource targets"}))
        }
    }
}

#[derive(Deserialize)]
struct DiagnosisRequest {
    pid: i32,
    process_start_ticks: i64,
}

/// Request a live capture from the sampler that owns this database.
#[cfg_attr(target_os = "linux", post("/metrics/file-diagnosis"))]
#[cfg_attr(target_os = "macos", post("/api/metrics/file-diagnosis"))]
pub(crate) async fn diagnose(
    data: web::Data<AppState>,
    body: web::Json<DiagnosisRequest>,
    #[cfg(target_os = "macos")] req: actix_web::HttpRequest,
) -> HttpResponse {
    #[cfg(target_os = "macos")]
    if !req.peer_addr().is_some_and(|a| a.ip().is_loopback())
        || crate::http_origin::request_is_cross_origin(&req)
    {
        return HttpResponse::Forbidden().json(json!({"error":"local Dashboard required"}));
    }
    let req = body.into_inner();
    if req.pid <= 0 || req.process_start_ticks <= 0 {
        return HttpResponse::BadRequest().json(json!({"error":"invalid process identity"}));
    }
    let Some(store) = data.resource_store() else {
        return HttpResponse::ServiceUnavailable().json(json!({"error":"GenAI store unavailable"}));
    };
    let now = crate::utils::epoch_nanos(std::time::SystemTime::now()) as i64;
    match web::block(move || {
        store
            .request_file_diagnosis(req.pid, req.process_start_ticks, now)
            .map_err(|e| e.to_string())
    })
    .await
    {
        Ok(Ok(true)) => HttpResponse::Accepted().json(json!({"request_id":now.to_string()})),
        Ok(Ok(false)) => HttpResponse::Conflict()
            .json(json!({"error":"no recent sample, already queued or in cooldown"})),
        error => {
            log::error!("Could not request file diagnosis: {error:?}");
            HttpResponse::InternalServerError().json(json!({"error":"could not queue diagnosis"}))
        }
    }
}

#[derive(Deserialize)]
struct TrendQuery {
    pid: i32,
    process_start_ticks: i64,
    start_ns: i64,
    end_ns: i64,
}

/// Bound the drill-down to ten minutes of one-second samples from one process.
#[cfg_attr(target_os = "linux", get("/metrics/resource-trend"))]
#[cfg_attr(target_os = "macos", get("/api/metrics/resource-trend"))]
pub(crate) async fn trend(
    data: web::Data<AppState>,
    query: web::Query<TrendQuery>,
) -> HttpResponse {
    let q = query.into_inner();
    if q.pid <= 0
        || q.process_start_ticks < 0
        || q.start_ns < 0
        || q.end_ns < q.start_ns
        || q.end_ns - q.start_ns > 600_000_000_000
    {
        return HttpResponse::BadRequest().json(json!({
            "error":"require positive pid, nonnegative process_start_ticks and a valid range up to 10 minutes"
        }));
    }
    let Some(store) = data.resource_store() else {
        return HttpResponse::ServiceUnavailable().json(json!({"error":"GenAI store unavailable"}));
    };
    match web::block(move || {
        store
            .resource_trend(q.pid, q.process_start_ticks, q.start_ns, q.end_ns)
            .map_err(|e| e.to_string())
    })
    .await
    {
        Ok(Ok(points)) => HttpResponse::Ok().json(json!({"points":points})),
        error => {
            log::error!("Resource trend query failed: {error:?}");
            HttpResponse::InternalServerError().json(json!({"error":"resource trend query failed"}))
        }
    }
}

#[cfg(target_os = "linux")]
#[cfg(test)]
mod tests {
    use actix_web::{App, http::StatusCode, test as awtest};

    use super::*;
    use crate::storage::sqlite::{GenAISqliteStore, ResourceDetails, ResourceSample};

    #[actix_web::test]
    async fn queries_only_transitions_even_when_there_are_no_llm_calls() {
        let store = GenAISqliteStore::new_with_path(
            std::path::Path::new(":memory:"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap();
        let mut samples = [ResourceSample {
            timestamp_ns: 100,
            pid: 42,
            agent_name: Some("agy".into()),
            cpu_percent: 1.0,
            memory_bytes: 1024,
        }];
        store.insert_resource_samples(&samples).unwrap();
        for (time, state) in [(101, "triggered"), (102, "recovered")] {
            let mut finding = json!({"process_start_ticks": 3, "events": [
                {"kind": "sustained_disk_write", "state": state}
            ]});
            if state == "triggered" {
                finding["file_diagnosis"] = json!({"status": "pending"});
            }
            samples[0].timestamp_ns = time;
            store
                .insert_resource_batch([(
                    &samples[0],
                    Some(&ResourceDetails {
                        rollup: None,
                        process_start_ticks: 3,
                        write_bps: (time == 101).then_some(1234),
                        finding: Some(finding.clone()),
                    }),
                )])
                .unwrap();
            if state == "triggered" {
                // Neither stale evidence nor a replay can overwrite the result.
                let original = finding.to_string();
                let report = json!({"status":"complete","top_files":[{"basename":"task.log","inode":u64::MAX}]});
                let stale = json!({"status":"unavailable"});
                store.finish_file_diagnosis(42, time, "{}", &stale).unwrap();
                store
                    .finish_file_diagnosis(42, time, &original, &report)
                    .unwrap();
                store
                    .finish_file_diagnosis(42, time, &original, &stale)
                    .unwrap();
            }
        }
        samples[0].timestamp_ns = 103;
        store
            .insert_resource_batch([(
                &samples[0],
                Some(&ResourceDetails {
                    rollup: None,
                    process_start_ticks: 4,
                    write_bps: Some(999),
                    finding: None,
                }),
            )])
            .unwrap();
        let app = awtest::init_service(
            App::new()
                .app_data(super::super::tests::test_app_state_with_genai_store(store))
                .service(list)
                .service(trend),
        )
        .await;
        let trend_url = "/metrics/resource-trend?pid=42&process_start_ticks=3&start_ns=100&end_ns=";
        let request = awtest::TestRequest::get()
            .uri(&format!("{trend_url}103"))
            .to_request();
        let body: serde_json::Value = awtest::call_and_read_body_json(&app, request).await;
        assert_eq!(body["points"].as_array().unwrap().len(), 2);
        assert_eq!(body["points"][0]["write_bps"], 1234);
        assert!(body["points"][1]["write_bps"].is_null());
        for invalid in [99, 601_000_000_000i64] {
            let request = awtest::TestRequest::get()
                .uri(&format!("{trend_url}{invalid}"))
                .to_request();
            assert_eq!(
                awtest::call_service(&app, request).await.status(),
                StatusCode::BAD_REQUEST
            );
        }
        for (params, expected) in [
            ("end_ns=102&pid=42&agent_name=agy", 2),
            ("start_ns=101&end_ns=101", 1),
            ("end_ns=102&limit=1", 1),
            ("end_ns=102&agent_name=other", 0),
            ("end_ns=102&pid=7", 0),
        ] {
            let req = awtest::TestRequest::get()
                .uri(&format!("/metrics/resource-anomalies?{params}"))
                .to_request();
            let body: serde_json::Value = awtest::call_and_read_body_json(&app, req).await;
            let rows = body["observations"].as_array().unwrap();
            assert_eq!(rows.len(), expected);
            if expected == 2 {
                assert_eq!(rows[0]["events"][0]["state"], "recovered");
                assert!(rows[0].get("file_diagnosis").is_none());
                assert_eq!(
                    rows[1]["file_diagnosis"]["top_files"][0]["inode_text"],
                    u64::MAX.to_string()
                );
                assert_eq!(
                    rows[1]["file_diagnosis"]["top_files"][0]["basename"],
                    "task.log"
                );
                assert_eq!(rows[1]["process_start_ticks"], 3);
            }
        }
        for invalid in ["limit=0", "limit=501", "pid=-1", "start_ns=10&end_ns=9"] {
            let req = awtest::TestRequest::get()
                .uri(&format!("/metrics/resource-anomalies?{invalid}"))
                .to_request();
            let response = awtest::call_service(&app, req).await;
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        }
    }
}
