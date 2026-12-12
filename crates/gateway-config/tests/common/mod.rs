#![allow(dead_code)]

use serde_json::{Value, json};

/// The servable minimal configuration used across tests.
pub fn minimal() -> Value {
    json!({
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": { "name": "test" },
        "spec": {
            "listeners": [
                { "id": "http", "address": "127.0.0.1:8080", "protocol": "HTTP", "http2": false }
            ],
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090", "log_level": "info" },
            "limits": { "max_in_flight": 1024, "max_header_bytes": 32768, "max_body_bytes": 16777216 },
            "timeouts": { "connect_ms": 1000, "upstream_header_ms": 5000, "idle_ms": 60000, "total_ms": 30000 },
            "backends": [
                {
                    "id": "echo",
                    "protocol": "HTTP1",
                    "load_balancing": "round_robin",
                    "endpoints": [ { "address": "127.0.0.1:9000", "weight": 1 } ],
                    "tls": { "enabled": false }
                }
            ],
            "routes": [
                {
                    "id": "echo-route",
                    "listener_id": "http",
                    "hostnames": ["api.localhost"],
                    "matches": [
                        { "path": { "type": "PathPrefix", "value": "/api" }, "methods": ["GET", "POST"] }
                    ],
                    "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
                    "policy_ids": [],
                    "plugin_ids": []
                }
            ],
            "policies": [],
            "plugins": []
        }
    })
}

pub fn bytes(value: &Value) -> Vec<u8> {
    serde_json::to_vec(value).unwrap()
}
