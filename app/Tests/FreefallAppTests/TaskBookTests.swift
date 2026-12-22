import Foundation
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private func step(_ id: String, _ line: String) -> Step {
    Step(id: id, line: line, text: line, status: .done)
}

@Test func aRestartedBrainStartsANewRecordForTheSameTaskID() {
    var tasks: [TaskRecord] = []
    let first = Date(timeIntervalSince1970: 1000)
    TaskBook.update(TaskUpdated(taskID: "1", state: "active", title: "open Google Chrome"), session: "s_a", mode: "background", in: &tasks, now: first)
    TaskBook.record(step("c_000000000001", "press cmd+space"), session: "s_a", in: &tasks)
    TaskBook.update(TaskUpdated(taskID: "1", state: "done", title: "open Google Chrome"), session: "s_a", mode: "background", in: &tasks, now: first.addingTimeInterval(5))

    // The brain restarts: task "1" and command c_000000000001 again.
    let second = Date(timeIntervalSince1970: 2000)
    TaskBook.update(TaskUpdated(taskID: "1", state: "active", title: "search YouTube"), session: "s_b", mode: "drive", in: &tasks, now: second)
    TaskBook.record(step("c_000000000001", "click 10 10"), session: "s_b", in: &tasks)
    TaskBook.update(TaskUpdated(taskID: "1", state: "done", title: "search YouTube"), session: "s_b", mode: "drive", in: &tasks, now: second.addingTimeInterval(3))

    #expect(tasks.count == 2)
    let new = tasks[0], old = tasks[1]
    #expect(new.id != old.id)
    #expect(new.title == "search YouTube" && new.mode == "drive" && new.started == second)
    #expect(new.ended == second.addingTimeInterval(3))
    #expect(new.steps.map(\.line) == ["click 10 10"])
    #expect(old.title == "open Google Chrome" && old.mode == "background" && old.started == first)
    #expect(old.ended == first.addingTimeInterval(5))
    #expect(old.steps.map(\.line) == ["press cmd+space"])
}

@Test func stepsAndClocksIgnoreStaleRecordsFromHistory() {
    // An older record (raw task id, no run) left "active" when the app quit.
    var tasks = [TaskRecord(id: "1", title: "old", state: "active", started: Date(timeIntervalSince1970: 0), mode: "background",
                            steps: [step("c_000000000001", "press cmd+space")])]
    TaskBook.record(step("c_000000000001", "type x"), session: "s_b", in: &tasks)
    #expect(tasks[0].steps.map(\.line) == ["press cmd+space"])
    #expect(TaskBook.stepIndex(cmd: "c_000000000001", session: "s_b", in: tasks) == nil)

    TaskBook.update(TaskUpdated(taskID: "1", state: "active", title: "new"), session: "s_b", mode: "drive", in: &tasks)
    TaskBook.record(step("c_000000000001", "type x"), session: "s_b", in: &tasks)
    #expect(tasks.count == 2)
    #expect(tasks[0].steps.map(\.line) == ["type x"])
    #expect(tasks[1].steps.map(\.line) == ["press cmd+space"])
    #expect(TaskBook.stepIndex(cmd: "c_000000000001", session: "s_b", in: tasks)! == (0, 0))
}

@Test func olderHistoryFilesStillLoad() throws {
    let json = """
    [{"id":"2","title":"open Google Chrome","state":"done","started":700000000,"ended":700000010,"mode":"background","notes":[],
      "steps":[{"id":"c_000000000001","line":"press cmd+space","text":"Pressed cmd+space","status":"done","ok":true,"via":"pid-events"}]}]
    """
    let tasks = try JSONDecoder().decode([TaskRecord].self, from: Data(json.utf8))
    #expect(tasks.count == 1 && tasks[0].id == "2" && tasks[0].run == nil && tasks[0].steps.count == 1)
}

@Test func taskHistoryRetainsOnlyNewestFinishedRunsWithoutDroppingPendingRuns() {
    let start = Date(timeIntervalSince1970: 1000)
    var tasks = (1...200).map { number in
        TaskRecord(id: String(number), title: "Finished", state: "done", started: start, ended: start, mode: "guide")
    }
    tasks += [
        TaskRecord(id: "active", run: "test/active", title: "Active", state: "active", started: start, mode: "guide"),
        TaskRecord(id: "queued", run: "test/queued", title: "Queued", state: "queued", started: start, mode: "guide"),
    ]
    TaskBook.update(TaskUpdated(taskID: "new", state: "done", title: "New"), session: "test", mode: "guide", in: &tasks, now: start)
    #expect(tasks.count == 202)
    #expect(tasks.first?.title == "New")
    #expect(!tasks.contains { $0.id == "200" })
    #expect(tasks.suffix(2).map(\.id) == ["active", "queued"])

    TaskBook.update(TaskUpdated(taskID: "active", state: "done", title: "Active"), session: "test", mode: "guide", in: &tasks, now: start)
    #expect(tasks.count == 201)
    #expect(tasks.last?.id == "queued")
}

