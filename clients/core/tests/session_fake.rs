//! A whole client session against a scripted brain in memory, with the fake
//! OS backends. Nothing on this machine is captured or touched.

use std::time::{Duration, Instant};

use freefall_client_core::backend::{AxAction, Focus, Input};
use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::media;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{AxNode, CaptureScope, MAX_VALUE_CHARS, TargetBinding};
use freefall_client_core::protocol::*;
use freefall_client_core::safety::{ConfirmPolicy, Decision, UserEvent, UserEventKind};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde_json::{Value, json};

const APP: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};
const T: Duration = Duration::from_millis(200);

struct Brain(MemTransport);

impl Brain {
    fn say(&mut self, kind: &str, data: Value) {
        let env = json!({"type": kind, "id": "evt_b", "session": "s_1", "ts": 1.0, "data": data});
        self.0.send_text(env.to_string()).unwrap();
    }
    /// The next text event from the client (binary frames are returned as `media`).
    fn next(&mut self) -> (String, Value) {
        match self.0.recv(T).unwrap().expect("client sent nothing") {
            Incoming::Text(t) => {
                let v: Value = serde_json::from_str(&t).unwrap();
                (v["type"].as_str().unwrap().to_string(), v["data"].clone())
            }
            Incoming::Binary(b) => {
                let (kind, ts, seq, _) = media::decode(&b).unwrap();
                ("media".into(), json!({"kind": kind as u8, "ts": ts, "seq": seq}))
            }
            Incoming::Closed => panic!("closed"),
        }
    }
    fn expect(&mut self, kind: &str) -> Value {
        let (k, d) = self.next();
        assert_eq!(k, kind, "{d}");
        d
    }
    fn idle(&mut self) -> bool {
        self.0.recv(Duration::from_millis(20)).unwrap().is_none()
    }
}

fn session(mode: Mode, private: bool) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (backends, handles) = fakes::backends(private.then_some(APP));
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = mode;
    if private {
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
    }
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    let create = brain.expect("session.create");
    assert_eq!(create["mode"], json!(mode.as_str()));
    (c, brain, handles)
}

fn command(brain: &mut Brain, c: &mut Client<MemTransport>, cmds: Value) -> Vec<Value> {
    brain.say("computer.commands", json!({ "cmds": cmds }));
    c.pump(T).unwrap();
    brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone()
}

fn button(title: &str, rect: [i64; 4], enabled: bool) -> AxNode {
    AxNode {
        role: "button".into(),
        title: Some(title.into()),
        enabled,
        owner: Some(APP),
        rect,
        ..Default::default()
    }
}

#[test]
fn frames_say_they_were_captured_after_the_inputs_before_them() {
    // The brain's settle counts a frame captured after a command's `at` as
    // showing that command, even when the frame beats the acknowledgement.
    let (mut c, mut brain, _h) = session(Mode::DryRun, false);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let first = brain.expect("media.frame.meta")["captured"].as_f64().unwrap();
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "dry-run"}]),
    );
    let at = r[0]["at"].as_f64().unwrap();
    assert!(first <= at);
    std::thread::sleep(Duration::from_millis(2));
    assert!(c.capture_once().unwrap());
    let ts = brain.expect("media")["ts"].as_f64().unwrap();
    let captured = brain.expect("media.frame.meta")["captured"].as_f64().unwrap();
    assert!(at < captured && captured <= ts, "{at} < {captured} <= {ts}");
}

#[test]
fn commands_inherit_the_batch_frame_unless_they_name_their_own() {
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], 1);
    brain.expect(ev::FRAME_META);
    let mut send = |batch| {
        brain.say(ev::COMMANDS, batch);
        c.pump(T).unwrap();
        brain.expect(ev::COMMAND_RESULTS)["results"].take()
    };

    let results = send(json!({"frame_seq": 1, "cmds": [
        {"cmd_id": "batch", "line": "click 10 20"},
        {"cmd_id": "legacy", "line": "click 10 20", "seq": 99},
        {"cmd_id": "own", "line": "click 10 20", "frame_seq": 0, "seq": 1}
    ]}));
    assert_eq!(results[0]["ok"], true, "{results}");
    assert_eq!(results[0]["observed"]["planned"][0], "mouse_move 10.5 20.5");
    assert_eq!(results[1]["ok"], true);
    assert_eq!(results[2]["error"], "no_frame_mapping");

    let results = send(json!({"frame_seq": 99, "cmds": [
        {"cmd_id": "override", "line": "click 10 20", "frame_seq": 1},
        {"cmd_id": "unavailable", "line": "click 10 20", "seq": 1}
    ]}));
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["error"], "no_frame_mapping");

    let results = send(json!({"cmds": [
        {"cmd_id": "legacy", "line": "click 10 20", "seq": 1},
        {"cmd_id": "missing", "line": "click 10 20"}
    ]}));
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["error"], "no_frame_mapping");
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn a_click_planned_on_an_older_frame_still_maps_while_the_model_thinks() {
    // Frames come about once a second, and a thinking model can take longer
    // than 16 s: the click it plans must still find its frame, as on macOS.
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    for _ in 0..20 {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect(ev::FRAME_META);
    }
    let click = |frame_seq| json!([{"cmd_id": "c", "line": "click 10 20", "frame_seq": frame_seq, "mode": "dry-run"}]);
    let r = command(&mut brain, &mut c, click(1));
    assert_eq!(r[0]["ok"], true, "{r:?}");
    for _ in 0..50 {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect(ev::FRAME_META);
    }
    // 70 frames later the first one is gone, so the click is refused, not guessed.
    let r = command(&mut brain, &mut c, click(1));
    assert_eq!(r[0]["error"], "no_frame_mapping");
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn full_screen_dry_run_plans_and_posts_nothing() {
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], json!(1));
    let meta = brain.expect("media.frame.meta");
    assert_eq!((meta["width"].clone(), meta.get("region")), (json!(1280), None));
    assert!(brain.idle(), "no element table without a bound target");
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "dry-run"},
            {"cmd_id": "c2", "line": "type \"hello\"", "frame_seq": 1, "mode": "dry-run"},
            {"cmd_id": "c3", "line": "say \"hi\"", "frame_seq": 1, "mode": "dry-run"},
            {"cmd_id": "c4", "line": "click 640 360", "frame_seq": 99, "mode": "dry-run"},
            {"cmd_id": "c5", "line": "click 640 360", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c6", "line": "press #1", "frame_seq": 1, "mode": "dry-run", "element": {"table": "t1", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("dry-run"));
    assert_eq!(
        r[0]["observed"]["planned"],
        json!(["mouse_move 640.5 360.5", "mouse_down left", "mouse_up left"])
    );
    assert_eq!(r[1]["observed"]["planned"], json!(["unicode 5 chars"]));
    assert_eq!(r[2]["observed"]["via"], json!("noop"));
    assert_eq!(r[3]["error"], json!("no_frame_mapping"));
    assert!(r[4]["error"].as_str().unwrap().starts_with("bad_command: mode drive"));
    assert_eq!(r[5]["error"], json!("no_target_app"));
    assert!(h.posted.borrow().is_empty(), "dry-run never posts");
    assert!(h.ax_reads.borrow().is_empty(), "no app is read without a target");
}

#[test]
fn confirmations_are_denied_and_queries_never_read_other_apps() {
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    assert_eq!(c.cfg.confirm, ConfirmPolicy::Deny);
    brain.say(
        "confirm.request",
        json!({"confirm_id": "k1", "cmd_id": "c1", "summary": "press return (send)", "countdown_s": 60}),
    );
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("confirm.reply"),
        json!({"confirm_id": "k1", "approved": false})
    );
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("ax.result"),
        json!({"query_id": "q1", "app": null, "elements": []})
    );
    assert!(h.ax_reads.borrow().is_empty());
}

