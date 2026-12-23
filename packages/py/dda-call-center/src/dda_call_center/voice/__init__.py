"""Bilingual saved voice-agent configuration for the DDA call center (plan task 8).

`prompts` holds all Arabic and English agent-facing copy and the untrusted-data delimiters,
`tools` the server-side tool declarations and the spec's Call API tool allowlist, and
`agent_config` the saved-agent configuration built from them. Building the configuration is pure
data: it performs no network calls and creates no Studio agent.
"""
