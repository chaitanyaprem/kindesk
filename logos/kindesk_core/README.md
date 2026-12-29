# kindesk_core library

C++20 Logos **core** module that owns the lifecycle of the KinDesk Python engine
(`python -m backend.launcher`) and talks to it over the private 0600 unix control
socket defined by `backend/control.py`.

It also holds the household keys, pairing, sync and encrypted backups.
[`docs/basecamp.md`](../../docs/basecamp.md) describes the whole design. This page covers building
and testing, and the engine supervisor in detail.

## Build & test

```bash
cmake -S logos/kindesk_core -B /tmp/kindesk_core_build \
  -DKINDESK_PYTHON_BIN=/path/to/kindesk-logos/.venv/bin/python \
  -DKINDESK_REPO_ROOT=/path/to/kindesk-logos
cmake --build /tmp/kindesk_core_build -j
ctest --test-dir /tmp/kindesk_core_build --output-on-failure
```

You need `cmake` (3.16+), a C++20 compiler and the OpenSSL 3 headers. `KINDESK_PYTHON_BIN` and `KINDESK_REPO_ROOT` default to this checkout
(`<repo>/.venv/bin/python`, `<repo>`), and both can be overridden at run time
with the matching environment variables. `test_real_engine_lifecycle_e2e` starts
the **real** engine and fails loudly when neither is configured.

| CMake option | Default | Meaning |
| --- | --- | --- |
| `KINDESK_WITH_LOGOS_SDK` | `OFF` | Compile the `logos-cpp-sdk` adapter hooks |
| `KINDESK_LOGOS_SDK_INCLUDE_DIR` | empty | Optional SDK include directory |
| `KINDESK_LOGOS_SDK_LIBRARY` | empty | Optional SDK library to link |
| `KINDESK_PYTHON_BIN` | `<repo>/.venv/bin/python` | Interpreter used by the E2E test |
| `KINDESK_REPO_ROOT` | `<repo>` | Engine working directory used by the E2E test |
| `KINDESK_ENABLE_E2E_TESTS` | `ON` | Register `test_real_engine_lifecycle_e2e` |

`kindesk_core_lib` is built with `POSITION_INDEPENDENT_CODE ON`, so it links
into a Logos host shared object.

The supervisor tests (all synthetic, all in throwaway `mkdtemp` vaults). `ctest -N` lists the
others, which cover crypto, pairing, sync, files and backups:

| Test | Covers |
| --- | --- |
| `test_config_validation` | fail-closed startup validation, status surface, facade |
| `test_uds_client_auth_and_health` | bearer auth, framing, response cap, request shape |
| `test_env_allowlist_ignores_poisoned_parent` | a poisoned parent env never reaches the child |
| `test_backlog_timeout_and_framing` | full accept backlog, slow drip, truncated/malformed framing |
| `test_shutdown_ladder_escalation` | graceful → `SIGTERM` → `SIGKILL`, reaped and reported |
| `test_startup_failure_fast_fail` | early exit, HTTP 401, and bad health body fail fast |
| `test_handoff_url_validation` | off-box / wrong-port / injected handoff URLs are refused |
| `test_filesystem_and_lock_safety` | path hardening, `supervisor.lock`, socket ownership |
| `test_handoff_caller_allowlist` | unauthorized handoff callers are rejected |
| `test_real_engine_lifecycle_e2e` | the real `python -m backend.launcher` end to end |

Warnings are `-Wall -Wextra -Wpedantic -Wshadow -Werror`.

## PHI-free boundary

| Exposed (universal Logos interface) | Host-only / Not exposed |
| --- | --- |
| `startEngine`, `stopEngine`, `isRunning`, `pid` | `configure`, `setAllowedHandoffCallers` (host-only); any member, document, lab, scenario, or chat accessor |
| `statusJson()` → `running`, `pid`, `host`, `port`, `health_ok`, `last_exit` | any vault path, member name, or clinical value |
| `requestLoginHandoffUrl(caller_id)` → loopback URL (allowlisted callers only) | the passphrase, the control token, or the handoff token in any log or status field |

Secrets handling:

- `KINDESK_AUTH_PASSPHRASE` and `KINDESK_CONTROL_TOKEN` are passed to the child
  through its environment only — never argv, never a log line, never disk.
- The control token is 32 CSPRNG bytes from `/dev/urandom`, rendered as 64 hex
  characters, held in memory for one engine lifetime, and wiped on stop.