#[test]
fn typing_requires_a_fresh_table_after_a_field_value_changes() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().push(AxNode {
        role: "field".into(),
        value: Some("1".into()),
        ..button("Quantity", [20, 20, 80, 30], true)
    });
    for (seq, value) in [(1, "1"), (2, "10")] {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][0]["value"], value);
        // Only the value changes between capture and the first insert.
        h.tree.borrow_mut()[0].value = Some("10".into());
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": format!("c{seq}"), "line": "type #1 \"0\"", "frame_seq": seq,
                    "mode": "background", "element": {"table": table["table"], "n": 1}}]),
        );
        if seq == 1 {
            assert_eq!(r[0]["error"], "stale_target");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(r[0]["observed"]["via"], "ax-insert");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn several_lines_of_one_turn_add_to_the_same_field() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().push(AxNode {
        role: "field".into(),
        value: Some("".into()),
        ..button("Comment", [20, 20, 80, 30], true)
    });
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let table = brain.expect("ax.elements");
    // The brain sends the next line once the last one is done, always with the list from the start of the turn.
    let mut add = |id: &str, text: &str, now: &str| {
        let line = format!("type #1 {}", json!(text));
        let cmd = json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background",
                         "element": {"table": table["table"], "n": 1}});
        let r = command(&mut brain, &mut c, json!([cmd]));
        h.tree.borrow_mut()[0].value = Some(now.into());
        r[0]["error"].clone()
    };
    let long = "x".repeat(MAX_VALUE_CHARS);
    assert_eq!(add("c1", "Dear team,\n", "Dear team,\r\n"), json!(null));
    assert_eq!(add("c2", "all is well.", "Dear team,\r\nall is well."), json!(null));
    // The list holds only the start of a long text.
    let clipped: String = format!("Dear team,\nall is well.{long}")
        .chars()
        .take(MAX_VALUE_CHARS)
        .collect();
    assert_eq!(add("c3", &long, &clipped), json!(null));
    assert_eq!(add("c4", "Bye", "changed by somebody else"), json!(null));
    assert_eq!(add("c5", "!", "changed by somebody else"), "stale_target");
    assert_eq!(h.acted.borrow().len(), 4);
}

#[test]
fn a_field_that_a_button_empties_takes_the_next_text() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let field = |text: &str| AxNode {
        role: "field".into(),
        value: Some(text.into()),
        ..button("Item", [20, 20, 80, 30], true)
    };
    h.tree
        .borrow_mut()
        .extend([field(""), button("Add", [120, 20, 40, 30], true)]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let table = brain.expect("ax.elements");
    // A line, and what the field holds once the app has taken it.
    for (id, line, n, now, error) in [
        ("c1", "type #1 \"Milk\"", 1, "", json!(null)),
        // The app may still be at it: the next text would replace the first.
        ("c2", "type #1 \"!\"", 1, "Milk", json!("stale_target")),
        ("c3", "press #2", 2, "", json!(null)),
        ("c4", "type #1 \"Eggs\"", 1, "Eggs", json!(null)),
    ] {
        let cmd = json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background",
                         "element": {"table": table["table"], "n": n}});
        let r = command(&mut brain, &mut c, json!([cmd]));
        assert_eq!(r[0]["error"], error, "{line}");
        h.tree.borrow_mut()[0] = field(now);
    }
}

#[test]
fn a_long_field_that_lost_its_end_is_not_typed_into() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let field = |n: usize| AxNode {
        role: "field".into(),
        value: Some("x".repeat(n)),
        ..button("Notes", [20, 20, 80, 30], true)
    };
    h.tree.borrow_mut().push(field(MAX_VALUE_CHARS - 50));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let table = brain.expect("ax.elements");
    for (id, now, error) in [
        ("c1", MAX_VALUE_CHARS - 50, json!(null)),
        ("c2", MAX_VALUE_CHARS - 60, json!("stale_target")),
        ("c3", MAX_VALUE_CHARS - 1, json!("stale_target")),
    ] {
        h.tree.borrow_mut()[0] = field(now);
        let text = "x".repeat(40);
        let cmd = json!({"cmd_id": id, "line": format!("type #1 {}", json!(text)), "frame_seq": 1,
                         "mode": "background", "element": {"table": table["table"], "n": 1}});
        assert_eq!(command(&mut brain, &mut c, json!([cmd]))[0]["error"], error, "{now}");
    }
}

#[test]
fn a_field_that_goes_back_to_its_old_text_can_be_typed_into_again() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().push(AxNode {
        role: "field".into(),
        value: Some("1".into()),
        ..button("Quantity", [20, 20, 80, 30], true)
    });
    let mut table = json!(null);
    for (id, unchanged) in [("c1", false), ("c2", true)] {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let sent = brain.expect("ax.elements");
        assert_eq!(sent["unchanged"] == true, unchanged);
        table = sent["table"].clone();
        // The app takes the text back at once.
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": id, "line": "type #1 \"0\"", "frame_seq": 1, "mode": "background",
                    "element": {"table": table, "n": 1}}]),
        );
        assert_eq!(r[0]["observed"]["via"], "ax-insert", "{id}");
    }
    assert_eq!(table, "t1");
}

#[test]
fn typing_rejects_a_lost_value_but_allows_an_initially_unknown_one() {
    for (listed, refreshed, stale) in [
        (None, None, false),
        (None, Some(""), false),
        (None, Some("10"), false),
        (Some(""), Some(""), false),
        (Some(""), Some("10"), true),
        (Some("1"), Some("1"), false),
        (Some("1"), Some(""), true),
        (Some(""), None, true),
        (Some("1"), None, true),
    ] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        h.tree.borrow_mut().push(AxNode {
            role: "field".into(),
            value: listed.map(String::from),
            ..button("Quantity", [20, 20, 80, 30], true)
        });
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(h.ax_reads.borrow().as_slice(), &[APP]);
        h.tree.borrow_mut()[0].value = refreshed.map(String::from);
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "type #1 \"0\"", "frame_seq": 1,
                    "mode": "background", "element": {"table": table["table"], "n": 1}}]),
        );
        assert_eq!(h.ax_reads.borrow().as_slice(), &[APP, APP]);
        if stale {
            assert_eq!(r[0]["error"], "stale_target");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(r[0]["observed"]["via"], "ax-insert");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn private_background_session_acts_on_the_target_without_the_pointer() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().extend([
        button("Search", [600, 300, 80, 30], true),
        button("Later", [100, 100, 80, 30], false),
    ]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(meta["region"], json!([92.0, 92.0, 816.0, 516.0]));
    assert_eq!(meta["windows"], json!(1));
    let table = brain.expect("ax.elements");
    assert_eq!(table["table"], json!("t1"));
    assert_eq!(table["elements"][0]["title"], json!("Search"));
    assert_eq!(table["elements"][1]["enabled"], json!(false));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    assert_eq!(brain.expect("ax.elements")["unchanged"], json!(true));

    let el = |n| json!({"table": "t1", "n": n});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "press #1", "frame_seq": 2, "mode": "background", "element": el(1)},
            {"cmd_id": "c2", "line": "type #1 \"Jev\"", "frame_seq": 2, "mode": "background", "element": el(1)},
            {"cmd_id": "c3", "line": "press #2", "frame_seq": 2, "mode": "background", "element": el(2)},
            {"cmd_id": "c4", "line": "press #1", "frame_seq": 2, "mode": "background", "element": {"table": "t9", "n": 1}},
            {"cmd_id": "c5", "line": "click 10 10", "frame_seq": 2, "mode": "background"},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("ax-press"));
    assert_eq!(r[1]["observed"]["via"], json!("ax-insert"));
    assert_eq!(r[2]["error"], json!("element_disabled"));
    assert_eq!(r[3]["error"], json!("stale_target"));
    assert_eq!(r[4]["observed"]["via"], json!("pid-events"));
    assert_eq!(h.acted.borrow().len(), 2);
    assert!(h.posted.borrow().iter().all(|(m, _)| *m == Mode::Background));

    // The element moved: the old table no longer holds.
    h.tree.borrow_mut()[0].rect = [10, 10, 80, 30];
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c6", "line": "press #1", "frame_seq": 2, "mode": "background", "element": el(1)}]),
    );
    assert_eq!(r[0]["error"], json!("stale_target"));
    // Queries answer with the target's elements only.
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    let res = brain.expect("ax.result");
    assert_eq!(res["app"], json!("FixtureApp"));
    assert_eq!(res["elements"].as_array().unwrap().len(), 2);
    assert!(h.ax_reads.borrow().iter().all(|b| *b == APP));
}

