//! In-house Prometheus registry (text format 0.0.4). Fixed families, fixed
//! buckets, one mutex; no dependency.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use crate::observation::{Observation, PluginOutcome, PolicyOutcome};
use crate::redaction::label_value;

/// Most labelled series kept across all families. New label sets beyond it
/// are counted under the `OTHER` route or backend label instead.
pub const MAX_SERIES: usize = 1024;
/// Route or backend label used once `MAX_SERIES` is reached.
pub const OTHER: &str = "_other";
/// Route label of requests that matched no route.
pub const UNMATCHED: &str = "_none";

const PREFIX: &str = "gatewayd_";
const DURATION_BUCKETS: [f64; 12] = [
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0,
];
/// Sub-millisecond resolution for the gateway's own processing time.
const STAGE_BUCKETS: [f64; 10] = [
    0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1,
];

#[derive(Debug, Clone)]
struct Histogram {
    bounds: &'static [f64],
    counts: Vec<u64>,
    count: u64,
    sum: f64,
}

impl Histogram {
    fn new(bounds: &'static [f64]) -> Self {
        Self {
            bounds,
            counts: vec![0; bounds.len()],
            count: 0,
            sum: 0.0,
        }
    }

    fn observe(&mut self, value: Duration) {
        let seconds = value.as_secs_f64();
        for (bound, count) in self.bounds.iter().zip(self.counts.iter_mut()) {
            if seconds <= *bound {
                *count += 1;
            }
        }
        self.count += 1;
        self.sum += seconds;
    }
}

type Gauge = Box<dyn Fn() -> f64 + Send + Sync>;
type LabelledGauge = Box<dyn Fn() -> Vec<(String, f64)> + Send + Sync>;

struct Source {
    name: &'static str,
    help: &'static str,
    kind: &'static str,
    read: Gauge,
}

struct LabelledSource {
    name: &'static str,
    help: &'static str,
    label: &'static str,
    read: LabelledGauge,
}

#[derive(Default)]
struct Inner {
    series: usize,
    requests: BTreeMap<(String, &'static str, &'static str), u64>,
    request_duration: BTreeMap<String, Histogram>,
    stage_pre_upstream: Option<Histogram>,
    upstream_time: BTreeMap<String, Histogram>,
    overload: u64,
    reloads: BTreeMap<&'static str, u64>,
    last_reload_seconds: Option<f64>,
    retained_generations: Option<u64>,
    auth_rejections: BTreeMap<(String, &'static str), u64>,
    rate_limited: BTreeMap<String, u64>,
    plugin_failures: BTreeMap<(String, &'static str), u64>,
    sources: Vec<Source>,
    labelled_sources: Vec<LabelledSource>,
}

/// Returns the map entry for `key`, or for `overflow` once `MAX_SERIES`
/// label sets exist. `series` counts label sets across all families.
fn slot<'m, K: Ord, V>(
    map: &'m mut BTreeMap<K, V>,
    key: K,
    overflow: K,
    series: &mut usize,
    new: impl FnOnce() -> V,
) -> &'m mut V {
    let key = if map.contains_key(&key) || *series < MAX_SERIES {
        key
    } else {
        overflow
    };
    if !map.contains_key(&key) {
        *series += 1;
    }
    map.entry(key).or_insert_with(new)
}

/// The process-wide metrics registry.
pub struct Metrics {
    inner: Mutex<Inner>,
    active_streams: AtomicI64,
    version: &'static str,
}

/// Decrements `active_streams` when the stream ends.
pub struct StreamGuard(Arc<Metrics>);

impl Drop for StreamGuard {
    fn drop(&mut self) {
        self.0.active_streams.fetch_sub(1, Ordering::Relaxed);
    }
}

