# ORVEX per-bot runtime

Render creates one Web Service per bot from this directory. Do not point the public ORVEX API service at this directory; the API uses `backend/`.

The runner:

1. Downloads one ZIP through a bot-scoped HMAC-authenticated endpoint.
2. Rejects unsafe ZIP paths, symlinks, `.env` files, duplicate paths, oversized archives, and missing root entrypoints.
3. Creates a dedicated Python virtual environment for this bot.
4. Installs `requirements.txt` into that virtual environment with a reduced build environment.
5. Runs only this bot's entrypoint with the bot's own environment variables.
6. Exposes `/health` for service liveness and `/health/bot` for monitoring the actual bot process.

The runtime is designed for private testing. A provider-managed service boundary is not equivalent to a hardened hostile-code sandbox. Do not expose public signups or accept untrusted projects until network egress restrictions, stronger isolation, abuse controls, resource monitoring, and recovery procedures are implemented.