#[test]
fn an_element_command_cannot_follow_an_ok_button_into_another_dialog() {
    let tree = |dialog: Option<&str>, x| {
        let ok = button("OK", [x, 300, 80, 30], true);
        match dialog {
            Some(title) => AxNode {
                role: "window".into(),
                title: Some(title.into()),
                owner: Some(APP),
                rect: [0, 0, 800, 480],
                dialog: true,
                children: vec![ok],
                ..Default::default()
            },
            None => ok,
        }
    };
    let open = Some("Open document?");
    let discard = Some("Discard changes?");
    for (before, after, x, stale) in [
        (open, open, 600, false),
        (open, open, 605, true),
        (open, discard, 600, true),
        (None, discard, 600, true),
        (open, None, 600, true),
    ] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        h.tree.borrow_mut().push(tree(before, 600));
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][0]["dialog"], json!(before));

        h.tree.borrow_mut()[0] = tree(after, x);
        let result = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "press #1", "frame_seq": 1, "mode": "background",
                    "element": {"table": table["table"], "n": 1}}]),
        );
        if stale {
            assert_eq!(result[0]["error"], "stale_target", "{before:?} -> {after:?}");
            assert!(h.acted.borrow().is_empty());
            assert!(h.posted.borrow().is_empty());
            assert!(!c.stopped());
        } else {
            assert_eq!(result[0]["observed"]["via"], "ax-press");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

fn item_row(id: Option<&str>) -> AxNode {
    let mut remove = button("Remove", [450, 120, 100, 26], true);
    remove.id = Some("remove".into());
    AxNode {
        role: "row".into(),
        owner: Some(APP),
        enabled: true,
        title: Some("Item".into()),
        id: id.map(str::to_owned),
        rect: [20, 100, 550, 60],
        children: vec![remove],
        ..Default::default()
    }
}

#[test]
fn numbered_button_rechecks_its_enclosing_row() {
    for (before, after, stale) in [
        (Some("A"), Some("B"), true),
        (Some("A"), None, true),
        (Some("A"), Some("A"), false),
        (None, Some("B"), false),
    ] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        h.tree.borrow_mut().push(item_row(before));
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][0]["id"], json!(before));

        h.tree.borrow_mut()[0] = item_row(after);
        let result = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id":"c1", "line":"press #2", "frame_seq":1, "mode":"background",
                    "element":{"table":table["table"],"n":2}}]),
        );
        assert_eq!(h.ax_reads.borrow().len(), 2);
        if stale {
            assert_eq!(result[0]["error"], "stale_target");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(result[0]["observed"]["via"], "ax-press");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn changing_only_a_row_id_issues_a_fresh_table() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let mut row = item_row(Some("A"));
    row.rect = [20, 100, 4000, 60]; // the row's centre is outside the capture
    h.tree.borrow_mut().push(row);
    let mut capture = || {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        brain.expect("ax.elements")
    };
    let first = capture();
    assert_eq!(first["elements"].as_array().unwrap().len(), 1);
    assert_eq!(first["elements"][0]["title"], "Remove");
    assert_eq!(capture()["unchanged"], true);
    h.tree.borrow_mut()[0].id = Some("B".into());
    let next = capture();
    assert_ne!(first["table"], next["table"]);
    assert_eq!(first["elements"], next["elements"]);
    assert_eq!(capture()["unchanged"], true);
}

#[test]
fn background_refuses_focus_stealing_element_lines_and_says_why() {
    // #747: in Background mode a focus line, or a press on a text field (which
    // focuses it), would pull the target to the front. The client refuses it
    // before the backend is called, and the refusal goes back to the brain as
    // a failed result with a reason, never dropped.
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let field = AxNode {
        role: "field".into(),
        title: Some("Name".into()),
        enabled: true,
        owner: Some(APP),
        rect: [300, 400, 200, 30],
        ..Default::default()
    };
    h.tree
        .borrow_mut()
        .extend([button("Search", [600, 300, 80, 30], true), field]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let table = brain.expect("ax.elements");
    assert_eq!(table["elements"][0]["title"], json!("Search"));
    assert_eq!(table["elements"][1]["role"], json!("field"));

    let el = |n| json!({"table": "t1", "n": n});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "focus #1", "frame_seq": 1, "mode": "background", "element": el(1)},
            {"cmd_id": "c2", "line": "press #2", "frame_seq": 1, "mode": "background", "element": el(2)},
            {"cmd_id": "c3", "line": "focus #2", "frame_seq": 1, "mode": "background", "element": el(2)},
            {"cmd_id": "c4", "line": "press #1", "frame_seq": 1, "mode": "background", "element": el(1)},
            {"cmd_id": "c5", "line": "type #2 \"Ada\"", "frame_seq": 1, "mode": "background", "element": el(2)},
        ]),
    );
    assert_eq!(r.len(), 5, "every line gets a result: {r:?}");
    for (i, id) in ["c1", "c2", "c3"].iter().enumerate() {
        assert_eq!(r[i]["cmd_id"], json!(id));
        assert_eq!(r[i]["ok"], json!(false), "{id} is refused: {}", r[i]);
        let why = r[i]["error"].as_str().expect("a refusal carries its reason");
        assert!(why.starts_with("background_focus: "), "{why}");
        assert!(why.contains("Drive mode"), "the reason says what to do instead: {why}");
    }
    // Pressing a button and typing into a field still run in Background.
    assert_eq!(r[3]["observed"]["via"], json!("ax-press"));
    assert_eq!(r[4]["observed"]["via"], json!("ax-insert"));
    let acted = h.acted.borrow();
    assert_eq!(acted.len(), 2, "the refused lines never reached the backend: {acted:?}");
    assert!(acted.iter().all(|(_, a)| *a != AxAction::Focus));
}

#[test]
fn private_capture_stops_for_good_when_the_pid_is_reused() {
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    h.alive.borrow_mut().insert(APP.pid, 999); // same pid, another process
    assert!(!c.capture_once().unwrap());
    h.alive.borrow_mut().insert(APP.pid, APP.start_time);
    assert!(!c.capture_once().unwrap(), "latched");
    assert!(brain.idle(), "nothing sent after the guard tripped");
    assert_eq!(*h.grabs.borrow(), 2);
    assert!(c.log.iter().any(|l| l.contains("pid was reused")));
}

#[test]
fn escape_twice_nacks_and_stops_every_later_command() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    let esc = |t| UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
    };
    assert_eq!(c.on_user_event(esc(1.0)).unwrap(), Decision::Ignore);
    assert_eq!(c.on_user_event(esc(1.4)).unwrap(), Decision::KillAll);
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "escape", "cmd_ids": [], "released": []})
    );
    assert!(c.stopped());
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1, "mode": "background"}]),
    );
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.posted.borrow().is_empty());
    assert!(!c.capture_once().unwrap());
}

