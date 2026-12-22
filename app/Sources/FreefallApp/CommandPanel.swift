import AppKit
import Combine
import FreefallCore
import SwiftUI

/// The tallest the floating command box may be on the screen it is on,
/// updated as the panel moves to another display or screen bounds change.
final class CommandBoxHeightLimit: ObservableObject {
    @Published var maximumHeight: CGFloat?

    init(maximumHeight: CGFloat? = nil) {
        self.maximumHeight = maximumHeight
    }
}

/// The floating command box's content: `PopoverView` bounded by a reactive `limit`.
struct FloatingCommandView: View {
    let state: AppState
    @ObservedObject var limit: CommandBoxHeightLimit
    var openSettings: () -> Void = {}
    var openHistory: () -> Void = {}

    var body: some View {
        PopoverView(state: state, openSettings: openSettings, openHistory: openHistory,
                    maximumHeight: limit.maximumHeight)
            .background(P.surface)
    }
}

/// The command box as a floating panel. Its screen and content can change
/// while it is open (long tasks growing, moving to a shorter display), so
/// `limit.maximumHeight` follows the current display's visible frame and
/// origin clamping runs asynchronously outside AppKit's display cycle.
/// Calling `setFrame` synchronously inside `didResizeNotification` with a
/// shorter height fought `NSHostingController`'s `.preferredContentSize`
/// constraints inside `NSDisplayCycle` and aborted on macOS 26 (#2672).
@MainActor
final class FloatingCommandPanel {
    let panel: NSPanel
    let limit: CommandBoxHeightLimit
    private let visibleFrameForWindow: (NSWindow) -> CGRect?
    private let onClose: (() -> Void)?
    private var observers: [NSObjectProtocol] = []
    private var reconcilePending = false

    convenience init(state: AppState, screen: NSScreen,
                     openSettings: @escaping () -> Void = {},
                     openHistory: @escaping () -> Void = {},
                     onClose: (() -> Void)? = nil) {
        self.init(
            state: state,
            initialVisibleFrame: screen.visibleFrame,
            visibleFrameForWindow: { [weak screen] window in
                (window.screen ?? screen ?? NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
            },
            openSettings: openSettings,
            openHistory: openHistory,
            onClose: onClose
        )
    }

    init(state: AppState,
         initialVisibleFrame: CGRect,
         visibleFrameForWindow: @escaping (NSWindow) -> CGRect?,
         openSettings: @escaping () -> Void = {},
         openHistory: @escaping () -> Void = {},
         onClose: (() -> Void)? = nil) {
        let limit = CommandBoxHeightLimit(maximumHeight: CommandBox.maxHeight(visibleFrame: initialVisibleFrame))
        self.limit = limit
        self.visibleFrameForWindow = visibleFrameForWindow
        self.onClose = onClose

        let host = NSHostingController(rootView: FloatingCommandView(
            state: state, limit: limit, openSettings: openSettings, openHistory: openHistory))
        host.sizingOptions = [.preferredContentSize]
        host.view.setFrameSize(host.preferredContentSize)  // placed from its real size, as the popover
        let panel = NSPanel(contentViewController: host)
        panel.styleMask = [.titled, .closable, .fullSizeContentView]
        panel.title = "Freefall"
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        panel.setAccessibilityLabel("Freefall command box")
        panel.setFrameOrigin(CommandBox.floatingOrigin(size: panel.frame.size, visibleFrame: initialVisibleFrame))
        self.panel = panel
        startWatching()
    }

    deinit {
        observers.forEach(NotificationCenter.default.removeObserver)
    }

    func close() {
        stopWatching()
        panel.close()
    }

    func stopWatching() {
        reconcilePending = false
        guard !observers.isEmpty else { return }
        observers.forEach(NotificationCenter.default.removeObserver)
        observers = []
    }

    private func startWatching() {
        let center = NotificationCenter.default
        let schedule: @Sendable (Notification) -> Void = { [weak self] _ in
            MainActor.assumeIsolated { self?.scheduleReconcile() }
        }
        let handleClose: @Sendable (Notification) -> Void = { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.stopWatching()
                self.onClose?()
            }
        }
        // Observe resize, screen change, and display-parameter changes (not
        // `didMoveNotification`, so dragging across displays never snaps back).
        observers = [
            center.addObserver(forName: NSWindow.didResizeNotification, object: panel, queue: .main, using: schedule),
            center.addObserver(forName: NSWindow.didChangeScreenNotification, object: panel, queue: .main, using: schedule),
            center.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: NSApp, queue: .main, using: schedule),
            center.addObserver(forName: NSWindow.willCloseNotification, object: panel, queue: .main, using: handleClose),
        ]
    }

    /// Coalesces notification storms and leaves `NSDisplayCycle` before
    /// updating the height limit or window origin.
    private func scheduleReconcile() {
        guard !observers.isEmpty, !reconcilePending else { return }
        reconcilePending = true
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.reconcilePending = false
                guard !self.observers.isEmpty else { return }
                self.reconcileNow()
            }
        }
    }

    /// Updates SwiftUI's height limit so `NSHostingController` shrinks the
    /// panel itself, then clamps origin only once the height fits.
    func reconcileNow() {
        guard let visible = visibleFrameForWindow(panel), !visible.isEmpty else { return }
        let targetMax = CommandBox.maxHeight(visibleFrame: visible)
        let changedLimit = limit.maximumHeight != targetMax
        if changedLimit {
            limit.maximumHeight = targetMax
        }
        if panel.frame.height <= visible.height {
            let inside = CommandBox.clamped(panel.frame, to: visible)
            if inside.origin != panel.frame.origin {
                panel.setFrameOrigin(inside.origin)
            }
        } else if !changedLimit {
            // Even at the updated limit the panel is taller than a tiny screen:
            // keep its top edge (ask field) in view without fighting height.
            let x = min(max(panel.frame.minX, visible.minX), visible.maxX - min(panel.frame.width, visible.width))
            let origin = CGPoint(x: x, y: visible.maxY - panel.frame.height)
            if origin != panel.frame.origin {
                panel.setFrameOrigin(origin)
            }
        }
    }
}
