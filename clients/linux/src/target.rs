//! `--private NAME` to one app instance (pid plus /proc start time).
//!
//! Candidates are the processes that own a top-level window (X11) or an
//! AT-SPI application (both sessions). NAME matches the process name
//! (/proc/PID/comm), its executable's file name, its X11 WM_CLASS or its
//! AT-SPI application name, case-insensitively; `pid:N` names one process.
//! More than one instance is refused: the user must pick one.

use std::time::{Duration, Instant};

use freefall_client_core::privacy::TargetBinding;

#[derive(Debug, Clone, PartialEq)]
pub struct Candidate {
    pub binding: TargetBinding,
    pub names: Vec<String>,
}

pub fn resolve(query: &str, candidates: &[Candidate]) -> Result<TargetBinding, String> {
    let q = query.trim();
    match hits(query, candidates)?.as_slice() {
        [one] => Ok(*one),
        [] => Err(format!(
            "--private {q}: no app with a window or accessibility tree has that name"
        )),
        many => Err(format!(
            "--private {q}: {} running instances; pick one with --private pid:N ({})",
            many.len(),
            many.iter().map(|b| b.pid.to_string()).collect::<Vec<_>>().join(", ")
        )),
    }
}

/// Like [`resolve`], but while no candidate has the name yet, asks again for
/// fresh candidates until `wait` has passed. Apps register on the AT-SPI bus
/// only after the client turns accessibility on (org.a11y.Status.IsEnabled),
/// a moment after the first lookup, and on Wayland that bus is the only
/// source of candidates: without the wait, the first `--private` run after
/// login fails. A match, several matches or a malformed query answer at once.
pub fn resolve_waiting(
    query: &str,
    wait: Duration,
    poll: Duration,
    mut candidates: impl FnMut() -> Vec<Candidate>,
) -> Result<TargetBinding, String> {
    let deadline = Instant::now() + wait;
    loop {
        let list = merge(candidates());
        if !hits(query, &list)?.is_empty() || Instant::now() >= deadline {
            return resolve(query, &list);
        }
        std::thread::sleep(poll);
    }
}

fn requested_pid(query: &str) -> Result<Option<u32>, String> {
    query
        .trim()
        .strip_prefix("pid:")
        .map(|s| s.parse().map_err(|_| "pid:N needs a number".to_string()))
        .transpose()
}

/// A name lookup needs all applications. For pid:N, keep checking every
/// connection's pid but avoid a blocking Name call to unrelated applications.
#[cfg(any(target_os = "linux", test))]
pub(crate) fn registered_apps(src: &mut dyn crate::atspi::Source, query: Option<&str>) -> Vec<(u32, String)> {
    let wanted = query.and_then(|s| requested_pid(s).ok().flatten());
    let mut out = Vec::new();
    for app in src.apps().unwrap_or_default() {
        let Some(pid) = src.pid(&app.bus) else { continue };
        if wanted.is_some_and(|n| n != pid) {
            continue;
        }
        if let Some(name) = src.app_name(&app) {
            out.push((pid, name));
        }
    }
    out
}

/// The instances `query` names, sorted and without duplicates.
fn hits(query: &str, candidates: &[Candidate]) -> Result<Vec<TargetBinding>, String> {
    let q = query.trim();
    if q.is_empty() {
        return Err("--private needs an app name".into());
    }
    let mut hits: Vec<TargetBinding> = Vec::new();
    if let Some(pid) = requested_pid(q)? {
        hits.extend(candidates.iter().filter(|c| c.binding.pid == pid).map(|c| c.binding));
    } else {
        let q = q.to_lowercase();
        hits.extend(
            candidates
                .iter()
                .filter(|c| c.names.iter().any(|n| n.trim().to_lowercase() == q))
                .map(|c| c.binding),
        );
    }
    hits.dedup();
    hits.sort_by_key(|b| (b.pid, b.start_time));
    hits.dedup();
    Ok(hits)
}