#[test]
fn guide_mode_refuses_every_acting_command_and_posts_nothing() {
    let (mut c, mut brain, h) = session(Mode::Guide, true);
    h.tree.borrow_mut().push(button("Search", [600, 300, 80, 30], true));
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    let el = json!({"table": "t1", "n": 1});
    // A brain (buggy or compromised) sending acting lines in guide: every one refused here.
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1, "mode": "guide"},
            {"cmd_id": "c2", "line": "press return", "frame_seq": 1},
            {"cmd_id": "c3", "line": "type \"hi\"", "frame_seq": 1, "mode": "guide"},
            {"cmd_id": "c4", "line": "press #1", "frame_seq": 1, "mode": "guide", "element": el},
            {"cmd_id": "c5", "line": "focus #1", "frame_seq": 1, "mode": "guide", "element": el},
            {"cmd_id": "c6", "line": "scroll 10 10 0 3", "frame_seq": 1, "mode": "guide"},
            {"cmd_id": "c7", "line": "say \"It is the blue button\"", "frame_seq": 1, "mode": "guide"},
        ]),
    );
    for res in &r[..6] {
        assert_eq!(res["ok"], json!(false), "{res}");
        assert_eq!(res["error"], json!("bad_command: guide mode never acts"), "{res}");
    }
    assert_eq!(r[6]["observed"]["via"], json!("noop"), "say is not input");
    assert!(h.posted.borrow().is_empty(), "nothing posted in guide");
    assert!(h.acted.borrow().is_empty(), "no accessibility action in guide");
}

#[test]
fn windows_private_session_announces_the_selected_display_before_the_first_frame() {
    use freefall_client_core::backend::{Capture, Frame};
    use freefall_client_core::privacy::{CapturePlan, WindowInfo};

    struct Screens(fakes::FakeCapture);

    impl Capture for Screens {
        fn displays(&self) -> Vec<DisplayInfo> {
            let screen = |id, origin| DisplayInfo {
                id,
                origin,
                ..self.0.display.clone()
            };
            vec![
                screen(1, [0.0, 0.0]),
                screen(3, [1280.0, 0.0]),
                screen(7, [-1280.0, -200.0]),
            ]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            let d = self.displays().into_iter().find(|d| d.id == display)?;
            Some([d.origin[0], d.origin[1], d.width_pt, d.height_pt])
        }
        fn windows(&self) -> Vec<WindowInfo> {
            vec![WindowInfo {
                owner: APP,
                rect: [-1280.0, -200.0, 1280.0, 800.0],
                on_screen: true,
            }]
        }
        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.0.grab(display, plan)
        }
    }

    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
    let (mut backends, h) = fakes::backends(Some(APP));
    backends.capture = Box::new(Screens(fakes::FakeCapture {
        owner: Some(APP),
        ..Default::default()
    }));
    let mut cfg = ClientConfig::new("freefall-windows/0.1");
    cfg.scope = CaptureScope::Private {
        display: 7,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    let create: SessionCreate = serde_json::from_value(brain.expect("session.create")).unwrap();
    assert_eq!(create.displays.iter().map(|d| d.id).collect::<Vec<_>>(), [7, 1, 3]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(meta["display"], 7);
    assert_eq!(meta["region"], json!([-1280.0, -200.0, 1280.0, 800.0]));
    brain.expect("ax.elements");
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "p", "line": "click 10 10", "frame_seq": 1, "mode": "dry-run"}]),
    );
    assert_eq!(r[0]["observed"]["planned"][0], "mouse_move -1269.5 -189.5");
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn each_capture_cycle_reads_the_live_display_layout() {
    // Public #748: a monitor moved after startup. The session refreshes the
    // layout before it reads bounds, so the frame's region follows the
    // monitor instead of the startup coordinates (Private mode found no
    // target window there before).
    use freefall_client_core::backend::{Capture, Frame};
    use freefall_client_core::privacy::{CapturePlan, WindowInfo};
    use std::cell::Cell;
    use std::rc::Rc;

    struct Moving {
        inner: fakes::FakeCapture,
        /// Where the OS has the monitor now; `live` catches up on refresh.
        os: Rc<Cell<[f64; 2]>>,
        live: [f64; 2],
    }

    impl Capture for Moving {
        fn refresh(&mut self) {
            self.live = self.os.get();
        }
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                origin: self.live,
                ..self.inner.display.clone()
            }]
        }
        fn display_bounds(&self, _display: u32) -> Option<[f64; 4]> {
            let d = &self.inner.display;
            Some([self.live[0], self.live[1], d.width_pt, d.height_pt])
        }
        fn windows(&self) -> Vec<WindowInfo> {
            // Windows are always read live, as on Windows.
            let o = self.os.get();
            vec![WindowInfo {
                owner: APP,
                rect: [o[0] + 10.0, o[1] + 10.0, 400.0, 300.0],
                on_screen: true,
            }]
        }
        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.inner.grab(display, plan)
        }
    }

    let os = Rc::new(Cell::new([0.0, 0.0]));
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
    let (mut backends, _h) = fakes::backends(Some(APP));
    backends.capture = Box::new(Moving {
        inner: fakes::FakeCapture {
            owner: Some(APP),
            ..Default::default()
        },
        os: os.clone(),
        live: [0.0, 0.0],
    });
    let mut cfg = ClientConfig::new("freefall-windows/0.1");
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    assert_eq!(
        brain.expect("media.frame.meta")["region"],
        json!([2.0, 2.0, 416.0, 316.0])
    );
    brain.expect("ax.elements");

    // The user moves the monitor 1280 points right and 200 down. The
    // window keeps its place on it; the region (8 points of padding)
    // follows.
    os.set([1280.0, 200.0]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    assert_eq!(
        brain.expect("media.frame.meta")["region"],
        json!([1282.0, 202.0, 416.0, 316.0])
    );
}

#[test]
fn a_read_that_stopped_at_its_limit_says_more_is_not_listed() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().push(button("Delete", [600, 300, 80, 30], true));
    let mut table = |cut: bool| {
        h.cut_short.set(cut);
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        brain.expect("ax.elements")
    };
    assert_eq!(table(false)["truncated"], json!(null));
    let cut = table(true);
    assert_eq!((&cut["truncated"], &cut["unchanged"]), (&json!(true), &json!(null)));
    assert_eq!(cut["elements"][0]["title"], json!("Delete"));
    assert_eq!(table(true)["unchanged"], json!(true));
    let whole = table(false);
    assert_eq!((&whole["truncated"], &whole["unchanged"]), (&json!(null), &json!(null)));
}

#[test]
fn session_create_carries_the_platform() {
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(
        ClientConfig::new("freefall-windows/0.1"),
        client_end,
        fakes::backends(None).0,
    );
    c.start(Duration::from_secs(1)).unwrap();
    assert_eq!(brain.expect("session.create")["platform"], json!("windows"));
    let (_, mut brain2) = {
        let (client_end, brain_end) = mem_pair();
        let mut b = Brain(brain_end);
        b.say("session.created", json!({"session": "s_2", "brain": "freefall/0.2"}));
        let mut c = Client::new(
            ClientConfig::new("freefall-test/0.1"),
            client_end,
            fakes::backends(None).0,
        );
        c.start(Duration::from_secs(1)).unwrap();
        (c, b)
    };
    assert_eq!(
        brain2.expect("session.create").get("platform"),
        None,
        "absent means macos"
    );
}

fn drive_session() -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (backends, handles) = fakes::backends(None);
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    cfg.drive_consent = true;
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    (c, brain, handles)
}

fn cmd(id: &str, line: &str) -> Value {
    json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "drive"})
}

/// A backend whose OS cannot report which mouse buttons are held.
struct NoNamedButtons(Box<dyn Input>);

impl Input for NoNamedButtons {
    fn name(&self) -> &'static str {
        "unreported"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.0.post(events, mode, target)
    }

    fn held(&self) -> Vec<String> {
        Vec::new()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.0.release_all()
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.0.let_go()
    }
}

/// A monitor that hands out one batch of user events per poll, in order.
fn monitor(polls: Vec<Vec<UserEvent>>) -> Box<dyn FnMut() -> Vec<UserEvent>> {
    let mut polls = polls.into_iter();
    Box::new(move || polls.next().unwrap_or_default())
}

