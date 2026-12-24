# Pi extension GUI and pi-web: source research

Companion to [conversation 1958 stream investigation](conversation-1958-stream-ui.md). Source inspection only; no runtime or browser verification.

## Source roots and version caveat

- **PI:** `/Users/jeffrey.melloy/.local/share/mise/installs/pi/1.10.0`
- **WEB:** `/Users/jeffrey.melloy/pi-web`

Paths below are relative to these local checkouts; line references describe the inspected versions. Installed Pi docs are 1.10.0, while pi-web pins Pi packages at 1.11.0 (`WEB/package.json:53–62`). Do not assume complete implementation compatibility.

The delegated investigation read the relevant Pi extension, RPC, SDK, TUI, JSON, message-type, CLI-integration and security docs in full, plus pi-web's session, transcript, subagent and web-plugin guidance, then traced their implementation paths.

## Conclusions

1. **Stock Pi RPC does not send terminal renderers to a GUI.** It supports keyed text widgets, dialogs, notifications and status. Custom components need more than RPC.
2. **Pi-web embeds the SDK and supplies its own UI host.** It can execute some terminal component factories server-side and ship ANSI lines to the browser. This is not a universal browser rendering bridge.
3. **Pi-web also has an explicit browser-plugin convention.** Extensions opt in; it is not automatic conversion of a terminal extension to web UI.
4. **Its native subagent schema differs from our production widget schema.** Repository-wide exact text searches found no `PI_SUBAGENT_ASYNC_JSON:` or `pi-subagents.async-status-snapshot` adapter in pi-web.
5. For our Python worker and Vue host, structured data plus host-owned renderers is the smallest useful first step. Migrating the execution host to SDK just to improve bash/subagent display is not necessary.

## What Pi provides

Tool execution receives call ID, parameters, signal, progress callback and context; results carry `content` and `details`. Tool partial results are tool-defined, not universally append-only. Terminal `renderCall`/`renderResult` return TUI Components; their output is `render(width): string[]`, not DOM or Vue nodes.

Sources: `PI/docs/extensions.md:2210–2331,2552–2686`; `PI/docs/tui.md:20–65`; `PI/docs/json.md:69–126`.

RPC supports correlated select/confirm/input/editor responses, notifications/status/title/editor-text and string-array widgets. It does not support `custom()`, component widget factories, custom headers/footers/editors, terminal input or a generic web-card/module transport. The documented references do not expose generic `pi.events` forwarding over RPC.

Sources: `PI/docs/rpc-extension-ui.md:1–27,119–139`; `PI/docs/rpc-commands.md` (full command reference inspected).

## What pi-web actually implements

### Stateful streaming

- Projects SDK events into a browser-specific contract, preserving extension details while dropping irrelevant cumulative message snapshots/provider signatures. It deliberately does not forward raw `structuredContent` indiscriminately. (`WEB/lib/agent-event-wire.ts:121–162,211–273`)
- Coalesces full tool snapshots per call over **150 ms**; queued progress is discarded before tool-end. Reconstructible progress may be dropped under pressure while boundary events remain. Append-only chunks must be accumulated before latest-wins coalescing. (`WEB/lib/agent-event-stream.ts:26–78,244–310`)
- Optional output compression uses `{start,end,append}` and tracks only output successfully enqueued, avoiding drift after dropped updates. (`WEB/lib/tool-output-delta.ts:12–107`; `WEB/lib/agent-event-stream.ts:282–289`)
- Replays starts/latest updates/early completed results on reconnect, retiring temporary completion state when the canonical result arrives. (`WEB/lib/agent-session-wrapper.ts:856–889`)

These are useful patterns, not a reason to copy its SSE transport or compression immediately. First fix presentation using our existing correlated events.

### Terminal component compatibility

Despite the filename `rpc-manager`, pi-web creates SDK services and a per-session event bus before loading extensions. Its wrapper binds extensions with its own UI context and mode `tui`.

Sources: `WEB/lib/rpc-manager.ts:905–916`; `WEB/lib/agent-session-wrapper.ts:332,1148–1175`.

