import Foundation
import FreefallClient
import Testing
@testable import FreefallApp

@MainActor
@Test func talkingWhileConnectingKeepsTheConnectionAttemptAndTheMicClosed() {
    let state = onboardingState()
    state.autoStartBrain = true
    state.brainURL = "ws://127.0.0.1:8765/v1/session"
    var connects = 0
    var recordings = 0
    state.ensureBrain = { _, _ in connects += 1 }
    state.startTalkInput = { recordings += 1 }

    state.startListening()
    state.stopListening()
    state.startListening()
    #expect(connects == 1)
    #expect(recordings == 0)
    #expect(!state.listening)
    #expect(state.status == .connecting)
    #expect(state.overlay.model.state != .listening)
}

@MainActor
@Test func aNewConnectionDiscardsTheUnfinishedTalk() {
    let state = onboardingState()
    state.autoStartBrain = true
    state.brainURL = "ws://127.0.0.1:8765/v1/session"
    state.ensureBrain = { _, done in done(.failed("Test connection unavailable")) }
    state.session = ClientSession(config: SessionConfig())
    state.status = .connected
    state.startTalkInput = {}
    state.startListening()
    #expect(state.listening)

    state.connect()
    state.stopListening()  // release the shortcut after the old session has closed
    #expect(!state.listening)
    #expect(state.status == .unreachable("Test connection unavailable"))
    #expect(state.overlay.model.state != .thinking)
}

@MainActor
@Test func aDroppedSessionCannotFinishAudioOnTheReplacement() {
    let state = onboardingState()
    state.startTalkInput = {}
    state.scheduleReconnect = { _, _ in }
    let first = ClientSession(config: SessionConfig())
    let next = ClientSession(config: SessionConfig())
    state.session = first
    state.status = .connected
    state.wire(first)
    state.startListening()
    state.mic.onChunk?(Data([1, 0]))
    #expect(first.connection.sentFrames == 1)

    first.events.disconnected("Test disconnect")
    #expect(!state.listening)
    state.session = next
    state.status = .connected
    state.wire(next)
    state.stopListening()
    #expect(next.connection.sentEvents == 0 && next.connection.sentFrames == 0)

    state.startListening()
    first.events.disconnected("Late notification")
    #expect(state.listening)
    state.mic.onChunk?(Data([2, 0]))
    state.stopListening()
    #expect(!state.listening && state.overlay.model.state == .thinking)
    #expect(next.connection.sentEvents == 1 && next.connection.sentFrames == 1)
}

@MainActor
@Test func changingModeDiscardsTalkBeforeClosingItsSession() {
    let state = onboardingState()
    state.mode = .dryRun
    state.session = ClientSession(config: SessionConfig())
    state.status = .connected
    state.startTalkInput = {}
    state.startListening()
    state.mode = .guide
    #expect(!state.listening && state.session == nil)
    state.stopListening()
    #expect(state.overlay.model.state != .thinking)
}
