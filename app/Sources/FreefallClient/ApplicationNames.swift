import AppKit
import Foundation
import FreefallCore

/// Exact names published by the application, including those for locales
/// other than the current user's. No substring or frontmost-app fallback.
enum ApplicationNames {
    /// The same name priority as Apps.find, but open must identify one bundle.
    /// Several processes from one app are fine. A tie between different apps
    /// must not resolve by enumeration order or fall through to a weaker match.
    protocol Running {
        var bundleIdentifier: String? { get }
        var localizedName: String? { get }
        var executableURL: URL? { get }
        var bundleURL: URL? { get }
    }

    static func running<App: Running>(_ name: String, in apps: [App],
                                      otherwise installed: () -> OpenTarget?) -> OpenTarget? {
        let q = name.lowercased()
        // A lone process without a bundle cannot decide this level. A tie still stops the search.
        func keepLooking(_ hits: [App]) -> Bool {
            hits.count <= 1 && hits.first?.bundleURL == nil
        }
        var hits = apps.filter { $0.bundleIdentifier?.lowercased() == q }
        if keepLooking(hits) { hits = apps.filter { $0.localizedName?.lowercased() == q } }
        if keepLooking(hits) { hits = apps.filter { $0.executableURL?.lastPathComponent.lowercased() == q } }
        guard let first = hits.first else { return installed() }
        let path = first.bundleURL?.path
        guard hits.dropFirst().allSatisfy({ $0.bundleURL?.path == path }) else { return nil }
        guard let path else { return hits.count == 1 ? installed() : nil }
        return .app(path: path)
    }

    /// How a name matched a bundle. `identity`: its filename, bundle
    /// identifier, or a name in its own Info.plist. `localized`: only a
    /// translated name from one of its InfoPlist.strings.
    enum Match: Equatable { case identity, localized }

    static func match(_ query: String, url: URL) -> Match? {
        func equal(_ candidate: String?) -> Bool {
            candidate?.caseInsensitiveCompare(query) == .orderedSame
        }
        if equal(url.lastPathComponent) || equal(url.deletingPathExtension().lastPathComponent) { return .identity }
        guard let bundle = Bundle(url: url) else { return nil }
        if equal(bundle.bundleIdentifier) { return .identity }
        let keys = ["CFBundleDisplayName", "CFBundleName"]
        if keys.contains(where: { equal(bundle.infoDictionary?[$0] as? String) }) { return .identity }
        for key in keys {
            for tag in bundle.localizations {
                let value: String?
                if #available(macOS 15.4, *), tag != "Base" {
                    value = bundle.localizedString(forKey: key, value: nil, table: "InfoPlist",
                                                   localizations: [Locale.Language(identifier: tag)])
                } else {
                    value = bundle.url(forResource: tag, withExtension: "lproj")
                        .flatMap { Bundle(url: $0) }?.localizedString(forKey: key, value: nil, table: "InfoPlist")
                }
                if value != key, equal(value) { return .localized }
            }
        }
        return nil
    }

    static func matches(_ query: String, url: URL) -> Bool { match(query, url: url) != nil }

    /// Fallback when the ordinary filename and running-app lookups miss.
    /// A localized name never wins over another app's identity: when any
    /// bundle matches by filename, bundle identifier or Info.plist name, only
    /// those count. Two matches at the deciding level resolve to nothing.
    static func installed(_ name: String, directories: [String] = OpenTarget.appDirectories(
        home: FileManager.default.homeDirectoryForCurrentUser.path
    )) -> OpenTarget? {
        let fm = FileManager.default
        let query = name.trimmingCharacters(in: .whitespaces)
        guard !query.isEmpty, !query.contains("/"), !query.hasPrefix("~") else { return nil }
        var identity: [URL] = [], localized: [URL] = []
        for dir in directories {
            let urls = (try? fm.contentsOfDirectory(at: URL(fileURLWithPath: dir), includingPropertiesForKeys: nil)) ?? []
            for url in urls where url.pathExtension.lowercased() == "app" {
                switch match(query, url: url) {
                case .identity?: identity.append(url)
                case .localized?: localized.append(url)
                case nil: break
                }
            }
        }
        let hits = identity.isEmpty ? localized : identity
        guard hits.count == 1, let url = hits.first else { return nil }
        return .app(path: url.path)
    }
}

extension NSRunningApplication: ApplicationNames.Running {}
