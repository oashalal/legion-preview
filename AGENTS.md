# Project context and working rules

## Purpose

This project provides local, unauthenticated access to a browser-game interface whose original beta site is available only to a limited audience. The original site changes frequently while it is under development.

The beta site's original API endpoints are inaccessible to this project and return HTTP 403. Its static resources—including JavaScript, CSS, images such as WebP, fonts, and other frontend assets—are accessible. The preview therefore proxies current static resources from the original site and implements local API responses based on behavior and data contracts observed in the downloaded client code. The goal is to reproduce the original site as closely as possible while allowing the interface to be opened without original-site authentication.

## Development rules

- Do not bind implementation to names, hashes, filenames, internal module names, or versions of the original site's source files. Those details can change at any time. Infer behavior from the client code and keep the proxy adaptable to updated assets.
- Do not add or recreate frontend/game-site code locally. The original site's HTML and static resources should remain the source of the interface. Local HTML is appropriate only for service pages such as `/cache` that support the preview itself.
- When an API behavior is missing, inspect the current client code and its request/response expectations, then implement the smallest compatible local response in the existing server. Do not assume original API endpoints can be queried successfully.
- Keep fetched static resources current through the existing proxy and cache behavior; avoid committing downloaded copies of the original site or its assets.
- Preserve local-only exposure by default. Do not broaden the listener or published Docker port to network interfaces unless explicitly requested.
- The usual port may already be occupied by the running preview container. For checks that start a server, use a different port and stop the server process you started after the check completes.
- Do not stop, restart, recreate, remove, or otherwise modify the currently running preview container or any other container. Do not run broad Docker cleanup commands.
- Avoid destructive cleanup of cache data or local files unless explicitly requested. In particular, do not clear the running preview's named volume as part of routine validation.
- Keep changes focused on the requested behavior and consistent with the existing single-server/Docker structure. Do not add dependencies or generated artifacts without a concrete need.

## Validation

- Prefer syntax checks, configuration validation, and focused HTTP/API checks.
- If runtime validation requires starting a server, choose a free alternate port (for example, set `PORT` for a direct Python run, or publish a temporary test container on a different host port). Track and stop only the process/container created for that test.
- Do not use the default preview port for test servers: it can belong to the user's active container.
- When changing API emulation, validate response shapes and relevant browser-facing routes. The upstream API returning 403 is expected and is not a successful API validation path.

## Project-specific facts

- `server.py` serves the upstream HTML shell, proxies static resources, carries HTTP and WebSocket traffic, and serves the `/cache` utility page.
- `game.py` emulates the API: fixture-backed GET responses, commands, live frames, and in-memory state that resets on restart.
- `compose.yaml` publishes the service on `127.0.0.1` and mounts a named volume at `/app/.preview-cache`.
- `PREVIEW_PORT` controls the host-side published port in Compose. The application listens on container port `4173` by default; `PORT` controls the Python server's listening port when running it directly or configuring the container environment.
- `ORIGIN_TTL_MINUTES` controls cached HTML and static assets from the original site. `BAKE_TTL_MINUTES` controls cached objects proxied from the Yandex Cloud bake path. A value of `0` disables caching for that source.
- `/cache` shows cache statistics and provides the service's cache-reset form. Its page is local service UI, not part of the original game site.
- Fixture account, hero, guild, arena, and other preview data live in `preview-data.json`, which `game.py` loads at startup. Item IDs are taken from the client catalog, but the inventory and player records are local fixtures.
