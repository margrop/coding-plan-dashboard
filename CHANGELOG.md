# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- Google AI quota lookups continue to the next host when a proxy or Google
  host drops the connection, instead of failing the account outright.
- Codex new-api business errors now show the provider's `message`.

### Added
- Read-only `GET /api/summary` with each visible account's headline quota and
  status for Home Assistant and other home dashboards.
- Initial public release.
- Single-page dashboard for Codex, MiniMax, Volcengine AgentPlan /
  CodingPlan, Kimi Code, LongCat, Qianwen AI and Google AI (Gemini 3.5 Flash).
- Per-account labels, reorder, lock / unlock and delete.
- Volcengine AK/SK authentication via HMAC-SHA256 V4 (no curl required).
- Codex NewAPI endpoint support that auto-skips the matching official request.
- Import-redacted curl through a Python HTTPS re-issuer (no shell).
- Docker Compose + Portainer Stack deployment recipes.
- GitHub Actions CI covering `node --test` and `unittest discover`.
