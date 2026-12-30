<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-logo-light.png">
    <img src="assets/freefall-logo-light.png" alt="Freefall" width="320">
  </picture>
</h1>

Control desktop applications by voice or from a terminal. Freefall can use the screen as context and perform actions in the active app.

> The Mac app targets macOS 14 or later. Windows and Linux are previews. Review [permissions and data sharing](guides/install-and-run.md#what-leaves-your-computer) before granting screen access.

[Install](guides/install-and-run.md#install) · [Features](guides/voice-and-desktop-controls.md#features) · [Safety](guides/install-and-run.md#safety) · [FAQ](guides/install-and-run.md#faq) · [Roadmap](guides/performance-and-project-history.md#roadmap) · [All guides](guides/README.md)

![Freefall following a spoken instruction on the desktop](assets/freefall-hook-talk-small.gif)

## Try a voice command

Open a blank document and ask Freefall to type a short sentence. Watch which window receives the text. Then try a reversible action such as scrolling a page. Review the [command grammar](guides/voice-and-desktop-controls.md#command-grammar) before giving longer instructions.

| Task | Where to start |
| --- | --- |
| Choose local or remote inference | [Model setup](guides/command-line-and-integrations.md#use-any-model) and [data flow](guides/install-and-run.md#what-leaves-your-computer) |
| Work in the Mac app | [Menu controls and voice options](guides/voice-and-desktop-controls.md#the-macos-app) |
| Use the terminal | [CLI](guides/command-line-and-integrations.md#command-line) and [local task search](guides/command-line-and-integrations.md#search-local-cli-tasks) |
| Connect another agent | [MCP integration](guides/command-line-and-integrations.md#use-it-from-other-agents-mcp) |
| Try continuous interaction | [Live mode preview](guides/voice-and-desktop-controls.md#live-mode-preview) |

## Permissions and privacy

The selected model and voice configuration determine what leaves the machine. Close sensitive windows before trying screen-based tasks. Check microphone and accessibility permissions one at a time, then try the [FAQ](guides/install-and-run.md#faq) if the app can hear you but cannot act.

## Project status

This is a fork of [Freefall](https://github.com/walidboulanouar/freefall). The linked downloads, measurements and roadmap describe the upstream project. See [latency measurements](guides/performance-and-project-history.md#why-it-feels-fast) for the test setup and [contributing](guides/performance-and-project-history.md#contributing) for development instructions.

## Guides

<a id="faq"></a><a id="how-it-works"></a><a id="install"></a><a id="install-with-an-ai-agent"></a><a id="intel-mac"></a><a id="safety"></a><a id="what-leaves-your-computer"></a>

**[Install and run](guides/install-and-run.md)**

<a id="command-grammar"></a><a id="features"></a><a id="live-mode-preview"></a><a id="the-macos-app"></a>

**[Voice and desktop controls](guides/voice-and-desktop-controls.md)**

<a id="command-line"></a><a id="search-local-cli-tasks"></a><a id="use-any-model"></a><a id="use-it-from-other-agents-mcp"></a><a id="voice-that-stays-on-your-mac"></a>

**[Command line and integrations](guides/command-line-and-integrations.md)**

<a id="contributing"></a><a id="freefall-compared"></a><a id="latency"></a><a id="license"></a><a id="roadmap"></a><a id="why-it-feels-fast"></a>

**[Performance and project history](guides/performance-and-project-history.md)**

[Report a security issue](SECURITY.md) · [Contribute](CONTRIBUTING.md) · [License](LICENSE) · [Issues](https://github.com/snapetech/freefall/issues)
