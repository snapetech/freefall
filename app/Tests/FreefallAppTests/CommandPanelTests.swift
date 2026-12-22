import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
private final class VisibleFrameBox {
    var frame: CGRect?
    init(_ frame: CGRect?) { self.frame = frame }
}

@MainActor
private func makeCommandPanelState() throws -> (AppState, UserDefaults, String) {
    _ = NSApplication.shared
    let suite = "ai.freefall.command-panel-tests-\(UUID().uuidString)"
    let store = try #require(UserDefaults(suiteName: suite))
    store.removePersistentDomain(forName: suite)
    let state = AppState(store: store)
    state.keyIsSaved = { _ in true }
    state.chatgptSignIn = .missing
    state.status = .connected
    state.tasks = []
    state.answer = nil
    return (state, store, suite)
}

@MainActor
private func waitUntil(timeout: TimeInterval = 5, _ condition: () -> Bool) async -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if condition() { return true }
        try? await Task.sleep(for: .milliseconds(25))
    }
    return condition()
}

private func scrollView(in view: NSView?) -> NSScrollView? {
    guard let view else { return nil }
    if let scroll = view as? NSScrollView { return scroll }
    for child in view.subviews {
        if let scroll = scrollView(in: child) { return scroll }
    }
    return nil
}

private let longAnswer = (1...12).map {
    "Result line \($0): " + String(repeating: "details ", count: 8)
}.joined(separator: "\n")

private func longTask() -> TaskRecord {
    var task = TaskRecord(id: "1", title: "Long task", state: "active", started: Date(), mode: "drive")
    task.steps = (1...80).map { Step(id: String($0), line: "click", text: "Step \($0) long description", status: .done) }
    return task
}

@MainActor
@Suite(.serialized)
struct CommandPanelTests {
    /// Public #2672: a detached command panel ordered into the display cycle
    /// on a tall display, grown by a long task and answer, then moved to a
    /// shorter display aborted with SIGABRT inside NSDisplayCycle when the
    /// resize observer synchronously called `setFrame` against
    /// `NSHostingController`'s preferred content size. It now shrinks via its
    /// reactive height limit and stays inside the shorter display across cycles.
    @Test func floatingCommandPanelSurvivesDisplayChangeAndLongTaskCycles() async throws {
        let (state, store, suite) = try makeCommandPanelState()
        defer { store.removePersistentDomain(forName: suite) }
        let wide = CGRect(x: 0, y: 40, width: 1920, height: 1018)
        let short = CGRect(x: 0, y: 40, width: 1512, height: 650)
        let visible = VisibleFrameBox(wide)
        let floating = FloatingCommandPanel(
            state: state,
            initialVisibleFrame: wide,
            visibleFrameForWindow: { _ in visible.frame }
        )
        // Order the panel invisibly into the window server so AppKit's real
        // NSDisplayCycle layout pass runs (without flashing or stealing focus).
        floating.panel.alphaValue = 0
        floating.panel.orderBack(nil)
        defer {
            floating.panel.orderOut(nil)
            floating.close()
        }

        let wideMax = CommandBox.maxHeight(visibleFrame: wide)
        let shortMax = CommandBox.maxHeight(visibleFrame: short)
        #expect(shortMax < wideMax)
        // Wait for SwiftUI's initial `onGeometryChange` pass AND AppKit's
        // display cycle to resize the fullSizeContentView panel to its settled
        // idle preferred height.
        let settledIdle = await waitUntil {
            guard let scroll = scrollView(in: floating.panel.contentView),
                  let doc = scroll.documentView,
                  let host = floating.panel.contentViewController,
                  scroll.contentSize.height > 0,
                  abs(doc.frame.height - scroll.contentSize.height) <= 1 else {
                return false
            }
            return abs(floating.panel.frame.height - host.preferredContentSize.height) <= 1
        }
        #expect(settledIdle)
        let wideIdleHeight = floating.panel.frame.height

        // Grow on the tall display with a long task and multi-line answer.
        state.answer = longAnswer
        state.tasks = [longTask()]
        let grew = await waitUntil {
            let scroll = scrollView(in: floating.panel.contentView)
            return floating.limit.maximumHeight == wideMax &&
                CommandBox.fits(floating.panel.frame, in: wide) &&
                floating.panel.frame.height > wideIdleHeight &&
                (scroll?.documentView?.frame.height ?? 0) > (scroll?.contentSize.height ?? .greatestFiniteMagnitude)
        }
        #expect(grew, "panel grows and scrolls inside the wide display")

        // Move to the shorter display: limit updates and NSDisplayCycle shrinks cleanly.
        visible.frame = short
        NotificationCenter.default.post(name: NSWindow.didChangeScreenNotification, object: floating.panel)
        let followed = await waitUntil {
            let scroll = scrollView(in: floating.panel.contentView)
            return floating.limit.maximumHeight == shortMax &&
                CommandBox.fits(floating.panel.frame, in: short) &&
                floating.panel.frame.height <= short.height &&
                (scroll?.documentView?.frame.height ?? 0) > (scroll?.contentSize.height ?? .greatestFiniteMagnitude)
        }
        #expect(followed, "panel follows the shorter display without crashing")
        let scroll = try #require(scrollView(in: floating.panel.contentView))
        let document = try #require(scroll.documentView)
        #expect(document.frame.height > scroll.contentSize.height, "long content scrolls inside the shorter display")
        document.scrollToVisible(CGRect(x: 0, y: document.frame.maxY - 1, width: 1, height: 1))
        #expect(scroll.documentVisibleRect.maxY >= document.frame.maxY - 1, "the last step is reachable")

        // Clear the task: the panel returns to its compact idle height.
        state.tasks = []
        state.answer = nil
        let shrank = await waitUntil {
            CommandBox.fits(floating.panel.frame, in: short) &&
                abs(floating.panel.frame.height - wideIdleHeight) <= 1
        }
        #expect(shrank, "panel shrinks when the task ends")
        let idleHeight = floating.panel.frame.height

        // Repeated grow/shrink cycles through real NSDisplayCycle on the shorter display.
        for cycle in 0..<4 {
            state.answer = longAnswer
            state.tasks = [longTask()]
            let returned = await waitUntil {
                let scroll = scrollView(in: floating.panel.contentView)
                return floating.limit.maximumHeight == shortMax &&
                    CommandBox.fits(floating.panel.frame, in: short) &&
                    floating.panel.frame.height <= short.height &&
                    floating.panel.frame.height > idleHeight &&
                    (scroll?.documentView?.frame.height ?? 0) > (scroll?.contentSize.height ?? .greatestFiniteMagnitude)
            }
            #expect(returned, "cycle \(cycle): long task stays inside the shorter display")
            state.tasks = []
            state.answer = nil
            let compact = await waitUntil {
                CommandBox.fits(floating.panel.frame, in: short) &&
                    abs(floating.panel.frame.height - idleHeight) <= 1
            }
            #expect(compact, "cycle \(cycle): panel shrinks back inside the shorter display")
        }
        #expect(CommandBox.fits(floating.panel.frame, in: short))
    }

