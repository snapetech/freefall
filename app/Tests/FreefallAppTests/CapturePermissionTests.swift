import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

/// Drive the real local capture-failure callback into the app. No capture,
/// permission dialog, microphone, socket or brain process is started.
@MainActor
@Suite struct CapturePermissionTests {
    func session(_ state: AppState) -> (ClientSession, ScreenCapturer) {
        var config = SessionConfig()
        config.captureMode = .screen
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        session.capturing = true
        state.session = session
        state.wire(session)
        return (session, source)
    }

    func denied(_ session: ClientSession, _ source: ScreenCapturer) {
        session.captureStartFailed(source, error: NSError(domain: "com.apple.ScreenCaptureKit.SCStreamErrorDomain", code: -3801),
                                   permitted: false)
    }

    @Test(arguments: [false, true])
    func missingPermissionStopsTheSessionWithoutAutomaticRetry(connected: Bool) {
        let state = onboardingState()
        var retries = 0
        state.scheduleReconnect = { _, _ in retries += 1 }
        state.status = connected ? .connected : .connecting
        state.pendingText = ["Do not replay this request"]
        state.insertPending = true
        let (session, source) = session(state)

        denied(session, source)

        #expect(session.stopped && source.stopped)
        #expect(state.session == nil && state.pendingText.isEmpty)
        #expect(!state.insertPending)
        #expect(state.status == .unreachable(state.brainNote ?? ""))
        #expect(state.brainNote?.contains("Screen Recording") == true)
        #expect(state.brainNote?.contains("quit and reopen") == true)
        #expect(state.answer == state.brainNote && state.answerIsProblem)
        #expect(retries == 0 && state.reconnectAttempt == 0)
        // A reply already queued by the socket cannot make this session ready.
        session.events.connected(SessionCreated(session: "late"))
        #expect(state.session == nil && state.status != .connected)
    }

    @Test func cancelsAnOutstandingReconnectAndDoesNotReplayPendingText() {
        let state = onboardingState()
        state.status = .connected
        var retry: DispatchWorkItem?
        state.scheduleReconnect = { _, work in retry = work }
        state.recover(after: "A prior connection was lost")
        state.pendingText = ["Do not replay this request"]
        let (session, source) = session(state)
        denied(session, source)

        #expect(retry?.isCancelled == true)
        #expect(state.reconnectAttempt == 0)
        // Explicit Retry opens a new session without retaining the old request.
        var starts = 0
        state.autoStartBrain = true
        state.ensureBrain = { _, _ in starts += 1 }
        retry?.perform()
        #expect(starts == 0)
        state.connect()
        #expect(starts == 1 && state.status == .connecting)
        #expect(state.pendingText.isEmpty)
    }

    @Test func anOldSessionsPermissionFailureCannotStopItsReplacement() {
        let state = onboardingState()
        let (old, source) = session(state)
        let (current, _) = session(state)
        state.status = .connected
        denied(old, source)
        #expect(state.session === current && !current.stopped)
        #expect(state.status == .connected && state.brainNote == nil)
    }

    @Test func permissionFailureEndsLiveAndPushToTalkWithoutOpeningAMicrophone() {
        let state = onboardingState()
        let (session, source) = session(state)
        state.status = .connected
        state.live = true
        state.listening = true
        denied(session, source)
        #expect(!state.live && !state.listening && !state.mic.running)
        #expect(state.session == nil && session.stopped)
    }

    @Test func privateWindowRefusalKeepsTheSessionForItsExistingRetry() {
        let state = onboardingState()
        var config = SessionConfig()
        config.captureMode = .app
        config.targetApp = "CaptureTestTarget"
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        session.capturing = true
        state.session = session
        state.wire(session)
        state.status = .connected

        session.captureStartFailed(source, error: NSError(domain: "Freefall", code: 2), permitted: true)

        #expect(state.session === session && !session.stopped && !source.stopped)
        #expect(state.status == .connected && !session.capturing)
        #expect(state.brainNote == nil)
    }
}