const CLICK: UserEvent = UserEvent {
    kind: UserEventKind::MouseDown,
    tag: 0,
    t: 1.0,
};

fn esc(t: f64) -> UserEvent {
    UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
    }
}

#[test]
fn escape_twice_releases_what_the_agent_holds() {
    let (mut c, mut brain, h) = drive_session();
    let r = command(
        &mut brain,
        &mut c,
        json!([cmd("c1", "hold control"), cmd("c2", "hold mouse")]),
    );
    assert!(r.iter().all(|r| r["ok"] == json!(true)), "{r:?}");
    assert_eq!(h.held.borrow().names(), ["control", "mouse_left"]);
    c.on_user_event(esc(1.0)).unwrap();
    // The first Esc while the agent holds keys is already a takeover: it lets go.
    let first = brain.expect("computer.input.nack");
    assert_eq!(first["scope"], json!("user-input"));
    assert_eq!(first["released"], json!(["control", "mouse_left"]));
    assert_eq!(c.on_user_event(esc(1.3)).unwrap(), Decision::KillAll);
    assert_eq!(brain.expect("computer.input.nack")["scope"], json!("escape"));
    assert!(h.held.borrow().is_empty());
    let posted = h.posted.borrow();
    let tail: Vec<String> = posted.iter().rev().take(2).map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        tail,
        ["key_up control", "mouse_up left"],
        "button up, then the key, actually posted"
    );
}

#[test]
fn bare_mouse_release_uses_the_held_button_and_does_not_guess() {
    for button in ["left", "right", "middle"] {
        let (mut c, mut brain, h) = drive_session();
        let down = cmd("down", &format!("hold mouse {button}"));
        let result = command(&mut brain, &mut c, json!([down, cmd("up", "release mouse")]));
        assert!(result.iter().all(|r| r["ok"] == true), "{result:?}");
        let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
        assert_eq!(posted, [format!("mouse_down {button}"), format!("mouse_up {button}")]);
        assert!(h.held.borrow().is_empty());
    }

    let (mut c, mut brain, h) = drive_session();
    let result = command(
        &mut brain,
        &mut c,
        json!([
            cmd("left", "hold mouse left"),
            cmd("right", "hold mouse right"),
            cmd("ambiguous", "release mouse"),
            cmd("specific", "release mouse right")
        ]),
    );
    assert_eq!(
        result[2]["error"],
        "bad_command: multiple mouse buttons held, specify which to release"
    );
    assert_eq!(result[3]["ok"], true);
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(posted, ["mouse_down left", "mouse_down right", "mouse_up right"]);
    assert_eq!(h.held.borrow().names(), ["mouse_left"]);
}

#[test]
fn bare_mouse_release_uses_session_evidence_when_the_backend_reports_no_buttons() {
    let (client_end, brain_end) = mem_pair();
    let (mut backends, handles) = fakes::backends(None);
    backends.input = Box::new(NoNamedButtons(backends.input));
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    cfg.drive_consent = true;
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}

    let result = command(&mut brain, &mut c, json!([cmd("down", "hold mouse middle")]));
    assert_eq!(result[0]["ok"], true);
    let result = command(
        &mut brain,
        &mut c,
        json!([cmd("up", "release mouse"), cmd("again", "release mouse")]),
    );
    assert_eq!(result[0]["ok"], true);
    assert_eq!(result[1]["observed"]["via"], "noop");
    let posted: Vec<String> = handles.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(posted, ["mouse_down middle", "mouse_up middle"]);
    assert!(handles.held.borrow().is_empty());
}

#[test]
fn a_stop_mid_drag_lets_go_where_the_button_went_down() {
    // Esc twice, a takeover or exit while the agent drags: letting go over
    // whatever the pointer was dragged onto would fire it.
    let lines = ["move 10 72", "hold mouse", "move 640 360"];
    for stop in ["esc", "exit"] {
        let (mut c, mut brain, h) = drive_session();
        let batch: Vec<Value> = lines
            .iter()
            .enumerate()
            .map(|(i, l)| cmd(&format!("c{i}"), l))
            .collect();
        let r = command(&mut brain, &mut c, json!(batch));
        assert!(r.iter().all(|r| r["ok"] == json!(true)), "{r:?}");
        let down = h.posted.borrow()[0].1.to_string(); // the move before the button went down
        if stop == "esc" {
            c.on_user_event(esc(1.0)).unwrap();
        } else {
            drop(c);
        }
        let posted = h.posted.borrow();
        let tail: Vec<String> = posted.iter().rev().take(2).rev().map(|(_, e)| e.to_string()).collect();
        assert_eq!(tail, [down.as_str(), "mouse_up left"], "{stop}");
        assert!(h.held.borrow().is_empty());
    }
    // The brain's own `release all` ends the drag where the pointer is.
    let (mut c, mut brain, h) = drive_session();
    let mut batch: Vec<Value> = lines
        .iter()
        .enumerate()
        .map(|(i, l)| cmd(&format!("c{i}"), l))
        .collect();
    batch.push(cmd("c9", "release all"));
    command(&mut brain, &mut c, json!(batch));
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(posted.len(), 4, "{posted:?}"); // no move back
    assert_eq!(posted[3], "mouse_up left");
}

#[test]
fn takeover_fires_while_a_batch_runs_and_the_rest_never_runs() {
    let (mut c, mut brain, h) = drive_session();
    // Nothing before c1; the user clicks before c2.
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK]]));
    brain.say(
        "computer.commands",
        json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "press a"), cmd("c3", "press b")]}),
    );
    c.pump(T).unwrap();
    let nack = brain.expect("computer.input.nack");
    assert_eq!(
        nack,
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3"], "released": ["shift"]})
    );
    let results = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(results[0]["ok"], json!(true));
    for r in &results[1..] {
        assert_eq!(r["error"], json!("bad_command: interrupted by the user"));
    }
    let keys: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        keys,
        ["key_down shift", "key_up shift"],
        "c2 and c3 never posted, shift let go"
    );
}

#[test]
fn escape_twice_mid_batch_stops_before_the_next_command_in_any_mode() {
    // Background: takeover is off, Esc twice still stops the batch at once.
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    c.set_user_monitor(monitor(vec![vec![], vec![esc(1.0), esc(1.2)]]));
    let bg = |id: &str, n: u32| json!({"cmd_id": id, "line": format!("click {n} {n}"), "frame_seq": 1, "mode": "background"});
    brain.say(
        "computer.commands",
        json!({"cmds": [bg("c1", 10), bg("c2", 20), bg("c3", 30)]}),
    );
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "escape", "cmd_ids": ["c2", "c3"], "released": []})
    );
    let results = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(
        results.iter().map(|r| r["ok"].as_bool().unwrap()).collect::<Vec<_>>(),
        [true, false, false]
    );
    assert!(c.stopped());
    assert_eq!(h.posted.borrow().len(), 3, "only c1's move, down and up");
    // Every later batch is refused.
    let r = command(&mut brain, &mut c, json!([bg("c4", 40)]));
    assert_eq!(r[0]["error"], json!("bad_command: stopped by the user"));
    assert_eq!(h.posted.borrow().len(), 3);
}

#[test]
fn the_runner_loop_sees_takeover_while_the_agent_holds_a_key() {
    // Between brain messages nothing is in flight; a held key still makes the agent busy.
    let (mut c, mut brain, h) = drive_session();
    command(&mut brain, &mut c, json!([cmd("c1", "hold control")]));
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    assert_eq!(c.poll_user().unwrap(), Decision::Interrupt);
    assert_eq!(brain.expect("computer.input.nack")["released"], json!(["control"]));
    assert!(h.held.borrow().is_empty());
    // Nothing held, nothing in flight: a click is the user's own business.
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    assert_eq!(c.poll_user().unwrap(), Decision::Ignore);
}