@Test func anUnfinishedRecordOfAnEarlierSessionCountsTowardTheHistoryLimit() {
    let start = Date(timeIntervalSince1970: 1000)
    // The app quit mid-task last time: that record stays "active" for good.
    let stale = TaskRecord(id: "stale", run: "old/1", title: "Interrupted", state: "active", started: start, mode: "guide")
    var tasks = [stale] + (1...199).map { number in
        TaskRecord(id: String(number), title: "Finished", state: "done", started: start, ended: start, mode: "guide")
    }
    TaskBook.update(TaskUpdated(taskID: "a", state: "done", title: "A"), session: "new", mode: "guide", in: &tasks, now: start)
    #expect(tasks.count == 200 && tasks.contains { $0.id == "stale" })
    TaskBook.update(TaskUpdated(taskID: "b", state: "active", title: "B"), session: "new", mode: "guide", in: &tasks, now: start)
    #expect(tasks.count == 201)  // this session's active run is outside the limit
    TaskBook.update(TaskUpdated(taskID: "c", state: "done", title: "C"), session: "new", mode: "guide", in: &tasks, now: start)
    #expect(tasks.count == 201 && tasks.contains { $0.title == "B" })
    #expect(!tasks.contains { $0.id == "199" })
    for n in 0..<200 {
        TaskBook.update(TaskUpdated(taskID: "d\(n)", state: "done", title: "D"), session: "new", mode: "guide", in: &tasks, now: start)
    }
    #expect(!tasks.contains { $0.id == "stale" })
    #expect(tasks.contains { $0.title == "B" && $0.state == "active" })
}

@Test func settlingStaleTasksStopsEarlierSessionsWithStepBoundedEndTime() {
    let start = Date(timeIntervalSince1970: 1000)
    var s1 = step("c_000000000001", "open \"Safari\"")
    s1.think = 1200
    s1.act = 300
    var s2 = step("c_000000000002", "wait 2000")
    s2.think = 1300
    s2.act = 2000
    var tasks = [
        TaskRecord(id: "live", run: "s_now/1", title: "Current", state: "active", started: start, mode: "drive"),
        TaskRecord(id: "queued", run: "s_now/2", title: "Queued", state: "queued", started: start, mode: "drive"),
        TaskRecord(id: "orphan", run: "s_old/1", title: "Orphan", state: "active", started: start, mode: "background", steps: [s1, s2]),
    ]
    #expect(TaskBook.settleStale(keepingSession: "s_now", in: &tasks))
    #expect(tasks[0].state == "active" && tasks[0].ended == nil)
    #expect(tasks[1].state == "queued" && tasks[1].ended == nil)
    #expect(tasks[2].state == "stopped" && tasks[2].ended == start.addingTimeInterval(3.3))
    #expect(!TaskBook.settleStale(keepingSession: "s_now", in: &tasks))
}

@MainActor
@Test func staleActiveTasksSettleAcrossLoadStopAndDisconnect() throws {
    let suite = "ai.freefall.app.stale-task-lifecycle-tests"
    let store = try #require(UserDefaults(suiteName: suite))
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }

    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("freefall-history-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let file = dir.appendingPathComponent("history.json")

    let start = Date(timeIntervalSince1970: 1000)
    var firstStep = step("c_000000000001", "open \"TextEdit\"")
    firstStep.act = 1500
    let seed = [
        TaskRecord(id: "crash", run: "s_dead/1", title: "Interrupted", state: "active", started: start, mode: "background", steps: [firstStep]),
        TaskRecord(id: "done", run: "s_dead/0", title: "Finished", state: "done", started: start, ended: start.addingTimeInterval(2), mode: "guide"),
    ]
    try JSONEncoder().encode(seed).write(to: file, options: .atomic)

    let state = AppState(store: store, historyURL: file)
    #expect(state.tasks.map(\.state) == ["stopped", "done"])
    #expect(state.tasks[0].ended == start.addingTimeInterval(1.5))
    let reloaded = try JSONDecoder().decode([TaskRecord].self, from: Data(contentsOf: file))
    #expect(reloaded[0].state == "stopped" && reloaded[0].ended == start.addingTimeInterval(1.5))

    state.status = .connected
    state.brainSession = "s_now"
    state.tasks.insert(TaskRecord(id: "orphan", run: "s_prev/2", title: "Orphan", state: "active", started: start, mode: "drive"), at: 0)
    #expect(state.current == nil)
    #expect(state.recent.map(\.id) == ["orphan", "crash", "done"])
    state.stop()
    #expect(state.tasks[0].state == "stopped" && state.tasks[0].ended != nil)

    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "Active now"))
    #expect(state.current?.title == "Active now")
    client.events.disconnected("connection closed")
    #expect(state.current == nil)
    #expect(state.tasks.first?.state == "stopped" && state.tasks.first?.ended != nil)
}

@MainActor
@Test func currentTaskIgnoresUnfinishedRunsFromPreviousSessions() throws {
    let suite = "ai.freefall.app.current-task-tests-\(UUID().uuidString)"
    let store = try #require(UserDefaults(suiteName: suite))
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    let old = TaskRecord(id: "old", run: "s_a/1", title: "Interrupted", state: "active", started: Date(), mode: "guide")
    let legacy = TaskRecord(id: "1", title: "Legacy", state: "active", started: Date(), mode: "guide")
    state.tasks = [old, legacy]
    state.status = .connected
    #expect(state.current == nil)

    state.brainSession = "s_a"
    #expect(state.current?.id == old.id)
    state.status = .unreachable("disconnected")
    #expect(state.current == nil)
    state.brainSession = "s_b"
    state.status = .connected
    #expect(state.current == nil)

    // The new session reuses task 1. Finishing it must not bring back an old run.
    TaskBook.update(TaskUpdated(taskID: "1", state: "active", title: "New"),
                    session: state.brainSession, mode: "guide", in: &state.tasks)
    #expect(state.current?.run == "s_b/1")
    TaskBook.update(TaskUpdated(taskID: "1", state: "done", title: "New"),
                    session: state.brainSession, mode: "guide", in: &state.tasks)
    #expect(state.current == nil)
    #expect(Array(state.tasks.suffix(2)) == [old, legacy])
}
