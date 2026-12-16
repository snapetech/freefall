import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

/// The Settings and History windows as `AppWindows.make` builds them (the real
/// chrome: full-size content under a transparent title bar), laid out off
/// screen, to measure where their content can scroll.
///
/// Laying out real windows keeps the main thread busy for seconds, which
/// starves the timing tests that run alongside, so this suite runs on its own:
///   FREEFALL_UI_LAYOUT=1 scripts/test.sh --filter SettingsChromeTests
@MainActor
@Suite(.serialized, .enabled(if: ProcessInfo.processInfo.environment["FREEFALL_UI_LAYOUT"] != nil,
                             "lays out real windows; run alone with FREEFALL_UI_LAYOUT=1"))
struct SettingsChromeTests {
    /// A throwaway state: own settings suite, no memory file, no real Keychain.
    static func state(_ suite: String) throws -> AppState {
        _ = NSApplication.shared
        let store = try #require(UserDefaults(suiteName: suite))
        store.removePersistentDomain(forName: suite)
        let memory = MemoryStore(directory: FileManager.default.temporaryDirectory.appendingPathComponent(suite))
        let s = AppState(store: store, memory: memory)
        s.keyIsSaved = { _ in false }
        s.chatgptSignIn = .missing
        s.status = .connected
        var t = TaskRecord(id: "1", title: "Search for Jev", state: "done", started: Date().addingTimeInterval(-60),
                           ended: Date(), mode: "background")
        t.steps = (1...40).map { Step(id: String($0), line: "click 10 10", text: "Step \($0)", status: .done) }
        s.tasks = [t]
        return s
    }

    static func allViews(_ v: NSView) -> [NSView] { [v] + v.subviews.flatMap(allViews) }

    /// The detail column's scroll views (the sidebar's are narrower).
    static func detailScrollViews(_ w: NSWindow) -> [NSScrollView] {
        guard let root = w.contentView else { return [] }
        return allViews(root).compactMap { $0 as? NSScrollView }.filter { $0.convert($0.bounds, to: nil).width > 400 }
    }

    /// The window built for `name` (Settings opened on `pane`), ordered in far
    /// off screen so SwiftUI lays it out; never on a display.
    static func window(_ name: String, pane: SettingsView.Pane = .general, state: AppState) async throws -> NSWindow {
        let w = AppWindows.make(name, state: state)
        if name == "settings" {
            w.contentViewController = NSHostingController(rootView: SettingsView(state: state, pane: pane))
        }
        w.isReleasedWhenClosed = false
        w.setFrameOrigin(NSPoint(x: -20000, y: -20000))
        w.orderFrontRegardless()
        for _ in 0..<100 {
            w.contentView?.layoutSubtreeIfNeeded()
            if !detailScrollViews(w).isEmpty { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try await Task.sleep(for: .milliseconds(50))  // the column's own layout pass
        w.contentView?.layoutSubtreeIfNeeded()
        return w
    }

    /// How far a scroll view reaches above the content layout rect (under the
    /// title bar), and the top inset it keeps its first row below, in points.
    static func reach(_ sv: NSScrollView, in w: NSWindow) -> (above: CGFloat, inset: CGFloat) {
        (sv.convert(sv.bounds, to: nil).maxY - w.contentLayoutRect.maxY, sv.contentInsets.top)
    }

    /// Regression (Settings > Voice and Models): rows scrolled up ran under the
    /// transparent title bar and drew over the pane heading. Every pane's form
    /// now scrolls in a frame that ends below the heading, so nothing reaches
    /// the heading or the title bar.
    @Test func settingsRowsStayBelowTheHeadingAndTitleBar() async throws {
        let state = try Self.state("ai.freefall.settings-chrome-tests")
        let keychain = KeychainStore.service
        KeychainStore.service = "ai.freefall.test.\(UUID().uuidString)"  // the Models pane asks for saved keys
        defer { KeychainStore.service = keychain }
        for pane in SettingsView.Pane.allCases {
            let w = try await Self.window("settings", pane: pane, state: state)
            defer { w.close() }
            let scrolls = Self.detailScrollViews(w)
            #expect(!scrolls.isEmpty, "\(pane.rawValue): no form")
            for sv in scrolls {
                let r = Self.reach(sv, in: w)
                // The heading (T.title, 14 pt above it) sits between the title bar and the form.
                #expect(r.above <= -28, "\(pane.rawValue): the form reaches \(r.above) pt above the layout rect")
                #expect(r.inset == 0, "\(pane.rawValue): rows start \(r.inset) pt under something")
            }
        }
    }

    /// History comes from the same window code: its detail stops at the title bar.
    @Test func historyRowsStayBelowTheTitleBar() async throws {
        let state = try Self.state("ai.freefall.history-chrome-tests")
        let w = try await Self.window("history", state: state)
        defer { w.close() }
        let scrolls = Self.detailScrollViews(w)
        #expect(!scrolls.isEmpty)
        for sv in scrolls {
            let r = Self.reach(sv, in: w)
            #expect(r.above <= 0 && r.inset == 0, "History reaches \(r.above) pt above the layout rect, inset \(r.inset)")
        }
    }

    /// Settings and History keep their quiet chrome; onboarding is untouched.
    @Test func windowChromeIsUnchanged() throws {
        let state = try Self.state("ai.freefall.window-chrome-tests")
        for name in ["onboarding", "settings", "history"] {
            let w = AppWindows.make(name, state: state)
            #expect(w.styleMask.contains(.fullSizeContentView), "\(name)")
            #expect(w.titlebarAppearsTransparent, "\(name)")
            #expect(w.titleVisibility == .hidden, "\(name)")
            w.close()
        }
    }
}