/// Merge candidates of the same instance, keeping every name.
pub fn merge(mut list: Vec<Candidate>) -> Vec<Candidate> {
    let mut out: Vec<Candidate> = Vec::new();
    list.sort_by_key(|c| (c.binding.pid, c.binding.start_time));
    for c in list {
        match out.last_mut() {
            Some(last) if last.binding == c.binding => {
                for n in c.names {
                    if !last.names.contains(&n) {
                        last.names.push(n);
                    }
                }
            }
            _ => out.push(c),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn c(pid: u32, names: &[&str]) -> Candidate {
        Candidate {
            binding: TargetBinding {
                pid,
                start_time: pid as u64 * 10,
            },
            names: names.iter().map(|s| s.to_string()).collect(),
        }
    }

    #[test]
    fn resolves_one_instance_and_refuses_ambiguity() {
        let list = merge(vec![
            c(10, &["gedit"]),
            c(10, &["org.gnome.gedit", "gedit"]),
            c(20, &["firefox"]),
            c(30, &["firefox"]),
        ]);
        assert_eq!(list.len(), 3);
        assert_eq!(list[0].names, vec!["gedit", "org.gnome.gedit"]);
        assert_eq!(
            resolve("GEdit", &list),
            Ok(TargetBinding {
                pid: 10,
                start_time: 100
            })
        );
        assert_eq!(resolve("org.gnome.gedit", &list).unwrap().pid, 10);
        assert!(resolve("firefox", &list).unwrap_err().contains("2 running instances"));
        assert_eq!(resolve("pid:30", &list).unwrap().pid, 30);
        assert!(resolve("pid:99", &list).is_err());
        assert!(resolve("pid:x", &list).is_err());
        assert!(resolve("vim", &list).is_err());
        assert!(resolve(" ", &list).is_err());
    }

    const POLL: Duration = Duration::from_millis(1);

    #[test]
    fn pid_lookup_only_asks_matching_connections_for_their_app_name() {
        use crate::atspi::tests::{FakeBus, obj};

        let mut bus = FakeBus::fixture();
        let root = "/org/a11y/atspi/accessible/root";
        let app = obj(":1.5", root);
        let second = obj(":1.7", root);
        let copy = bus.nodes[&app].clone();
        bus.nodes.insert(second.clone(), copy);
        let found = registered_apps(&mut bus, Some("  pid:010  "));
        assert_eq!(found.len(), 2);
        assert!(found.iter().all(|(pid, _)| *pid == 10));
        assert_eq!(bus.info_reads, [app, second]);

        bus.info_reads.clear();
        assert!(registered_apps(&mut bus, Some("pid:99")).is_empty());
        assert!(bus.info_reads.is_empty());
    }

    #[test]
    fn named_lookup_still_reads_all_registered_applications() {
        use crate::atspi::tests::FakeBus;

        let mut bus = FakeBus::fixture();
        let all = registered_apps(&mut bus, None);
        assert_eq!(all.len(), 2);
        assert_eq!(registered_apps(&mut bus, Some("other")), all);
        assert_eq!(registered_apps(&mut bus, Some("PID:10")), all);
    }

    #[test]
    fn waits_for_an_app_that_registers_late() {
        // The app shows up on the third look, as after IsEnabled is switched on.
        let mut calls = 0;
        let found = resolve_waiting("systemsettings", Duration::from_secs(5), POLL, || {
            calls += 1;
            if calls < 3 {
                vec![c(10, &["plasmashell"])]
            } else {
                vec![c(10, &["plasmashell"]), c(20, &["systemsettings"])]
            }
        });
        assert_eq!(found.unwrap().pid, 20);
        assert_eq!(calls, 3);
    }

    #[test]
    fn gives_up_on_an_unknown_name_after_the_wait() {
        let wait = Duration::from_millis(30);
        let start = Instant::now();
        let mut calls = 0;
        let err = resolve_waiting("vim", wait, POLL, || {
            calls += 1;
            vec![c(10, &["gedit"])]
        })
        .unwrap_err();
        // The same refusal as without the wait: nothing is bound, nothing widened.
        assert_eq!(
            err,
            "--private vim: no app with a window or accessibility tree has that name"
        );
        assert!(start.elapsed() >= wait);
        // Bounded: one more look at most after the deadline, never an open-ended wait.
        assert!(start.elapsed() < wait + Duration::from_secs(2), "{:?}", start.elapsed());
        assert!(calls > 1);
    }

    #[test]
    fn two_instances_that_register_late_are_refused() {
        // The wait ends on the first look that names anything; two instances
        // still need --private pid:N, the wait never picks one.
        let mut calls = 0;
        let err = resolve_waiting("firefox", Duration::from_secs(5), POLL, || {
            calls += 1;
            if calls < 2 {
                vec![]
            } else {
                vec![c(20, &["firefox"]), c(30, &["firefox"])]
            }
        })
        .unwrap_err();
        assert!(err.contains("2 running instances"), "{err}");
        assert_eq!(calls, 2);
    }

    #[test]
    fn answers_at_once_unless_nothing_matches() {
        for query in ["gedit", "firefox", "pid:x", " "] {
            let mut calls = 0;
            let _ = resolve_waiting(query, Duration::from_secs(5), POLL, || {
                calls += 1;
                vec![c(10, &["gedit"]), c(20, &["firefox"]), c(30, &["firefox"])]
            });
            assert_eq!(calls, 1, "{query:?} looked more than once");
        }
    }
}
