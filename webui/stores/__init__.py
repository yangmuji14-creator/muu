"""WebUI backend stores and shared helpers.

Domain-specific storage and helper modules extracted from ``webui/routes/``:
- ``common``          cross-cutting paths, constants, display helpers, T13 migration
- ``state_scope``     conversation identity and scope resolution
- ``settings_store``  settings.json persistence, secret migration, live hot-reload
- ``moments_store``   local JSON storage for moments
- ``mcp_config``      MCP server config persistence and built-in seeding
- ``tts_store``       TTS cache directory and HTTP Range audio streaming
- ``wechat_accounts`` multi-account WeChat config, credentials, and autostart
"""
