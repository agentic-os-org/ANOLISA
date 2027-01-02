use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::path::Path;
use std::sync::Arc;

use actix_web::http::StatusCode;
use actix_web::{App, HttpResponse, test as awtest, web};

use super::{AuthMiddleware, DashboardAuth};
use crate::config::ServerAuthConfig;

const CONTAINMENT_ROUTE: &str = "/api/audit/cases/{case_id}/contain";
const CANONICAL: &str = "/api/audit/cases/case-1/contain";
const ENCODED_API: &str = "/%61pi/audit/cases/case-1/contain";
const ENCODED_CONTAIN: &str = "/api/audit/cases/case-1/%63ontain";
const REVIEW_ROUTE: &str = "/api/audit/cases/{case_id}/review";
const REVIEW: &str = "/api/audit/cases/case-1/review";

#[actix_web::test]
async fn workspace_snapshot_routes_require_credentials_on_loopback() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/ws-ckpt/{kind}/{id}/snapshots",
                web::head().to(|| async { HttpResponse::NoContent().finish() }),
            )
            .default_service(web::to(|| async { HttpResponse::Ok().finish() })),
    )
    .await;
    for uri in [
        "/api/ws-ckpt/diff",
        "/api/ws-ckpt/restore/prepare",
        "/api/ws-ckpt/restore/execute",
        "/api/ws-ckpt/restore/result",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345))
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }
    let response = awtest::call_service(
        &app,
        awtest::TestRequest::get()
            .uri("/api/ws-ckpt/session/fixture/snapshots")
            .peer_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345))
            .to_request(),
    )
    .await;
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    for (ip, expected) in [
        (Ipv4Addr::LOCALHOST, StatusCode::NO_CONTENT),
        (Ipv4Addr::new(192, 0, 2, 1), StatusCode::UNAUTHORIZED),
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::default()
                .method(actix_web::http::Method::HEAD)
                .uri("/api/ws-ckpt/session/fixture/snapshots")
                .peer_addr(SocketAddr::new(IpAddr::V4(ip), 12345))
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), expected);
    }
}

#[actix_web::test]
async fn containment_mutation_variants_fail_closed_without_credentials() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                CONTAINMENT_ROUTE,
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    for uri in [
        CANONICAL,
        ENCODED_API,
        ENCODED_CONTAIN,
        "/api/audit/cases/case-1/co%6Etain",
        "/api/audit/cases/case-1/co%6etain",
        "/api/audit/cases/case-1/contain/",
        "/%2561pi/audit/cases/case-1/contain",
        "/api/audit/cases/case-1/%",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .to_request(),
        )
        .await;
        assert_ne!(response.status(), StatusCode::OK, "{uri} bypassed auth");
    }
}

#[actix_web::test]
async fn case_review_mutation_fails_closed_without_credentials() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                REVIEW_ROUTE,
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    let response = awtest::call_service(
        &app,
        awtest::TestRequest::post()
            .uri(REVIEW)
            .peer_addr(loopback)
            .to_request(),
    )
    .await;

    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
}

/// The storage setting rewrites the runtime configuration file and is
/// re-read by every maintenance pass; zero disables the disk cap. It is a host
/// mutation like the enforcement bindings, so loopback is not enough.
#[actix_web::test]
async fn storage_config_mutation_fails_closed_without_credentials() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/storage/config",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    let response = awtest::call_service(
        &app,
        awtest::TestRequest::post()
            .uri("/api/storage/config")
            .peer_addr(loopback)
            .to_request(),
    )
    .await;
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

    // The credential still reaches the route: the gate is additive.
    let token = fixture.auth.token().unwrap_or_default().to_string();
    let response = awtest::call_service(
        &app,
        awtest::TestRequest::post()
            .uri("/api/storage/config")
            .peer_addr(loopback)
            .insert_header(("Authorization", format!("Bearer {token}")))
            .to_request(),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
}

#[actix_web::test]
async fn llm_preferences_get_fails_closed_without_credentials() {
    let fixture = AuthFixture::new();
    let token = fixture.auth.token().unwrap_or_default().to_string();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/preferences",
                web::get().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/preferences/export",
                web::get().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/preferences/turns",
                web::get().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);
    let llm_uris = [
        "/api/preferences?llm=true",
        "/%61pi/preferences?llm=true",
        "/api/preferences?llm=%74rue",
        "/api/preferences?%6clm=true",
        "/api/preferences?l%6cm=true",
        "/api/preferences?%6C%6Cm=true",
    ];

    for uri in llm_uris {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get()
                .uri(uri)
                .peer_addr(loopback)
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED, "{uri}");

        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get()
                .uri(uri)
                .peer_addr(loopback)
                .insert_header(("Authorization", format!("Bearer {token}")))
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK, "{uri}");
    }

    for uri in [
        "/api/preferences",
        "/api/preferences?llm=false",
        "/api/preferences/export?llm=true",
        "/api/preferences/turns?llm=true",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get()
                .uri(uri)
                .peer_addr(loopback)
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK, "{uri}");
    }
}

