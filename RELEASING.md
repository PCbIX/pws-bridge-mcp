# Releasing pws-bridge-mcp

## Version syntax

`<PWS major>.<PWS minor>.<PWS patch>-r<NN>`

- `NN` is a two-digit bridge revision from `01` through `99` for the same PWS base version.
- Current release: **4.3.0-r02** for Anycubic Photon Workshop 4.3.0.
- When the supported PWS version changes, use the new PWS version as the base and restart its revision series at `r01` (for example `4.3.1-r01`).
- Do not reuse or move a published tag/release; publish a new `rNN` instead.

## Files kept in sync

1. `VERSION` — single human-readable release version, e.g. `4.3.0-r07`.
2. `mcp-servers/pws-bridge-mcp/version.py` — `__version__`, `PWS_VERSION`, `REVISION`; the MCP server reports `bridge_version` in every `pws_state`.
3. `CHANGELOG.md` — add a short release section at the top.
4. `mcp-servers/pws-bridge-mcp/CHANGELOG.md` — detailed engineering history for the release.

## Release checklist

From the repository root (`main`, clean working tree):

```powershell
# 1. Bump VERSION and version.py, add a concise CHANGELOG.md section.
git diff
git add VERSION CHANGELOG.md RELEASING.md README.md mcp-servers/pws-bridge-mcp/version.py mcp-servers/pws-bridge-mcp/server.py
git commit -m "Release 4.3.0-rNN"

# 2. Annotated tag uses the same version string (no leading v).
git tag -a 4.3.0-rNN -m "pws-bridge-mcp 4.3.0-rNN"
git push origin main
git push origin 4.3.0-rNN

# 3. GitHub Release with concise notes.
gh release create 4.3.0-rNN --verify-tag --title "4.3.0-rNN" --latest --notes-file .\release-notes.md
```

Keep `release-notes.md` short: a summary plus Added / Fixed / Verification bullets (the top section of `CHANGELOG.md` can be used). Attach source archives automatically; binary assets are optional.

## Release commands (example: first release)

```powershell
git tag -a 4.3.0-r01 -m "pws-bridge-mcp 4.3.0-r01"
git push origin 4.3.0-r01
gh release create 4.3.0-r01 --verify-tag --title "4.3.0-r01" --latest --notes-file .\release-notes.md
```
