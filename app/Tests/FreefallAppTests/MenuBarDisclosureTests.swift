import FreefallCore
import Testing
@testable import FreefallApp

@MainActor @Test func aMenuRefreshUsesOneRecipientListAndTheNextReadsAgain() {
    let state = onboardingState()
    state.status = .connected
    state.captureMode = .screen
    state.label = .thinking
    var requests: [Bool] = []
    func recipients(_ live: Bool) -> [String] {
        requests.append(live)
        return requests.count == 1 ? ["DeepSeek"] : ["OpenAI"]
    }

    let first = state.menuBarText(recipients: recipients)
    #expect(requests == [false])
    #expect(first.title.contains("DeepSeek") && first.detail.contains("DeepSeek"))
    state.live = true
    let next = state.menuBarText(recipients: recipients)
    #expect(requests == [false, true])
    #expect(next.title.contains("OpenAI") && next.detail.contains("OpenAI"))
    #expect(!next.title.contains("DeepSeek") && !next.detail.contains("DeepSeek"))
}