- The child environment is built from a small allowlist (`PATH`, `LANG`, `HOME`,
  …). No `KINDESK_*` variable is inherited, so host state can never disable auth
  or redirect the vault.
- `KINDESK_LOGOS_MODE=1` and `KINDESK_DISABLE_DOTENV=1` keep the engine on
  `127.0.0.1` and stop it from ever opening a `.env` in the working directory.

## Design notes

- **No shell.** `fork()` + `execve()` with an argv/envp built *before* the fork,
  so the child never allocates. `umask(0077)`, `chdir(working_dir)`, default
  signal dispositions, an unblocked signal mask, `stdin` from `/dev/null`, and
  every inherited descriptor above stderr is closed before `execve`.
- **No orphans.** On Linux the child sets `prctl(PR_SET_PDEATHSIG, SIGTERM)` and
  re-checks `getppid()` right after, so a crashed `kindesk_core` terminates the
  engine.
- **Fail-closed startup.** `start()` refuses a running engine, a relative or
  missing interpreter, a passphrase shorter than 8 characters or equal to the
  shipped placeholder, a zero port, and any socket path that would not fit in
  `sockaddr_un::sun_path`. It polls `/control/health` every 50 ms, reaps the
  child with `waitpid(WNOHANG)` on every iteration (an early crash fails fast),
  treats HTTP 401/403 as fatal, and only reports ready once the control socket is
  mode `0600`.
- **Shutdown ladder.** `POST /control/shutdown`, a short grace window, `SIGTERM`,
  then `SIGKILL` plus a blocking `waitpid`. `stop()` is idempotent, runs from the
  destructor, and unlinks the control socket only when it still is a socket.
- **Hardened control client.** One request per connection, `Connection: close`,
  a non-blocking socket with a single `steady_clock` deadline across connect,
  send, and the whole response (a full accept backlog or a slow-drip server can
  never stall `stop()`), a 1 MiB response cap, strict `chunked` / `Content-Length`
  / read-until-EOF framing, and no token, URL, or body in any error string.
- **Handoff URL validation.** Only the exact
  `http://127.0.0.1:<configured port>/api/auth/handoff?token=<[A-Za-z0-9_-]{16,}>`
  is accepted — not `localhost`, not `[::1]`, no other port, path, or userinfo —
  so a compromised engine cannot send the browser (and its single-use token)
  off-box. Minting the URL is gated on a caller allowlist
  (`KinDeskCoreModule::setAllowedHandoffCallers`), and an unlisted or empty
  `caller_id` is rejected with `unauthorized caller`.

## Wiring into `logos-module-builder` / `flake.nix`

`metadata.json` is the module manifest (`type: core`, `interface: universal`,
no dependencies, no provided intents). No string in it contains `;`, because
CMake splits lists on that character.

The SDK-specific glue is intentionally outside this directory: build with
`-DKINDESK_WITH_LOGOS_SDK=ON` (plus `KINDESK_LOGOS_SDK_INCLUDE_DIR` /
`KINDESK_LOGOS_SDK_LIBRARY` when the SDK is present) and let the generated
module own one `kindesk::KinDeskCoreModule`, forwarding the SDK's methods to
`kindesk::LogosSdkAdapter::bind(module)`. The adapter is SDK-header-free, so SDK
API drift never breaks this build.

For `flake.nix`, add a package that runs the three commands above with
`KINDESK_WITH_LOGOS_SDK=ON` and the SDK from the Logos overlay; keep
`KINDESK_PYTHON_BIN` pointing at the KinDesk venv so the E2E test keeps
exercising the real engine.

## macOS follow-ups

- `PR_SET_PDEATHSIG` does not exist there; the parent-death guard needs a
  different mechanism (a `kqueue` `NOTE_EXIT` watch, or a pipe the child polls).
- `sun_path` is 104 bytes on macOS; the 103-byte cap already covers both
  platforms.
- `MSG_NOSIGNAL` is absent, so the client sets `SO_NOSIGPIPE` and passes
  `flags = 0` to `send()`. `SOCK_NONBLOCK` / `SOCK_CLOEXEC` are hidden from
  Apple Clang under a strict C++ feature macro, so the socket is made
  non-blocking and close-on-exec with `fcntl`. `close_range` falls back to a
  descriptor loop.
- The `/proc/<pid>/{environ,cmdline}` assertions in the E2E test are Linux-only;
  on macOS the test prints a `NOTE` and skips them.
