# Changelog

Versions follow the supported Photon Workshop release plus a two-digit bridge
revision: `<PWS version>-r<NN>` (`r01`…`r99`). The first public release is
`4.3.0-r01` for Anycubic Photon Workshop 4.3.0.

## 4.3.0-r01 — 2027-01-02

First public release of the in-process Photon Workshop MCP bridge for PWS 4.3.0 (Qt 6.10.2, x64). **37 MCP tools** are registered.

### Added

- Native in-process `pws_probe.dll` and `pws-bridge-mcp`; no UI mouse clicks or desktop screenshots.
- Parametric scene tools: models, geometry, open/clear/delete/select, layout, rotate, scale, mirror, orient, repair, supports and Hollow.
- Parametric Punch through native preview/perforate with QML/PerforationParas readback and render-pump.
- Native history tools: `pw_history`, `pw_undo`, `pw_redo` using `QUndoStack::index()/count()`.
- Slicing helpers, native save dialog and read-only UVtools validation.
- Reproducible integrity-fix script for Low-integrity workspaces: `tools/pws-probe/fix-pws-bridge-integrity.ps1`.

### Fixed and optimized

- Punch no longer crashes PWS on BCC walls; bool return/gate handling and degenerate-triangle validation corrected.
- Punch latency reduced from ~74–84 s to 3.1 s on a test solid and 4.0 s on the full hollow Back.
- Persistent probe pipe and NumPy geometry/validation; read-only tools now complete in ~0.3–0.5 s.
- All MCP tools share the same `operation_guard → _request_batch` lock order.
- `pw_slice` selects **No, Direct Slicing**; it never auto-generates supports. Use `pw_support` explicitly.
- Hollow waits for a real completion event; layout progress polling and state snapshots were tightened.
- Cloud login fixed: pws-bridge MCP and its PWS child must run at Medium integrity; PWS is launched with its installation directory as `cwd`.

### Verification

- Real Back and Cover models were hollowed, punched, ray-checked, sliced and checked with UVtools.
- Independent read-only audits passed for the performance/lock-ordering work, the undo/redo tools and the cloud-login fix.

Detailed development history is in [`mcp-servers/pws-bridge-mcp/CHANGELOG.md`](mcp-servers/pws-bridge-mcp/CHANGELOG.md).
