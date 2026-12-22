import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

/// No screen capture or system permission prompt.
@MainActor
@Suite struct CaptureStartTests {
    @Test func burstsOnlyAfterSuccessfulRealInputThatCanChangeTheScreen() {
        let background = InputMode.background.rawValue
        let executed = ExecOutcome(ok: true, via: "ax-press")
        let rejected = ExecOutcome(ok: false, error: "stale_target", via: "none")
        let noop = ExecOutcome(ok: true, via: "noop")

        #expect(ClientSession.shouldBurstCapture(after: .pressElement(n: 2), mode: background, outcome: executed))
        #expect(ClientSession.shouldBurstCapture(after: .typeElement(n: 1, text: "Jev"), mode: background, outcome: executed))
        #expect(!ClientSession.shouldBurstCapture(after: .pressElement(n: 2), mode: background, outcome: rejected))
        #expect(!ClientSession.shouldBurstCapture(after: .pressElement(n: 2), mode: background, outcome: noop))
        #expect(!ClientSession.shouldBurstCapture(after: .pressElement(n: 2), mode: InputMode.dryRun.rawValue, outcome: executed))
        #expect(!ClientSession.shouldBurstCapture(after: .move(x: 10, y: 10), mode: background, outcome: executed))
        #expect(!ClientSession.shouldBurstCapture(after: .scroll(x: 10, y: 10, dx: 0, dy: 0), mode: background, outcome: executed))
    }

    @Test func reportsOneActionableErrorPerFailureAndAllowsRetry() {
        var config = SessionConfig()
        config.captureMode = .app
        config.targetApp = "PrivateTestTarget"
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        session.capturing = true
        var errors: [ErrorEvent] = []
        var logs: [String] = []
        session.events.error = { errors.append($0) }
        session.events.log = { logs.append($0) }
        let refused = NSError(domain: "Freefall", code: 2, userInfo: [NSLocalizedDescriptionKey: "PrivateTestTarget"])
        session.captureStartFailed(source, error: refused, permitted: false)
        session.captureStartFailed(source, error: refused, permitted: false)
        #expect(!session.capturing)
        #expect(errors.count == 1 && errors.first?.code == "capture_permission")
        #expect(errors.first?.message.contains("Screen Recording") == true)
        #expect(errors.first?.message.contains("quit and reopen") == true)
        session.captureStartFailed(source, error: refused, permitted: true)
        #expect(errors.last?.message == "Show the shared app's window")
        #expect(!logs.joined().contains("PrivateTestTarget"))
        #expect(session.configCapture().mode == .app)
        #expect(session.configCapture().targetApp == config.targetApp)
    }

    @Test func distinguishesMissingSelectionFromOtherCaptureFailures() {
        var config = SessionConfig()
        config.captureMode = .app
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        var errors: [String] = []
        session.events.error = { errors.append($0.message) }
        session.captureStartFailed(source, error: NSError(domain: "Freefall", code: 2), permitted: true)
        session.captureStartFailed(source, error: NSError(domain: "Different", code: 2), permitted: true)
        #expect(errors == ["Choose an app to share", "Screen capture failed. Try reconnecting."])
        #expect(session.configCapture().mode == .app && session.configCapture().targetApp == nil)
    }

    @Test func ignoresLateFailureAfterReplacementOrClose() {
        let session = ClientSession(config: SessionConfig())
        let old = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
        let current = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
        session.capturer = current
        session.capturing = true
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        let failure = NSError(domain: "Test", code: 1)
        session.captureStartFailed(old, error: failure, permitted: false)
        #expect(session.capturing && errors.isEmpty)
        session.close()
        session.captureStartFailed(current, error: failure, permitted: true)
        #expect(session.capturing && errors.isEmpty)
    }
}

/// No capturer, permission query, window or run-loop timer.
@Suite struct PermissionFrameEvidenceTests {
    let date = Date(timeIntervalSince1970: 1_000)

    func recent(_ evidence: PermissionFrameEvidence, now: Double = 11, wallAge: Double = 1,
                connected: Bool = true, capturing: Bool = true, stopped: Bool = false, held: Bool = false,
                bound: Bool = true, frameTime: Double = 10, seq: UInt32 = 7, display: UInt32? = 2) -> Bool {
        var history = FrameHistory()
        history.record(seq: 7, ts: frameTime, changedRect: [])
        return evidence.recent(now: now, date: date.addingTimeInterval(wallAge), connected: connected,
                               capturing: capturing, stopped: stopped, held: held, bound: bound,
                               frame: history.latest, seq: seq, display: display) != nil
    }

    @Test func aFrameNeedsBothClocksAndTheCurrentCapture() {
        var e = PermissionFrameEvidence()
        e.reset(at: 1)
        #expect(!recent(e))
        e.record(seq: 7, captured: 10, received: date)
        #expect(recent(e, now: 15, wallAge: 5))
        #expect(!recent(e, now: 15.01))
        #expect(!recent(e, wallAge: 600))  // asleep while uptime barely moved
        #expect(!recent(e, wallAge: -1))
        #expect(!recent(e, now: 9))
        #expect(!recent(e, connected: false))
        #expect(!recent(e, capturing: false))
        #expect(!recent(e, stopped: true))
        #expect(!recent(e, held: true))
        #expect(!recent(e, bound: false))
        #expect(!recent(e, seq: 8))
        #expect(!recent(e, display: nil))
        e.record(seq: 7, captured: 3, received: date)
        #expect(!recent(e))  // an old frame delivered just now
    }

    @Test func retriesAndResumesDiscardEarlierFrames() {
        var e = PermissionFrameEvidence()
        for start in [1.0, 12.0, 23.0] {
            let sent = start + 1
            e.reset(at: start)
            #expect(!recent(e, now: sent, frameTime: sent))
            e.record(seq: 7, captured: start, received: date)
            #expect(!recent(e, now: sent, frameTime: sent))
            e.record(seq: 7, captured: sent, received: date)
            #expect(recent(e, now: sent, frameTime: sent))
        }
    }
}
