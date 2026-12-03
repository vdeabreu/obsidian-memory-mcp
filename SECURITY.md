# Security policy

This server gives an AI assistant read access to an Obsidian vault and write access to a folder of
it, so security reports are welcome and taken seriously.

## Reporting a vulnerability

Please **don't open a public issue**. Use GitHub's private reporting instead: the repository's
**Security** tab → **Report a vulnerability**.

Include what an attacker can do, the steps to reproduce, and the version or commit. You should get
a first answer within a week.

## In scope

- Reading a note outside the readable scope (hidden files, `EXCLUDE`d paths, outside the vault,
  outside the memory folder with `READ_SCOPE=memory`).
- Writing, moving or deleting anything outside the memory folder, or losing a note's previous
  version.
- Bypassing the OAuth login, the lockout, the redirect URI allow-list, the token checks or the
  `/mcp` IP filter.
- Leaking the token, the password hash or OAuth tokens.
- A note or request that crashes, hangs or exhausts the server.

## Out of scope

- Vulnerabilities in Obsidian, the MCP SDK or the MCP clients themselves (report them to their
  maintainers).
- A model following instructions written in a note when the user approved the resulting action.
- A secret the detection patterns don't recognise: they are an extra safeguard, not a guarantee.
