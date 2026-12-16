import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

/// Regression: during Run onboarding again, picking Fully local or Demo
/// changed the setting but not the running brain, so frames kept going to the
/// old cloud company while the menu bar said they stayed on this Mac.

@Test func aChangeRestartsTheAppsBrainReconnectsAnOtherOneAndOnFirstRunDoesNothing() {
    #expect(BrainLaunch.settingsChange(brainRunning: true, sessionOpen: true) == .restart)
    #expect(BrainLaunch.settingsChange(brainRunning: true, sessionOpen: false) == .restart)
    #expect(BrainLaunch.settingsChange(brainRunning: false, sessionOpen: true) == .reconnect)
    #expect(BrainLaunch.settingsChange(brainRunning: false, sessionOpen: false) == .nothing)
}

@MainActor
@Test func pickingAModelInOnboardingAppliesItToTheRunningBrain() {
    let state = onboardingState()
    var applied = 0
    state.applyBrainSettings = { applied += 1 }

    state.chooseModel("Local")
    #expect(state.provider == "Local")
    #expect(state.model == BrainLaunch.provider(named: "Local").defaultModel)
    #expect(applied == 1)

    state.chooseModel("Demo")
    #expect(state.provider == "Demo")
    #expect(applied == 2)

    state.chooseModel("Anthropic")
    #expect(applied == 3)

    // The same provider again changes nothing and restarts nothing.
    state.chooseModel("Anthropic")
    #expect(applied == 3)
}

@MainActor
@Test func onFirstRunAModelChangeConnectsNothing() {
    let state = onboardingState()
    state.consent = Disclosure.Consent()  // first run: nothing accepted yet
    #expect(state.session == nil && !state.brain.running)

    state.chooseModel("Local")
    state.chooseModel("Demo")

    // Had it connected, the disclosure would have been asked for.
    #expect(state.session == nil)
    #expect(!state.needsDisclosure)
    #expect(state.status == .off)
    #expect(!state.brain.running)
}

@MainActor
@Test func spokenRepliesStayOffForUpgradingUsersAndKeepAnExplicitChoice() {
    let suite = "ai.freefall.app.voice-default-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    store.set("OpenAI", forKey: "provider")  // an install from before, never touched voice
    #expect(!AppState(store: store).voiceOn)
    store.set(true, forKey: "voiceOn")  // someone who turned it on keeps it
    #expect(AppState(store: store).voiceOn)
}

/// The Live model's voice follows Speak replies: off by default, on only for
/// someone who turned spoken replies on, and never in a quiet session.
@MainActor
@Test func liveVoiceIsOptInLikeSpokenReplies() {
    let suite = "ai.freefall.app.live-voice-default-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    #expect(!AppState(store: store).liveVoice)
    store.set(true, forKey: "voiceOn")
    let on = AppState(store: store)
    #expect(on.liveVoice)
    on.quietSessions = true
    #expect(!on.liveVoice)
}

/// Tests run in parallel: each passes its own store, and the global
/// `AppState.store` is neither read nor written by that state.
@MainActor
@Test func anInjectedStoreIsTheOnlyOneTheStateReadsAndWrites() {
    let suite = "ai.freefall.app.injected-store-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let marker = "injected-\(UUID().uuidString)"
    store.set(marker, forKey: "brainURL")
    let state = AppState(store: store)
    #expect(state.brainURL == marker)
    state.model = marker
    #expect(store.string(forKey: "model") == marker)
    #expect(AppState.store.string(forKey: "model") != marker)
}

@Test func demoLineDoesNotPromiseNothingLeavesTheMac() {
    #expect(OnboardingView.demoLine.hasPrefix("Demo runs on this Mac and never acts."))
    #expect(!OnboardingView.demoLine.contains("Nothing leaves"))
}

@MainActor
@Test func switchingProvidersRestoresTheChosenModelAcrossLaunches() throws {
    let suite = "ai.freefall.provider-choice.\(UUID().uuidString)"
    let store = try #require(UserDefaults(suiteName: suite))
    defer { store.removePersistentDomain(forName: suite) }
    // Only the two preferences already written by older Freefall builds.
    store.set("Local", forKey: "provider")
    store.set("fixture-vision:4b", forKey: "model")
    let state = AppState(store: store)
    state.applyBrainSettings = {}

    state.chooseModel("OpenRouter")
    #expect(state.model == BrainLaunch.provider(named: "OpenRouter").defaultModel)
    state.model = "example/fixture-vision"
    state.chooseModel("Demo")
    #expect(state.providerSpec == "fake:demo")

    let reopened = AppState(store: store)
    reopened.applyBrainSettings = {}
    reopened.chooseModel("Local")
    #expect(reopened.providerSpec == "ollama:fixture-vision:4b")
    reopened.chooseModel("OpenRouter")
    #expect(reopened.providerSpec == "openrouter:example/fixture-vision")
}

@MainActor
@Test func emptyModelChoicesUseTheSelectedProvidersDefault() throws {
    let suite = "ai.freefall.empty-model.\(UUID().uuidString)"
    let store = try #require(UserDefaults(suiteName: suite))
    defer { store.removePersistentDomain(forName: suite) }
    store.set("Local", forKey: "provider")
    let state = AppState(store: store)
    #expect(state.model == BrainLaunch.provider(named: "Local").defaultModel)
    state.applyBrainSettings = {}
    state.model = "   "
    state.chooseModel("OpenAI")
    state.chooseModel("Local")
    #expect(state.model == BrainLaunch.provider(named: "Local").defaultModel)
}

@MainActor
@Test func turningOffTheChatGPTPlanStillRestoresALegacyModelSelection() throws {
    let suite = "ai.freefall.restore-plan.\(UUID().uuidString)"
    let store = try #require(UserDefaults(suiteName: suite))
    defer { store.removePersistentDomain(forName: suite) }
    store.set(ChatGPTPlan.providerName, forKey: "provider")
    store.set("default", forKey: "model")
    store.set("Local", forKey: "providerBeforeChatGPT")
    store.set("fixture-before-plan:4b", forKey: "modelBeforeChatGPT")
    let state = AppState(store: store)

    state.setUseChatGPTPlan(false)
    #expect(state.providerSpec == "ollama:fixture-before-plan:4b")
    #expect(state.session == nil && !state.brain.running)
}
