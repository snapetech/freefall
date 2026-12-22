import Testing
@testable import FreefallClient

@Suite struct WindowPIDTests {
    @Test func uniqueOwner() {
        #expect(Apps.uniqueOwner([-1, 0, 7, 7, 8]) { $0 == 7 } == 7)
        #expect(Apps.uniqueOwner([-1, 0]) { _ in true } == nil)
        #expect(Apps.uniqueOwner([7, 8]) { _ in true } == nil)
        #expect(Apps.uniqueOwner([7]) { _ in false } == nil)
    }
}