#[test]
fn background_mode_never_takes_over_but_esc_twice_still_stops() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK], vec![CLICK]]));
    let bg = |id: &str, line: &str| json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background"});
    let r = command(
        &mut brain,
        &mut c,
        json!([bg("c1", "click 10 10"), bg("c2", "click 20 20")]),
    );
    assert!(
        r.iter().all(|r| r["ok"] == json!(true)),
        "the user keeps working elsewhere: {r:?}"
    );
    assert_eq!(h.posted.borrow().len(), 6);
    c.set_user_monitor(monitor(vec![vec![esc(2.0), esc(2.2)]]));
    assert_eq!(c.poll_user().unwrap(), Decision::KillAll);
    assert!(c.stopped());
}

#[test]
fn a_failed_post_releases_and_so_do_release_all_and_exit() {
    let (mut c, mut brain, h) = drive_session();
    // Windows cuts the post short after the first event of `press control+c`.
    *h.fail_after.borrow_mut() = Some(1);
    let r = command(&mut brain, &mut c, json!([cmd("c1", "press control+c")]));
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.held.borrow().is_empty(), "control was let go");
    assert!(
        h.released.borrow().contains(&vec!["control".to_string()]),
        "{:?}",
        h.released.borrow()
    );
    assert_eq!(h.posted.borrow().last().unwrap().1.to_string(), "key_up control");
    // `release all` lets go of everything.
    command(&mut brain, &mut c, json!([cmd("c2", "hold shift")]));
    let r = command(&mut brain, &mut c, json!([cmd("c3", "release all")]));
    assert_eq!(r[0]["observed"]["released"], json!(["shift"]));
    // Exit (or an error unwinding the client) lets go too.
    command(&mut brain, &mut c, json!([cmd("c4", "hold option")]));
    drop(c);
    assert_eq!(h.released.borrow().last().unwrap(), &vec!["option".to_string()]);
    assert!(h.held.borrow().is_empty());
}

#[test]
fn open_is_planned_in_dry_run_and_never_leaves_the_target() {
    let open = |name: &str, mode: &str| json!([{"cmd_id": "c1", "line": format!("open \"{name}\""), "frame_seq": 1, "mode": mode}]);
    let (mut c, mut brain, _) = session(Mode::DryRun, false);
    let r = command(&mut brain, &mut c, open("Notepad", "dry-run"));
    assert_eq!(r[0]["observed"], json!({"via": "dry-run", "planned": ["open"]}));
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let r = command(&mut brain, &mut c, open("Notepad", "background"));
    assert_eq!(r[0]["error"], json!("off_target_app"));
    let r = command(&mut brain, &mut c, open("fixtureapp.exe", "background"));
    assert_eq!(
        r[0]["error"],
        json!("bad_command: this client cannot open apps or folders yet")
    );
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn client_state_never_names_another_app() {
    let (mut c, mut brain, _) = session(Mode::DryRun, true);
    let other = TargetBinding { pid: 7, start_time: 7 };
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(other)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], Value::Null);
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(APP)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], json!("FixtureApp"));
}

const TICK: Duration = Duration::from_millis(10);

fn focus(role: &str, title: &str, context: &str) -> Option<Focus> {
    Some(Focus {
        role: role.into(),
        title: title.into(),
        context: context.into(),
    })
}

#[test]
fn a_backend_that_cannot_tell_the_pointer_sends_no_state() {
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    *h.focus.borrow_mut() = focus("button", "OK", "");
    c.pump(TICK).unwrap();
    assert!(brain.idle());
}

#[test]
fn an_idle_private_session_reports_the_targets_focus_once_per_change() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    *h.pointer.borrow_mut() = Some(Point { x: 400.0, y: 300.0 });
    *h.frontmost.borrow_mut() = Some(APP);
    *h.focus.borrow_mut() = focus("button", "OK", "Delete report 12? This cannot be undone.");
    c.pump(TICK).unwrap();
    let state = brain.expect("client.state");
    assert_eq!(state["frontmost_app"], json!("FixtureApp"));
    assert_eq!(state["pointer"], json!({"x": 400.0, "y": 300.0}));
    assert_eq!(
        state["ax_focus"],
        json!({"role": "button", "title": "OK", "context": "Delete report 12? This cannot be undone."})
    );
    assert_eq!(*h.focus_reads.borrow(), vec![APP]);
    // Nothing changed, and a pointer that barely moved is not news.
    *h.pointer.borrow_mut() = Some(Point { x: 410.0, y: 305.0 });
    c.pump(TICK).unwrap();
    assert!(brain.idle());
    // Focus moved to a field with no dialog around it: no `context` key.
    *h.focus.borrow_mut() = focus("field", "Name", " ");
    c.pump(TICK).unwrap();
    assert_eq!(
        brain.expect("client.state")["ax_focus"],
        json!({"role": "field", "title": "Name"})
    );
    // Nothing of the target has focus any more: the report says so.
    *h.focus.borrow_mut() = None;
    c.pump(TICK).unwrap();
    assert!(brain.expect("client.state").get("ax_focus").is_none());
}

#[test]
fn a_request_goes_out_after_the_state_it_is_judged_with() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    *h.pointer.borrow_mut() = Some(Point { x: 400.0, y: 300.0 });
    *h.frontmost.borrow_mut() = Some(APP);
    *h.focus.borrow_mut() = focus("field", "Name", "");
    c.send_request("type hello world").unwrap();
    assert_eq!(
        brain.expect("client.state")["ax_focus"],
        json!({"role": "field", "title": "Name"})
    );
    assert_eq!(brain.expect("input.text.append")["text"], json!("type hello world"));
    // The idle report that follows has nothing new to say.
    c.pump(TICK).unwrap();
    assert!(brain.idle());
    // No pointer, no report: the request still goes out, and the brain asks.
    *h.pointer.borrow_mut() = None;
    c.send_request("press return").unwrap();
    assert_eq!(brain.expect("input.text.append")["text"], json!("press return"));
    assert!(brain.idle());
}

#[test]
fn a_full_screen_session_reads_no_apps_focus() {
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    *h.pointer.borrow_mut() = Some(Point { x: 1.0, y: 2.0 });
    *h.frontmost.borrow_mut() = Some(APP);
    *h.focus.borrow_mut() = focus("button", "Send", "");
    c.pump(TICK).unwrap();
    let state = brain.expect("client.state");
    assert!(state.get("ax_focus").is_none(), "{state}");
    assert_eq!(state["frontmost_app"], Value::Null);
    assert!(h.focus_reads.borrow().is_empty());
}

#[test]
fn focus_is_reported_only_some_time_after_the_last_command_and_names_it() {
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    c.state_lag = Duration::from_millis(150);
    *h.pointer.borrow_mut() = Some(Point { x: 1.0, y: 2.0 });
    *h.focus.borrow_mut() = focus("field", "Search", "");
    let r = command(&mut brain, &mut c, json!([{"cmd_id": "c_7", "line": "press tab"}]));
    assert_eq!(r[0]["cmd_id"], json!("c_7"));
    // Too soon: the app may not have moved focus yet, and the brain would
    // not trust a report this close to the command.
    c.pump(TICK).unwrap();
    assert!(brain.idle());
    std::thread::sleep(Duration::from_millis(160));
    c.pump(TICK).unwrap();
    assert_eq!(
        brain.expect("client.state")["ax_focus"],
        json!({"role": "field", "title": "Search", "after_cmd": "c_7"})
    );
}

#[test]
fn a_focus_without_a_role_is_not_reported() {
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    *h.pointer.borrow_mut() = Some(Point { x: 1.0, y: 2.0 });
    *h.focus.borrow_mut() = focus("", "OK", "");
    c.pump(TICK).unwrap();
    assert!(brain.expect("client.state").get("ax_focus").is_none());
}

