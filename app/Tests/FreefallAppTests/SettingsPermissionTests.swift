import AppKit
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Test func privacyPaneRefreshesScreenAndAccessibilityWhenFreefallBecomesActive() async {
    let permissions = PermissionsModel()
    let screen = permissions.screen
    let accessibility = permissions.accessibility
    let view = SettingsView(state: onboardingState(), pane: .privacy, permissions: permissions)
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 700, height: 520),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    window.contentView = NSHostingView(rootView: view)
    window.contentView?.layoutSubtreeIfNeeded()
    await Task.yield()

    // Simulate rows left over from the previous visit. Read access only:
    // this test never opens System Settings or changes a macOS grant.
    permissions.screen = !screen
    permissions.accessibility = !accessibility
    NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: NSApp)
    await Task.yield()
    #expect(permissions.screen == screen)
    #expect(permissions.accessibility == accessibility)
}