impl Metrics {
    /// `version` is reported in `gatewayd_build_info`.
    pub fn new(version: &'static str) -> Arc<Self> {
        Arc::new(Self {
            inner: Mutex::new(Inner::default()),
            active_streams: AtomicI64::new(0),
            version,
        })
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        // A panic while holding the lock leaves plain counters behind; they
        // are still safe to read and update.
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Records one finished request.
    pub fn observe(&self, obs: &Observation<'_>) {
        let route = obs.route_id.unwrap_or(UNMATCHED).to_string();
        let class = status_class(obs.status);
        let error = obs.error.unwrap_or("none");
        let mut inner = self.lock();
        let Inner {
            series,
            requests,
            request_duration,
            stage_pre_upstream,
            upstream_time,
            overload,
            auth_rejections,
            rate_limited,
            plugin_failures,
            ..
        } = &mut *inner;
        *slot(
            requests,
            (route.clone(), class, error),
            (OTHER.to_string(), class, error),
            series,
            || 0,
        ) += 1;
        slot(
            request_duration,
            route.clone(),
            OTHER.to_string(),
            series,
            || Histogram::new(&DURATION_BUCKETS),
        )
        .observe(obs.duration);
        if let Some(pre) = obs.pre_upstream {
            stage_pre_upstream
                .get_or_insert_with(|| Histogram::new(&STAGE_BUCKETS))
                .observe(pre);
        }
        if let (Some(backend), Some(time)) = (obs.backend_id, obs.upstream_time) {
            slot(
                upstream_time,
                backend.to_string(),
                OTHER.to_string(),
                series,
                || Histogram::new(&DURATION_BUCKETS),
            )
            .observe(time);
        }
        if obs.error == Some("overloaded") {
            *overload += 1;
        }
        match obs.policy {
            Some(PolicyOutcome::AuthRejected { reason }) => {
                *slot(
                    auth_rejections,
                    (route.clone(), reason),
                    (OTHER.to_string(), reason),
                    series,
                    || 0,
                ) += 1;
            }
            Some(PolicyOutcome::RateLimited) => {
                *slot(rate_limited, route.clone(), OTHER.to_string(), series, || 0) += 1;
            }
            _ => {}
        }
        let failure = match obs.plugin {
            Some(PluginOutcome::Failed { code }) => Some(code),
            Some(PluginOutcome::Overloaded) => Some("plugin_overloaded"),
            _ => None,
        };
        if let Some(code) = failure {
            *slot(
                plugin_failures,
                (route, code),
                (OTHER.to_string(), code),
                series,
                || 0,
            ) += 1;
        }
    }

    /// Counts one more active stream until the guard is dropped.
    pub fn stream_started(self: &Arc<Self>) -> StreamGuard {
        self.active_streams.fetch_add(1, Ordering::Relaxed);
        StreamGuard(Arc::clone(self))
    }

    /// Records a reload outcome (closed set) and its time (Unix seconds).
    pub fn reload_result(&self, result: &'static str, unix_seconds: f64) {
        let mut inner = self.lock();
        *inner.reloads.entry(result).or_insert(0) += 1;
        inner.last_reload_seconds = Some(unix_seconds);
    }

    /// Number of configuration generations still serving requests.
    pub fn set_retained_generations(&self, count: u64) {
        self.lock().retained_generations = Some(count);
    }

    /// Drops every series whose route label `keep` rejects (`_none` and
    /// `_other` are always kept). Called after a reload removed routes.
    pub fn retain_routes(&self, keep: &dyn Fn(&str) -> bool) {
        let kept = |route: &str| route == UNMATCHED || route == OTHER || keep(route);
        let mut inner = self.lock();
        let before = inner.requests.len()
            + inner.request_duration.len()
            + inner.auth_rejections.len()
            + inner.rate_limited.len()
            + inner.plugin_failures.len();
        inner.requests.retain(|(r, _, _), _| kept(r));
        inner.request_duration.retain(|r, _| kept(r));
        inner.auth_rejections.retain(|(r, _), _| kept(r));
        inner.rate_limited.retain(|r, _| kept(r));
        inner.plugin_failures.retain(|(r, _), _| kept(r));
        let after = inner.requests.len()
            + inner.request_duration.len()
            + inner.auth_rejections.len()
            + inner.rate_limited.len()
            + inner.plugin_failures.len();
        inner.series -= before - after;
    }

    /// Adds an unlabelled gauge read at scrape time.
    pub fn register_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) {
        self.register(name, help, "gauge", read);
    }