#[test]
fn duplicate_preferences_llm_values_fail_query_parsing() {
    for query in ["llm=false&llm=true", "llm=true&llm=false"] {
        assert!(
            web::Query::<crate::preferences::api::PreferencesQuery>::from_query(query).is_err(),
            "{query}"
        );
    }
}

#[actix_web::test]
async fn authenticated_encoded_mutations_only_reach_matching_routes() {
    let fixture = AuthFixture::new();
    let token = fixture.auth.token().unwrap_or_default().to_string();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                CONTAINMENT_ROUTE,
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    for uri in [CANONICAL, ENCODED_API, ENCODED_CONTAIN] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .insert_header(("Authorization", format!("Bearer {token}")))
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK, "{uri} did not route");
    }

    for uri in [
        "/api/audit/cases/case-1/contain/",
        "/%2561pi/audit/cases/case-1/contain",
        "/api/audit/cases/case-1/%",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .insert_header(("Authorization", format!("Bearer {token}")))
                .to_request(),
        )
        .await;
        assert_ne!(
            response.status(),
            StatusCode::OK,
            "{uri} unexpectedly routed"
        );
    }
}

/// The credential gate exists because "loopback is a network location, not an
/// authorization boundary: unprivileged local processes must not be able to use
/// the root server as a confused deputy" (the rationale on the gate itself).
/// Two mutations that fit that description were missing from its list:
/// `POST /api/optimize/config` rewrites where the root server sends its stored
/// LLM credential, and `POST /api/agent-health/{pid}/restart` kills and
/// re-execs an agent process as root.
#[actix_web::test]
async fn privileged_mutations_fail_closed_without_credentials() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/metrics/file-diagnosis",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/tokenless/refresh",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/optimize/config",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/agent-health/{pid}/restart",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/optimize/config",
                web::get().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    for uri in [
        "/api/metrics/file-diagnosis",
        "/api/optimize/config",
        "/api/agent-health/4242/restart",
        "/api/tokenless/refresh",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .to_request(),
        )
        .await;
        assert_ne!(response.status(), StatusCode::OK, "{uri} bypassed auth");
    }

    // The gate is for mutations only: reading the same configuration over
    // loopback stays available, so the dashboard keeps working.
    let response = awtest::call_service(
        &app,
        awtest::TestRequest::get()
            .uri("/api/optimize/config")
            .peer_addr(loopback)
            .to_request(),
    )
    .await;
    assert_eq!(
        response.status(),
        StatusCode::OK,
        "a loopback read must still pass"
    );
}

/// A caller that does hold the credential keeps full access, so the gate does
/// not break the dashboard's own writes.
#[actix_web::test]
async fn privileged_mutations_accept_a_valid_credential() {
    let fixture = AuthFixture::new();
    let token = fixture
        .auth
        .read_token_from_file()
        .expect("the fixture writes a token file");
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/tokenless/refresh",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/optimize/config",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/agent-health/{pid}/restart",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    for uri in [
        "/api/optimize/config",
        "/api/agent-health/4242/restart",
        "/api/tokenless/refresh",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .insert_header(("Authorization", format!("Bearer {token}")))
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK, "{uri} did not route");
    }
}

/// Endpoints that spend the stored LLM credential are host actions too: a
/// loopback caller must not be able to run up the configured account without
/// ever holding the dashboard credential.
#[actix_web::test]
async fn llm_spending_mutations_fail_closed_without_credentials() {
    let fixture = AuthFixture::new();
    let token = fixture
        .auth
        .read_token_from_file()
        .expect("the fixture writes a token file");
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/sessions/search",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/causal-attribution",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/reuse/judge",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/optimize/sessions/{session_id}/{dimension}",
                web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

    for uri in [
        "/api/sessions/search",
        "/api/causal-attribution",
        "/api/reuse/judge",
        "/api/optimize/sessions/session-1/perf",
    ] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED, "{uri}");

        let response = awtest::call_service(
            &app,
            awtest::TestRequest::post()
                .uri(uri)
                .peer_addr(loopback)
                .insert_header(("Authorization", format!("Bearer {token}")))
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK, "{uri} did not route");
    }

    // A path with the wrong number of segments is not the spending route.
    let response = awtest::call_service(
        &app,
        awtest::TestRequest::post()
            .uri("/api/optimize/sessions/session-1")
            .peer_addr(loopback)
            .to_request(),
    )
    .await;
    assert_eq!(
        response.status(),
        StatusCode::NOT_FOUND,
        "an unregistered shape must not be gated as the spending route"
    );
}

#[actix_web::test]
async fn remote_encoded_api_paths_share_canonical_auth_classification() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .default_service(web::to(|| async { HttpResponse::Ok().finish() })),
    )
    .await;
    let remote = SocketAddr::new(IpAddr::V4(Ipv4Addr::new(192, 0, 2, 10)), 12345);

    for uri in ["/%61pi/unknown", "/api%2Funknown", "/api/unknown/"] {
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get()
                .uri(uri)
                .peer_addr(remote)
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED, "{uri}");
    }
}

