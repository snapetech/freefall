import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

/// A request made while Freefall.app lacks a grant is not queued or sent: the
/// answer card names the missing grant, and the status for `freefall-client doctor` is
/// recorded either way.
private final class CountingMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    private(set) var starts = 0
    func start() throws { starts += 1 }
    func stop() {}
}

@MainActor
private func readinessState(_ p: InputReadiness.Permissions, mic: CountingMic = CountingMic())
    -> (AppState, () -> [InputReadiness.Status]) {
    KeychainStore.service = "ai.freefall.input-readiness-tests"
    let suite = "ai.freefall.app.input-readiness-tests"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, mic: mic)
    s.keyIsSaved = { _ in false }
    s.provider = "OpenAI"
    s.model = "gpt-6-luna"
    s.captureMode = .screen
    s.consent = Disclosure.Consent(accepted: Set(s.recipients(includeLive: true)))
    s.startAudioWatch = { _ in { } }
    s.readPermissions = { p }
    var recorded: [InputReadiness.Status] = []
    s.recordReadiness = { recorded.append($0) }
    s.session = ClientSession(config: SessionConfig())
    s.status = .connected
    return (s, { recorded })
}

@MainActor @Test func typedRequestWithoutScreenRecordingIsNotSentAndSaysWhatToTurnOn() {
    let (s, recorded) = readinessState(.init(screenRecording: false, accessibility: true, microphone: .allowed))
    s.draft = "open the Downloads folder"
    s.ask("open the Downloads folder")
    #expect(s.pendingText.isEmpty)
    #expect(s.answerIsProblem)
    #expect(s.answer?.contains("Screen Recording is off for Freefall") == true)
    #expect(s.draft == "open the Downloads folder", "the request can be sent again once it is fixed")
    let status = recorded().last
    #expect(status?.problems == ["screen-recording", "model-key"])
    #expect(status?.provider == "OpenAI")
}

/// The preflight said no, but this session's capture delivered a frame a
/// moment ago: Screen Recording works, so the request goes out.
@MainActor @Test func aPreflightFalseNegativeDoesNotStopARequestWhileFramesArrive() {
    let (s, recorded) = readinessState(.init(screenRecording: false, accessibility: true, microphone: .allowed))
    s.session?.noteScreenFrame()
    s.draft = "scroll down"
    s.ask("scroll down")
    #expect(!s.answerIsProblem)
    #expect(s.answer == nil)
    #expect(s.draft.isEmpty, "sent at once")
    let status = recorded().last
    #expect(status?.screenRecording == false)
    #expect(status?.screenFramesSeen == true)
    #expect(status?.problems == ["model-key"])
}

@Test func onlyARecentFrameCanSpareARepeatScreenRecordingPrompt() {
    let now = Date(timeIntervalSince1970: 1_000)
    let window = InputReadiness.framesSeenWindow
    let cases: [(Date?, Bool)] = [(nil, true), (now, false), (now.addingTimeInterval(-window), false),
                                  (now.addingTimeInterval(-window - 1), true), (now.addingTimeInterval(1), true)]
    for (lastFrame, needsPrompt) in cases {
        #expect(PermissionsModel.shouldRequestScreenRecording(preflight: false, lastFrame: lastFrame, now: now) == needsPrompt)
        #expect(!PermissionsModel.shouldRequestScreenRecording(preflight: true, lastFrame: lastFrame, now: now))
    }
}

@MainActor @Test func aRecordedFrameAloneCannotConfirmThePermissionRow() {
    let (s, _) = readinessState(.init(screenRecording: false, accessibility: true, microphone: .allowed))
    let now = Date()
    s.session?.noteScreenFrame(at: now)
    #expect(s.currentPermissions(now: now).screenFramesSeen)
    #expect(s.permissionFrame == nil)
}