    @Test func emptyOrMissingVisibleFrameDoesNotCollapseOrTeleportPanel() async throws {
        let (state, store, suite) = try makeCommandPanelState()
        defer { store.removePersistentDomain(forName: suite) }
        let wide = CGRect(x: 0, y: 40, width: 1920, height: 1018)
        let visible = VisibleFrameBox(wide)
        let floating = FloatingCommandPanel(
            state: state,
            initialVisibleFrame: wide,
            visibleFrameForWindow: { _ in visible.frame }
        )
        defer { floating.close() }
        let initialLimit = floating.limit.maximumHeight
        let initialOrigin = floating.panel.frame.origin

        for missing in [nil, CGRect.zero] {
            visible.frame = missing
            floating.reconcileNow()
            #expect(floating.limit.maximumHeight == initialLimit)
            #expect(floating.panel.frame.origin == initialOrigin)
        }
    }

    @Test func closingPanelStopsItsObserversWithoutDisturbingANewPanel() async throws {
        let (state, store, suite) = try makeCommandPanelState()
        defer { store.removePersistentDomain(forName: suite) }
        let wide = CGRect(x: 0, y: 40, width: 1920, height: 1018)
        let short = CGRect(x: 0, y: 40, width: 1512, height: 650)

        var closedCount = 0
        let oldBox = VisibleFrameBox(wide)
        let old = FloatingCommandPanel(
            state: state,
            initialVisibleFrame: wide,
            visibleFrameForWindow: { _ in oldBox.frame },
            onClose: { closedCount += 1 }
        )
        let oldLimit = old.limit.maximumHeight

        let newBox = VisibleFrameBox(wide)
        let new = FloatingCommandPanel(
            state: state,
            initialVisibleFrame: wide,
            visibleFrameForWindow: { _ in newBox.frame }
        )
        defer { new.close() }

        // User-initiated close (window close button / Esc) fires willCloseNotification
        // and runs onClose + stopWatching.
        old.panel.close()
        #expect(closedCount == 1)
        oldBox.frame = short
        NotificationCenter.default.post(name: NSWindow.didChangeScreenNotification, object: old.panel)
        NotificationCenter.default.post(name: NSApplication.didChangeScreenParametersNotification, object: NSApp)
        try? await Task.sleep(for: .milliseconds(50))
        #expect(old.limit.maximumHeight == oldLimit, "a closed panel ignores screen changes")

        let shortMax = CommandBox.maxHeight(visibleFrame: short)
        newBox.frame = short
        NotificationCenter.default.post(name: NSWindow.didChangeScreenNotification, object: new.panel)
        let responded = await waitUntil { new.limit.maximumHeight == shortMax }
        #expect(responded, "the new panel's observers still work")

        new.stopWatching()
        newBox.frame = wide
        NotificationCenter.default.post(name: NSWindow.didChangeScreenNotification, object: new.panel)
        try? await Task.sleep(for: .milliseconds(50))
        #expect(new.limit.maximumHeight == shortMax, "stopWatching removes the panel's observers")
    }
}