struct AuthFixture {
    auth: Arc<DashboardAuth>,
    directory: std::path::PathBuf,
}

impl AuthFixture {
    fn new() -> Self {
        let directory = std::env::temp_dir().join(format!("auth-path-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&directory).expect("auth fixture directory should exist");
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            Path::new(&directory),
        ));
        Self { auth, directory }
    }
}

impl Drop for AuthFixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.directory);
    }
}

#[actix_web::test]
async fn tokenless_record_routes_require_a_dashboard_credential() {
    let fixture = AuthFixture::new();
    let app = awtest::init_service(
        App::new()
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .route(
                "/api/tokenless/records",
                web::get().to(|| async { HttpResponse::Ok().finish() }),
            )
            .route(
                "/api/tokenless/records/{id}",
                web::get().to(|| async { HttpResponse::Ok().finish() }),
            ),
    )
    .await;
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);
    let token = fixture.auth.read_token_from_file().unwrap();
    for uri in [
        "/api/tokenless/records",
        "/%61pi/tokenless/records",
        "/api/tokenless/%72ecords",
        "/api/tokenless/records/1",
        "/%61pi/tokenless/records/1",
    ] {
        let request = awtest::TestRequest::get()
            .uri(uri)
            .peer_addr(loopback)
            .to_request();
        assert_eq!(
            awtest::call_service(&app, request).await.status(),
            StatusCode::UNAUTHORIZED
        );
        let request = awtest::TestRequest::get()
            .uri(uri)
            .peer_addr(loopback)
            .insert_header(("Authorization", format!("Bearer {token}")))
            .to_request();
        assert_eq!(
            awtest::call_service(&app, request).await.status(),
            StatusCode::OK
        );
    }
}

#[actix_web::test]
async fn configured_tokenless_savings_queries_require_credentials() {
    let fixture = AuthFixture::new();
    let credential = fixture.directory.join("service-token");
    std::fs::write(&credential, "service-fixture").unwrap();
    let config = fixture.directory.join("query.json");
    std::fs::write(
        &config,
        serde_json::json!({"tokenless_api":{
            "url":"http://127.0.0.1:7397", "credential_file":credential
        }})
        .to_string(),
    )
    .unwrap();
    let client = super::super::tokenless::QueryClient::from_config_path(Some(&config))
        .unwrap()
        .unwrap();
    let app = awtest::init_service(
        App::new()
            .app_data(web::Data::new(client))
            .wrap(AuthMiddleware::new(Arc::clone(&fixture.auth)))
            .default_service(web::to(|| async { HttpResponse::Ok().finish() })),
    )
    .await;
    let token = fixture.auth.read_token_from_file().unwrap();
    let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);
    for uri in [
        "/api/token-savings",
        "/api/token-savings/session/fixture",
        "/%61pi/token-savings",
        "/api/token-savings/%73ession/fixture",
    ] {
        let request = awtest::TestRequest::get()
            .uri(uri)
            .peer_addr(loopback)
            .to_request();
        assert_eq!(
            awtest::call_service(&app, request).await.status(),
            StatusCode::UNAUTHORIZED,
            "{uri}"
        );
        let request = awtest::TestRequest::get()
            .uri(uri)
            .peer_addr(loopback)
            .insert_header(("Authorization", format!("Bearer {token}")))
            .to_request();
        assert_eq!(
            awtest::call_service(&app, request).await.status(),
            StatusCode::OK,
            "{uri}"
        );
    }
}

#[actix_web::test]
async fn security_proxy_reads_require_an_enabled_dashboard_credential() {
    let fixture = AuthFixture::new();
    let token = fixture.auth.token().unwrap();
    let disabled = Arc::new(DashboardAuth::init(
        &ServerAuthConfig { enabled: false },
        &fixture.directory,
    ));
    for (auth, enabled) in [(Arc::clone(&fixture.auth), true), (disabled, false)] {
        let app = awtest::init_service(
            App::new()
                .wrap(AuthMiddleware::new(auth))
                .default_service(web::to(|| async { HttpResponse::NoContent().finish() })),
        )
        .await;
        let local_read = |uri: &str| {
            awtest::TestRequest::get()
                .uri(uri)
                .peer_addr(SocketAddr::from((Ipv4Addr::LOCALHOST, 12345)))
                .insert_header(("Host", "localhost"))
        };
        for uri in [
            "/api/security",
            "/api/security/status",
            "/api/security/observability/timeline",
        ] {
            let response = awtest::call_service(&app, local_read(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        }
        let request = local_read("/api/security/status")
            .insert_header(("Authorization", format!("Bearer {token}")))
            .to_request();
        let response = awtest::call_service(&app, request).await;
        let expected = if enabled {
            StatusCode::NO_CONTENT
        } else {
            StatusCode::UNAUTHORIZED
        };
        assert_eq!(response.status(), expected);
        let response =
            awtest::call_service(&app, local_read("/api/security-summary").to_request()).await;
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
    }
}