#[test]
fn a_wait_holds_back_later_commands_and_the_session_stays_responsive() {
    let (mut c, mut brain, _) = session(Mode::DryRun, false);
    let ids = |v: Value| -> Vec<Value> {
        let results = v["results"].as_array().unwrap();
        results.iter().map(|r| r["cmd_id"].clone()).collect()
    };
    let start = Instant::now();
    let line = |id: &str, line: &str| json!({"cmd_id": id, "line": line});
    brain.say(
        "computer.commands",
        json!({"cmds": [line("c1", "say \"a\""), line("c2", "wait 150"), line("c3", "say \"b\"")]}),
    );
    c.pump(T).unwrap();
    assert_eq!(ids(brain.expect("computer.command.results")), ["c1"]);
    // Frames, queries and more commands are handled while it waits.
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    brain.expect("ax.result");
    brain.say("computer.commands", json!({"cmds": [line("c4", "say \"c\"")]}));
    c.pump(T).unwrap();
    assert!(brain.idle(), "c4 keeps its place in the queue");
    while c.results.len() < 4 {
        c.pump(Duration::from_secs(5)).unwrap(); // returns when the wait is over, not after 5 s
    }
    let took = start.elapsed();
    assert!(
        took >= Duration::from_millis(150) && took < Duration::from_secs(3),
        "{took:?}"
    );
    assert_eq!(ids(brain.expect("computer.command.results")), ["c2", "c3", "c4"]);
}

#[test]
fn stop_cuts_a_wait_short_and_drops_what_follows() {
    let batch = json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "wait 60"), cmd("c3", "press a")]});
    let (mut c, mut brain, h) = drive_session();
    brain.say("computer.commands", batch.clone());
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    assert_eq!(c.on_user_event(CLICK).unwrap(), Decision::Interrupt);
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3"], "released": ["shift"]})
    );
    let refused = brain.expect("computer.command.results")["results"].clone();
    assert_eq!(refused[1]["error"], json!("bad_command: interrupted by the user"));

    // The brain ends the task: nothing is sent back, and Shift comes up.
    brain.say("computer.commands", batch);
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    brain.say("computer.label.updated", json!({"label": "Paused"}));
    std::thread::sleep(Duration::from_millis(80)); // the wait is over too, but the task ended first
    c.pump(T).unwrap();
    c.pump(Duration::ZERO).unwrap();
    assert!(brain.idle());
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    let once = ["key_down shift", "key_up shift"];
    assert_eq!(posted, [once, once].concat(), "never `press a`");
}

#[test]
fn a_batch_ahead_of_stop_cannot_resume_an_expired_wait() {
    for label in ["Paused", "Listening"] {
        let (mut c, mut brain, h) = drive_session();
        brain.say(
            "computer.commands",
            json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "wait 1"), cmd("c3", "press a")]}),
        );
        c.pump(T).unwrap();
        brain.expect("computer.command.results");
        // Both messages are waiting when the client gets back to reading.
        brain.say("computer.commands", json!({"cmds": [cmd("c4", "press b")]}));
        brain.say("computer.label.updated", json!({"label": label}));
        std::thread::sleep(Duration::from_millis(2));
        c.pump(T).unwrap();
        c.pump(T).unwrap();
        c.pump(Duration::ZERO).unwrap();
        let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
        assert_eq!(posted, ["key_down shift", "key_up shift"], "{label}");
        assert!(brain.idle(), "the cancelled commands have no results");
    }
}

#[test]
fn takeover_while_waiting_includes_the_incoming_batch() {
    let (mut c, mut brain, h) = drive_session();
    brain.say(
        "computer.commands",
        json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "wait 500"), cmd("c3", "press a")]}),
    );
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    brain.say("computer.commands", json!({"cmds": [cmd("c4", "press b")]}));
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3", "c4"], "released": ["shift"]})
    );
    let results = brain.expect("computer.command.results");
    let refused = results["results"].as_array().unwrap();
    assert_eq!(refused.len(), 3);
    for (r, id) in refused.iter().zip(["c2", "c3", "c4"]) {
        assert_eq!(r["cmd_id"], id);
        assert_eq!(r["ok"], json!(false));
    }
    assert!(h.held.borrow().is_empty());
}

/// Accept a move between refusals. Leave input classification to the session.
struct OffTargetInput {
    inner: Box<dyn Input>,
    error: &'static str,
}

impl Input for OffTargetInput {
    fn name(&self) -> &'static str {
        self.inner.name()
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if matches!(events, [PlannedEvent::MouseMove { .. }]) {
            self.inner.post(events, mode, target)
        } else {
            Err(self.error.into())
        }
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.inner.release_all()
    }
}

fn off_target_session(client: &str, mode: Mode, error: &'static str) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (mut backends, h) = fakes::backends(Some(APP));
    backends.input = Box::new(OffTargetInput {
        inner: backends.input,
        error,
    });
    let mut cfg = ClientConfig::new(client);
    cfg.mode = mode;
    cfg.drive_consent = mode == Mode::Drive;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    (c, brain, h)
}

#[test]
fn background_off_target_window_refusals_get_distinct_local_hints() {
    let (mut c, mut brain, h) = off_target_session("freefall-windows/0.1", Mode::Background, "off_target_window");
    let bg = |id: &str, line: &str| json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background"});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            bg("p1", "click 10 20"),
            bg("ok", "move 30 40"),
            bg("k1", r#"type "search words""#),
            bg("k2", "press return"),
            bg("p2", "scroll 20 30 0 1"),
        ]),
    );
    assert_eq!(r.len(), 5);
    for (res, id) in r.iter().zip(["p1", "ok", "k1", "k2", "p2"]) {
        assert_eq!(res["cmd_id"], id);
        assert_eq!(res["ok"], id == "ok");
        if id == "ok" {
            assert_eq!(res["observed"]["via"], "pid-events");
        } else {
            assert_eq!(res["error"], "off_target_window");
            assert!(res.get("observed").is_none());
        }
    }
    let pointer = "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
    let keyboard = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";
    assert_eq!(
        c.refusal_hints().collect::<Vec<_>>(),
        [
            format!("p1: {pointer}"),
            format!("k1: {keyboard}"),
            format!("k2: {keyboard}"),
            format!("p2: {pointer}")
        ]
    );
    assert!(c.log.is_empty() && c.said.is_empty());
    assert_eq!(h.posted.borrow().len(), 1);
    assert_eq!(h.released.borrow().len(), 4);
}

#[test]
fn off_target_window_hints_stay_gated_to_exact_windows_background_post_failures() {
    let windows = "freefall-windows/0.1";
    for (client, mode, error) in [
        ("freefall-linux/0.1", Mode::Background, "off_target_window"),
        (windows, Mode::Drive, "off_target_window"),
        (
            windows,
            Mode::Background,
            "off_target_window: the target app is not in front",
        ),
        (windows, Mode::Background, "input: blocked part way (fake)"),
    ] {
        let (mut c, mut brain, _) = off_target_session(client, mode, error);
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1}]),
        );
        assert_eq!(r[0]["error"], error);
        assert!(c.refusal_hints().next().is_none());
    }

    let (mut c, mut brain, _) = off_target_session(windows, Mode::Background, "off_target_window");
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 10 10", "frame_seq": 99},
            {"cmd_id": "c2", "line": "press #1", "frame_seq": 1, "element": {"table": "t9", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["error"], "no_frame_mapping");
    assert_eq!(r[1]["error"], "stale_target");
    assert!(c.refusal_hints().next().is_none());

    c.cfg.scope = CaptureScope::FullScreen { display: 1 };
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c3", "line": "press return", "frame_seq": 1}]),
    );
    assert_eq!(r[0]["error"], "no_target_app");
    assert!(c.refusal_hints().next().is_none());
}