    /// Adds an unlabelled counter read at scrape time.
    pub fn register_counter(
        &self,
        name: &'static str,
        help: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) {
        self.register(name, help, "counter", read);
    }

    fn register(
        &self,
        name: &'static str,
        help: &'static str,
        kind: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) {
        self.lock().sources.push(Source {
            name,
            help,
            kind,
            read: Box::new(read),
        });
    }

    /// Adds a gauge with one label (a configuration id) read at scrape time.
    pub fn register_labelled_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        label: &'static str,
        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
    ) {
        self.lock().labelled_sources.push(LabelledSource {
            name,
            help,
            label,
            read: Box::new(read),
        });
    }

    /// The Prometheus text exposition (format 0.0.4).
    pub fn render(&self) -> String {
        let inner = self.lock();
        let mut out = String::new();
        header(&mut out, "build_info", "Build information.", "gauge");
        let _ = writeln!(
            out,
            "{PREFIX}build_info{{version=\"{}\"}} 1",
            label_value(self.version)
        );

        header(
            &mut out,
            "requests_total",
            "Requests by route, status class and gateway error code.",
            "counter",
        );
        for ((route, class, error), value) in &inner.requests {
            let _ = writeln!(
                out,
                "{PREFIX}requests_total{{route=\"{}\",status_class=\"{class}\",error=\"{error}\"}} {value}",
                label_value(route)
            );
        }
        histograms(
            &mut out,
            "request_duration_seconds",
            "Request duration by route.",
            "route",
            &inner.request_duration,
        );
        if let Some(stage) = &inner.stage_pre_upstream {
            let mut one = BTreeMap::new();
            one.insert("pre_upstream".to_string(), stage.clone());
            histograms(
                &mut out,
                "stage_duration_seconds",
                "Gateway processing time before the upstream is chosen.",
                "stage",
                &one,
            );
        }
        histograms(
            &mut out,
            "upstream_response_seconds",
            "Time from choosing the upstream to its response head, by backend.",
            "backend",
            &inner.upstream_time,
        );
        header(
            &mut out,
            "overload_rejections_total",
            "Requests refused because max_in_flight was reached.",
            "counter",
        );
        let _ = writeln!(out, "{PREFIX}overload_rejections_total {}", inner.overload);
        header(&mut out, "active_streams", "Open stream requests.", "gauge");
        let _ = writeln!(
            out,
            "{PREFIX}active_streams {}",
            self.active_streams.load(Ordering::Relaxed).max(0)
        );
        header(&mut out, "reload_total", "Reloads by result.", "counter");
        for (result, value) in &inner.reloads {
            let _ = writeln!(out, "{PREFIX}reload_total{{result=\"{result}\"}} {value}");
        }
        if let Some(seconds) = inner.last_reload_seconds {
            header(
                &mut out,
                "last_reload_timestamp_seconds",
                "Time of the last reload attempt.",
                "gauge",
            );
            let _ = writeln!(out, "{PREFIX}last_reload_timestamp_seconds {seconds}");
        }
        if let Some(count) = inner.retained_generations {
            header(
                &mut out,
                "retained_generations",
                "Configuration generations still serving requests.",
                "gauge",
            );
            let _ = writeln!(out, "{PREFIX}retained_generations {count}");
        }
        labelled_counters(
            &mut out,
            "auth_rejections_total",
            "Requests rejected by a JWT policy, by route and reason.",
            &inner
                .auth_rejections
                .iter()
                .map(|((r, reason), v)| {
                    (
                        format!("route=\"{}\",reason=\"{reason}\"", label_value(r)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "rate_limited_total",
            "Requests rejected by a local rate limit, by route.",
            &inner
                .rate_limited
                .iter()
                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "plugin_failures_total",
            "Lua plugin failures by route and code.",
            &inner
                .plugin_failures
                .iter()
                .map(|((r, code), v)| (format!("route=\"{}\",code=\"{code}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        for source in &inner.sources {
            header(&mut out, source.name, source.help, source.kind);
            let _ = writeln!(out, "{PREFIX}{} {}", source.name, (source.read)());
        }
        for source in &inner.labelled_sources {
            header(&mut out, source.name, source.help, "gauge");
            for (label, value) in (source.read)() {
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{}=\"{}\"}} {value}",
                    source.name,
                    source.label,
                    label_value(&label)
                );
            }
        }
        for (name, help, value) in process_metrics() {
            let _ = writeln!(
                out,
                "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {value}"
            );
        }
        out
    }

    /// Number of labelled series currently kept (for tests and the cap).
    pub fn series(&self) -> usize {
        self.lock().series
    }
}

fn status_class(status: Option<u16>) -> &'static str {
    match status {
        Some(100..=199) => "1xx",
        Some(200..=299) => "2xx",
        Some(300..=399) => "3xx",
        Some(400..=499) => "4xx",
        Some(500..=599) => "5xx",
        _ => "none",
    }
}

fn header(out: &mut String, name: &str, help: &str, kind: &str) {
    let _ = writeln!(
        out,
        "# HELP {PREFIX}{name} {help}\n# TYPE {PREFIX}{name} {kind}"
    );
}

fn labelled_counters(out: &mut String, name: &str, help: &str, rows: &[(String, u64)]) {
    header(out, name, help, "counter");
    for (labels, value) in rows {
        let _ = writeln!(out, "{PREFIX}{name}{{{labels}}} {value}");
    }
}

fn histograms(
    out: &mut String,
    name: &str,
    help: &str,
    label: &str,
    series: &BTreeMap<String, Histogram>,
) {
    header(out, name, help, "histogram");
    for (key, h) in series {
        let key = label_value(key);
        for (bound, count) in h.bounds.iter().zip(&h.counts) {
            let _ = writeln!(
                out,
                "{PREFIX}{name}_bucket{{{label}=\"{key}\",le=\"{bound}\"}} {count}"
            );
        }
        let _ = writeln!(
            out,
            "{PREFIX}{name}_bucket{{{label}=\"{key}\",le=\"+Inf\"}} {}\n{PREFIX}{name}_sum{{{label}=\"{key}\"}} {}\n{PREFIX}{name}_count{{{label}=\"{key}\"}} {}",
            h.count, h.sum, h.count
        );
    }
}

/// Resident memory and open file descriptors, read from `/proc` at scrape
/// time. Empty where `/proc` does not exist (macOS).
fn process_metrics() -> Vec<(&'static str, &'static str, f64)> {
    let mut out = Vec::new();
    if let Ok(statm) = std::fs::read_to_string("/proc/self/statm")
        && let Some(pages) = statm
            .split_whitespace()
            .nth(1)
            .and_then(|p| p.parse::<f64>().ok())
    {
        out.push((
            "process_resident_memory_bytes",
            "Resident memory size in bytes.",
            pages * 4096.0,
        ));
    }
    if let Ok(entries) = std::fs::read_dir("/proc/self/fd") {
        out.push((
            "process_open_fds",
            "Number of open file descriptors.",
            entries.count() as f64,
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obs(route: Option<&'static str>, status: u16) -> Observation<'static> {
        Observation {
            route_id: route,
            status: Some(status),
            duration: Duration::from_millis(3),
            ..Observation::default()
        }
    }

    #[test]
    fn requests_are_counted_by_route_class_and_error() {
        let m = Metrics::new("0.1.0");
        m.observe(&obs(Some("api"), 200));
        m.observe(&obs(Some("api"), 201));
        m.observe(&Observation {
            error: Some("no_route"),
            ..obs(None, 404)
        });
        let text = m.render();
        assert!(text.contains(
            "gatewayd_requests_total{route=\"api\",status_class=\"2xx\",error=\"none\"} 2"
        ));
        assert!(text.contains(
            "gatewayd_requests_total{route=\"_none\",status_class=\"4xx\",error=\"no_route\"} 1"
        ));
        assert!(text.contains("gatewayd_build_info{version=\"0.1.0\"} 1"));
    }

    #[test]
    fn histogram_buckets_are_cumulative() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("api"), 200)); // 3 ms
        let text = m.render();
        assert!(
            text.contains("gatewayd_request_duration_seconds_bucket{route=\"api\",le=\"0.005\"} 1")
        );
        assert!(
            text.contains("gatewayd_request_duration_seconds_bucket{route=\"api\",le=\"+Inf\"} 1")
        );
        assert!(text.contains("gatewayd_request_duration_seconds_count{route=\"api\"} 1"));
    }

    #[test]
    fn series_are_capped_and_overflow_to_other() {
        let m = Metrics::new("t");
        let routes: Vec<String> = (0..2 * MAX_SERIES).map(|i| format!("r{i}")).collect();
        for route in &routes {
            let route: &'static str = Box::leak(route.clone().into_boxed_str());
            m.observe(&obs(Some(route), 200));
        }
        // Each request adds a requests_total and a duration series.
        assert!(m.series() <= MAX_SERIES + 2, "{}", m.series());
        let text = m.render();
        assert!(text.contains("route=\"_other\""));
        assert!(!text.contains(&format!("route=\"r{}\"", 2 * MAX_SERIES - 1)));
    }

    #[test]
    fn removed_routes_are_pruned() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("old"), 200));
        m.observe(&obs(Some("new"), 200));
        let before = m.series();
        m.retain_routes(&|r| r == "new");
        assert!(m.series() < before);
        let text = m.render();
        assert!(!text.contains("route=\"old\""));
        assert!(text.contains("route=\"new\""));
    }

    #[test]
    fn policy_and_plugin_outcomes_have_their_own_families() {
        let m = Metrics::new("t");
        m.observe(&Observation {
            policy: Some(PolicyOutcome::AuthRejected { reason: "expired" }),
            ..obs(Some("api"), 401)
        });
        m.observe(&Observation {
            policy: Some(PolicyOutcome::RateLimited),
            ..obs(Some("api"), 429)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Overloaded),
            ..obs(Some("api"), 503)
        });
        let text = m.render();
        assert!(
            text.contains("gatewayd_auth_rejections_total{route=\"api\",reason=\"expired\"} 1")
        );
        assert!(text.contains("gatewayd_rate_limited_total{route=\"api\"} 1"));
        assert!(text.contains(
            "gatewayd_plugin_failures_total{route=\"api\",code=\"plugin_overloaded\"} 1"
        ));
    }

    #[test]
    fn active_streams_follow_their_guards() {
        let m = Metrics::new("t");
        let a = m.stream_started();
        let _b = m.stream_started();
        assert!(m.render().contains("gatewayd_active_streams 2"));
        drop(a);
        assert!(m.render().contains("gatewayd_active_streams 1"));
    }

    #[test]
    fn registered_sources_are_read_at_scrape() {
        let m = Metrics::new("t");
        let value = Arc::new(AtomicI64::new(3));
        let read = Arc::clone(&value);
        m.register_gauge("in_flight", "Requests in flight.", move || {
            read.load(Ordering::Relaxed) as f64
        });
        assert!(m.render().contains("gatewayd_in_flight 3"));
        value.store(5, Ordering::Relaxed);
        assert!(m.render().contains("gatewayd_in_flight 5"));
    }

    #[test]
    fn every_series_line_belongs_to_a_declared_family() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("api"), 200));
        m.reload_result("ok", 1.0);
        let text = m.render();
        let declared: Vec<&str> = text
            .lines()
            .filter_map(|l| l.strip_prefix("# TYPE "))
            .map(|l| l.split(' ').next().unwrap())
            .collect();
        for line in text.lines().filter(|l| !l.starts_with('#')) {
            let name = line.split(['{', ' ']).next().unwrap();
            let family = ["_bucket", "_sum", "_count"]
                .iter()
                .find_map(|s| name.strip_suffix(s))
                .filter(|f| declared.contains(f))
                .unwrap_or(name);
            assert!(declared.contains(&family), "undeclared: {line}");
        }
    }
}
