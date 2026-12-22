import Foundation
import Testing
@testable import FreefallCore

@Suite struct OpenTargetHostTests {
    @Test(arguments: [
        "https://xn--bcher-kva.example.org",
        "https://xn--fa-hia.example.org/Two%20words?q=1#top",
        "http://xn--fsq092h.example.org:8080/Docs",
        "https://news.xn--caf-dma.example.org:8443/",
    ])
    func preservesASCIIDomainAndAddress(_ address: String) throws {
        let url = try OpenTarget.linkURL(address)
        #expect(url?.absoluteString == address)
    }

    @Test func rejectsUserInfoOnAnASCIIHost() throws {
        var parts = try #require(URLComponents(string: "https://xn--bcher-kva.example.org"))
        parts.user = "reader"
        let address = try #require(parts.string)
        let host = try #require(parts.rangeOfHost)
        #expect(parts.user == "reader")
        #expect(parts.encodedHost == "xn--bcher-kva.example.org")
        #expect(address[host] == "xn--bcher-kva.example.org")
        #expect(throws: OpenTarget.LinkError.invalid) { try OpenTarget.linkURL(address) }
    }

    @Test(arguments: [
        "https://b%C3%BCcher.example.org",
        "https://bücher.example.org",
        "https://xn--bcher-kva.example.org:",
        "https://xn--bcher-kva.example.org:/Docs",
        "https://xn--bcher-kva.example.org:0",
        "https://xn--bcher-kva.example.org:65536",
        "https://xn--bcher-kva.example.org/%00",
    ])
    func rejectedAddressesRemainInvalid(_ address: String) {
        #expect(throws: OpenTarget.LinkError.invalid) { try OpenTarget.linkURL(address) }
    }
}