- Widget factories render server-side to string arrays, which become widget-line events. (`WEB/lib/extension-ui-host.ts:444–485`)
- Custom-screen factories receive a headless TUI, theme, keybindings and completion callback; incoming keys call component `handleInput`. (`WEB/lib/extension-ui-host.ts:714–845`)
- Header/footer have special slots; other methods remain no-ops. The headless terminal drops raw writes and throws for terminal stop/start handover. (`WEB/lib/extension-ui-host.ts:949–1037`; `WEB/lib/custom-ui-terminal.ts:1–71`)
- Generic browser widgets render ANSI/text lines in expandable panels. (`WEB/components/ExtensionWidgets.tsx:119–205`)

This provides partial compatibility for line-oriented UI, not full terminal focus/mouse/images/subprocess behavior. It does not imply execution of arbitrary tool `renderCall`/`renderResult`: the inspected host/wrapper have no such path, ordinary transcript tools use native cards, and the maintainer guidance says custom TUI message renderers are not run. (`WEB/docs/agents/chat-transcript.md:111–115`; `WEB/components/MessageView.tsx:1250–1359`)

### Subagent cards

Pi-web's native discriminator is:

```text
SubagentToolDetails { kind: "pi-web-subagent", sessionId, profile,
  description, status, runInBackground, createdAt, completedAt?, ... }
```

Its tools publish these details and its runtime manages real child SDK sessions. The native card recognizes that discriminator and can open the child chat.

Sources: `WEB/lib/subagent-extension.ts:119–143,193–209,349–441`; `WEB/lib/subagent-runtime.ts:602–615,628–768`; `WEB/components/MessageView.tsx:1251,1323–1331`.

Our captured `pi-subagents.async-status-snapshot` version 1 is a different extension-specific protocol. It needs its own bounded adapter; its run IDs do not automatically identify Pioneer task records or pi-web child sessions. Pi's shipped subagent example also has its own single/parallel/chain details, not a universal subagent UI standard. (`PI/examples/extensions/subagent/README.md:1–13,95–137,171–180`)

### Optional browser modules

Pi-web defines public event-bus conventions `pi-web/v1/tool-card {tool,entry}` and `pi-web/v1/claim-ui`. Tool/command ownership resolves the module source; a synchronous claim associates a custom UI with a pending request.

Sources: `WEB/lib/web-plugins.ts:11–53,93–122`; `WEB/lib/extension-ui-host.ts:634–711,793–801`.

It limits lexical/real paths to the extension root, restricts source suffixes and caps source size. Browser modules execute inside `sandbox="allow-scripts"` frames without `allow-same-origin`, with a restrictive CSP; messages are tied to the frame window and pending request, and a readiness timeout falls back to terminal presentation.

Sources: `WEB/lib/web-plugins.ts:128–194,222–253`; `WEB/components/WebCardFrame.tsx:23–36,130–164,184–201`; `WEB/lib/web-card-shell.ts:30–35,68–120,172–198`.

**This is executable extension-authored JS/TS, not declarative widgets.** Source inspection is not a sandbox audit. Data passed as props is disclosed to the module, and the underlying extension already has host permissions. Do not adopt this as an incidental display feature.

## Recommended Pioneer Square boundary

Keep the existing RPC architecture. Preserve full tool result `content` and `details`, along with IDs and existing compatible text fields. Select trusted native renderers by known tool or versioned payload kind; unknown tools/widgets fall back to bounded sanitized text/JSON.

Start with the observed async-subagent snapshot and existing built-in command/file views. A future declarative extension contract can allow a small set of host-owned status/progress/child-summary components, but that is a proposed contract, not established Pi support. Validate shape, version, size, nesting and counts. Treat labels/output as untrusted text. No extension-provided HTML/JavaScript execution, arbitrary imports, URLs or RPC method authority.

Use existing RPC dialogs for interaction first. Any later actions must be bound to the authenticated guild/task/session and a currently open request, with validated responses, timeout/cancellation and one-shot semantics. A renderer must not itself grant execution authority.

## Separate catalog correction noticed during research

The installed RPC docs do expose `get_available_models` (`PI/docs/rpc-commands.md:270–289`). It is not named `list_models`. The repository guidance's broader claim that no RPC equivalent exists therefore needs a separately verified correction; no guidance or model-selection behavior was changed in this investigation.

## Limits

Read-only source research, no builds, browser tests or security probes. Pi-web's version difference, partial terminal compatibility and extension-specific production payload semantics remain integration risks. The companion report supplies production observations; this report does not establish a universal extension schema.