@MainActor @Test func anOldFrameIsNoProofOfScreenRecording() {
    let (s, _) = readinessState(.init(screenRecording: false, accessibility: true, microphone: .allowed))
    s.session?.noteScreenFrame(at: Date().addingTimeInterval(-60))
    s.ask("scroll down")
    #expect(s.pendingText.isEmpty)
    #expect(s.answer?.contains("Screen Recording is off for Freefall") == true)
}

@MainActor @Test func typedRequestWithoutAccessibilityIsNotSent() {
    let (s, _) = readinessState(.init(screenRecording: true, accessibility: false, microphone: .denied))
    s.ask("scroll down")
    #expect(s.pendingText.isEmpty)
    #expect(s.answer?.contains("is off for Freefall, so no screen is sent") == true)
}

@MainActor @Test func talkShortcutWithTheMicrophoneOffDoesNotShowListening() {
    let mic = CountingMic()
    let (s, recorded) = readinessState(.init(screenRecording: true, accessibility: true, microphone: .denied), mic: mic)
    s.startListening()
    #expect(mic.starts == 0)
    #expect(!s.listening)
    #expect(s.answer?.contains("the microphone is off for Freefall") == true)
    #expect(recorded().last?.microphone == .denied)
}

@MainActor @Test(arguments: [true, false])
func failedLaunchReturnsTheUnsentAskForAnExplicitRetry(immediate: Bool) {
    let (s, _) = readinessState(.init(screenRecording: true, accessibility: true, microphone: .denied))
    s.session = nil
    s.status = .off
    s.autoStartBrain = true
    s.brainURL = "ws://127.0.0.1:8765/v1/session"
    var fail: (() -> Void)?
    s.ensureBrain = { _, finish in
        if immediate { finish(.failed("Unavailable")) } else { fail = { finish(.failed("Unavailable")) } }
    }
    let original = "  Find the invoice date  "
    s.draft = original
    s.ask(s.draft)
    fail?()
    #expect(s.draft == original && s.pendingText.isEmpty)
}

@MainActor @Test func aFailedAskRespectsNewEditsStopAndReplay() {
    let (s, _) = readinessState(.init(screenRecording: true, accessibility: true, microphone: .denied))
    s.session = nil
    s.status = .connecting
    for newer in ["New draft", ""] {
        s.draft = "First"
        s.ask(s.draft)
        s.draft = "Editing"
        s.draft = newer
        s.failPending("Disconnected")
        #expect(s.draft == newer && s.pendingText.isEmpty)
    }
    s.draft = "Cancelled"
    s.ask(s.draft)
    s.stop()
    s.failPending("Late failure")
    #expect(s.draft.isEmpty)
    s.ask("History item", replay: true)
    s.failPending("Disconnected")
    #expect(s.draft.isEmpty && s.pendingText.isEmpty)
}

@MainActor @Test func aFailedConnectionLeavesTheLatestAskButNeverResendsIt() {
    let (s, _) = readinessState(.init(screenRecording: true, accessibility: true, microphone: .denied))
    s.session = nil
    s.status = .connecting
    for text in ["First", "Second"] {
        s.draft = text
        s.ask(s.draft)
    }
    s.failPending("Unavailable")
    #expect(s.draft == "Second" && s.pendingText.isEmpty)
    s.draft = ""
    s.failPending("Late disconnect")
    #expect(s.draft.isEmpty && s.pendingText.isEmpty)
}

@MainActor @Test func typingStillWorksWithTheMicrophoneOff() {
    let (s, _) = readinessState(.init(screenRecording: true, accessibility: true, microphone: .denied))
    s.draft = "scroll down"
    s.ask("scroll down")  // the session is up: sent at once
    #expect(s.draft.isEmpty)
    #expect(!s.answerIsProblem)
    #expect(s.answer == nil)
}

@MainActor @Test func selfTestSessionsAreNeverStopped() {
    let (s, recorded) = readinessState(.init(screenRecording: false, accessibility: false, microphone: .denied))
    s.quietSessions = true
    #expect(s.checkReadiness(for: .typed) == nil)
    #expect(recorded().count == 1)
}