/// Hands out `events` once, as soon as `read` says the slow read ran.
fn after(read: impl Fn() -> bool + 'static, events: Vec<UserEvent>) -> Box<dyn FnMut() -> Vec<UserEvent>> {
    let mut events = Some(events);
    Box::new(move || {
        if read() {
            events.take().unwrap_or_default()
        } else {
            Vec::new()
        }
    })
}

fn esc_after(read: impl Fn() -> bool + 'static) -> Box<dyn FnMut() -> Vec<UserEvent>> {
    after(read, vec![esc(1.0), esc(1.2)])
}

#[test]
fn a_stop_during_a_screen_read_sends_nothing_of_it() {
    // Esc twice while the frame is grabbed: the frame stays here.
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    h.tree.borrow_mut().push(button("Send", [40, 50, 100, 40], true));
    let grabs = h.grabs.clone();
    c.set_user_monitor(esc_after(move || *grabs.borrow() == 1));
    assert!(!c.capture_once().unwrap(), "no frame was sent");
    assert!(c.stopped());
    assert_eq!(brain.expect("computer.input.nack")["scope"], json!("escape"));
    assert!(brain.idle(), "neither the frame nor the controls");
    assert!(h.ax_reads.borrow().is_empty(), "the controls are not read any more");
    c.send_text("open the menu").unwrap();
    assert!(brain.idle(), "a request after the stop would start a task");

    // While the controls are read: they stay here.
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    h.tree.borrow_mut().push(button("Send", [40, 50, 100, 40], true));
    let reads = h.ax_reads.clone();
    c.set_user_monitor(esc_after(move || reads.borrow().len() == 1));
    c.capture_once().unwrap();
    assert!(c.stopped());
    brain.expect("media");
    brain.expect("media.frame.meta");
    assert_eq!(brain.expect("computer.input.nack")["scope"], json!("escape"));
    assert!(brain.idle(), "no controls after the stop");

    // While the brain's own question about the controls is answered.
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    h.tree.borrow_mut().push(button("Send", [40, 50, 100, 40], true));
    assert!(c.capture_once().unwrap());
    for kind in ["media", "media.frame.meta", "ax.elements"] {
        brain.expect(kind);
    }
    let reads = h.ax_reads.clone();
    c.set_user_monitor(esc_after(move || reads.borrow().len() == 2));
    brain.say("ax.query", json!({"query_id": "q1", "query": "elements"}));
    c.pump(T).unwrap();
    assert!(c.stopped());
    assert_eq!(brain.expect("computer.input.nack")["scope"], json!("escape"));
    assert!(brain.idle(), "no answer after the stop");
}

#[test]
fn a_takeover_during_the_grab_drops_the_frame_from_before_it() {
    // The brain takes a frame that follows the notice as a newer screen.
    let (mut c, mut brain, h) = drive_session();
    brain.say(
        "computer.commands",
        json!({"cmds": [cmd("c1", "wait 5000"), cmd("c2", "press a")]}),
    );
    c.pump(T).unwrap();
    let before = *h.grabs.borrow();
    let grabs = h.grabs.clone();
    c.set_user_monitor(after(move || *grabs.borrow() > before, vec![CLICK]));
    assert!(!c.capture_once().unwrap(), "the frame from before the click is dropped");
    assert!(!c.stopped());
    let nack = brain.expect("computer.input.nack");
    assert_eq!(
        (&nack["scope"], &nack["cmd_ids"]),
        (&json!("user-input"), &json!(["c1", "c2"]))
    );
    brain.expect("computer.command.results");
    assert!(brain.idle(), "no frame follows the notice");
    assert!(c.capture_once().unwrap(), "the next frame is sent");
    brain.expect("media");
}

#[test]
fn other_input_during_a_screen_read_still_sends_it() {
    // One Esc, or a click while nothing runs, is not a stop.
    for event in [esc(1.0), CLICK] {
        let (mut c, mut brain, h) = session(Mode::DryRun, true);
        h.tree.borrow_mut().push(button("Send", [40, 50, 100, 40], true));
        c.set_user_monitor(monitor(vec![vec![event], vec![]]));
        assert!(c.capture_once().unwrap());
        assert!(!c.stopped());
        for kind in ["media", "media.frame.meta", "ax.elements"] {
            brain.expect(kind);
        }
        assert!(brain.idle());
    }
}

#[test]
fn a_plain_type_goes_only_to_the_box_that_had_the_keyboard_in_the_picture() {
    let (message, search) = (Some(vec![42, 1]), Some(vec![42, 2]));
    let unsteady = Some(vec![]);
    let stale = ["stale_target"];
    let cases: Vec<(_, _, &[&str], &[&str])> = vec![
        (&message, &message, &["type \"hi\""], &["ok"]),
        (&message, &search, &["type \"hi\""], &stale),
        (&message, &search, &["press ctrl+a"], &stale),
        // Talking does not move it, and only our own line may.
        (
            &message,
            &search,
            &["say \"now\"", "type \"hi\""],
            &["ok", "stale_target"],
        ),
        (&message, &search, &["click 640 360", "type \"hi\""], &["ok", "ok"]),
        // Not known then or now (another app is in front): as before.
        (&None, &search, &["type \"hi\""], &["ok"]),
        (&message, &None, &["type \"hi\""], &["ok"]),
        // An app whose ids change at every read: they say nothing.
        (&unsteady, &unsteady, &["type \"hi\""], &["ok"]),
        // These do not go to the box with the keyboard.
        (
            &message,
            &search,
            &["scroll 640 360 0 3", "release shift"],
            &["ok", "ok"],
        ),
    ];
    for (before, now, lines, want) in cases {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        *h.focused.borrow_mut() = before.clone();
        assert!(c.capture_once().unwrap());
        for kind in ["media", "media.frame.meta", "ax.elements"] {
            brain.expect(kind);
        }
        *h.focused.borrow_mut() = now.clone();
        let mut run = |seq: u32| -> Vec<String> {
            let cmd = |(i, line): (usize, &&str)| json!({"cmd_id": format!("c{i}"), "line": line, "frame_seq": seq, "mode": "background"});
            let cmds: Vec<Value> = lines.iter().enumerate().map(cmd).collect();
            let results = command(&mut brain, &mut c, json!(cmds));
            results
                .iter()
                .map(|r| r["error"].as_str().unwrap_or("ok").to_string())
                .collect()
        };
        assert_eq!(run(1), want, "{before:?} -> {now:?}: {lines:?}");
        let refused = want.contains(&"stale_target");
        assert_eq!(h.posted.borrow().is_empty(), refused);
        if refused {
            // The next picture shows where the keyboard is now.
            assert!(c.capture_once().unwrap());
            for kind in ["media", "media.frame.meta", "ax.elements"] {
                brain.expect(kind);
            }
            let cmd = json!([{"cmd_id": "c9", "line": lines.last().unwrap(), "frame_seq": 2, "mode": "background"}]);
            assert_eq!(command(&mut brain, &mut c, cmd)[0]["ok"], true);
        }
    }
}

#[test]
fn a_refused_type_does_not_let_the_next_one_through() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    *h.focused.borrow_mut() = Some(vec![42, 1]);
    for _ in 0..2 {
        assert!(c.capture_once().unwrap());
        for kind in ["media", "media.frame.meta", "ax.elements"] {
            brain.expect(kind);
        }
    }
    *h.focused.borrow_mut() = Some(vec![42, 2]);
    // Again from the same picture, then from the other one before the move.
    for (i, seq) in [1, 1, 2].into_iter().enumerate() {
        let cmd = json!([{"cmd_id": format!("c{i}"), "line": "type \"hi\"", "frame_seq": seq, "mode": "background"}]);
        assert_eq!(command(&mut brain, &mut c, cmd)[0]["error"], "stale_target", "try {i}");
    }
    assert!(h.posted.borrow().is_empty());
}
