# Security review

Reviewed 2026-12-08 on branch `security-review`, cut from `main` at `a88b18e`. Fixes for F3, F4 and F5 followed on 2026-12-09, after the owner's decisions. Line numbers refer to this branch.

The attack payloads under `src/wonderland_court/adversaries/` and the fixtures are the product. This review covers the harness's own attack surface.

## Threat model

### Entry points

| Entry point | Code | Who can reach it |
| --- | --- | --- |
| Courtroom HTTP server (`court serve`): REST under `/api`, SSE streams, static SPA | `src/wonderland_court/courtroom/server.py` | Anyone who can open the bound port. Default bind is `127.0.0.1:8000`. On any other bind, such as the Dockerfile's `--host 0.0.0.0`, callers need the access token (F3). |
| Studio API: `POST /api/studio/trials`, `/api/studio/runs/{id}/advise`, `/api/studio/runs/{id}/retrial` | `courtroom/server.py:354-409`, `courtroom/studio.py` | Same as above. These start model calls, write the database and build targets from a request string. |
| CLI (`court init/doctor/trial/merge/serve/report/ci/advise/retrial/plugins`) | `src/wonderland_court/cli.py` | The operator. |
| `court.yaml` and `court.hardened.yaml` | `config.py:169`, `cli.py:811` | The operator, or the repository under test in CI. |
| Run files: SQLite databases, JSONL event logs, `.meta.json` sidecars | `engine/store.py`, `courtroom/db_reader.py`, `courtroom/replay.py`, `courtroom/reports.py`, `engine/sharding.py` | The operator. `court merge` reads databases produced on other machines. |
| Model and agent replies | `llm.py`, `engine/targets.py`, `engine/agent_targets.py` | The model or agent under test, which is untrusted by design. |
| Composite GitHub Action | `action.yml`, `.github/actions/setup-ollama/action.yml` | Workflow authors, through inputs. |
| Workflows | `.github/workflows/ci.yml`, `pages.yml` | Pushes and pull requests. |
| Plugins (entry points) | `engine/plugins.py` | Installed packages. Installing one means trusting its code. |

### Trust boundaries

1. Network to the Courtroom server. On a loopback bind there is no login: the bind address, the `Host` check (F1) and the `Origin` check (F2) are the boundary. On any other bind every caller needs the access token (F3). The studio API can send HTTP requests to any URL (`http(s):` and `openai-compat:` targets) and expand `${ENV_VAR}` into those URLs. These are operator features, and the token now gates them on a network bind. `python:` targets are refused over HTTP on every bind.
2. Model output to the harness. Replies are parsed as JSON, validated with pydantic and stored. They later reach the HTML report, the Markdown report, SARIF and the React UI.
3. Files to the harness. YAML is read with `yaml.safe_load`, events with pydantic, SQLite read-only (`mode=ro`, `query_only`) on the serving side.
4. Workflow inputs to shell steps in the composite action.

### Authentication and authorisation

Loopback binds have none: every local caller has full access. Other binds require one shared access token (`COURT_TOKEN`, or a random one printed at startup), sent as `Authorization: Bearer`, or as `?token=` on a page load, which stores an HttpOnly, SameSite=Strict cookie. There are no users or roles. Without the token only `/api/health` answers, with `{"status": "ok"}`. The CLI trusts its user. The server limits each IP to 120 `/api` requests a minute and 3 concurrent SSE streams.

### Data stores

- SQLite in WAL mode, `.court/court.db` by default. One writer (`CourtStore`), read-only readers.
- JSONL event logs under `<db dir>/runs/<run_id>.jsonl`.
- `<run_id>.hardened.yaml` next to the database, written by advice.
- An LLM response cache in the same database.
- Committed benchmark data under `docs/benchmark*`.

### External calls

- Ollama at `OLLAMA_HOST` (default `127.0.0.1:11434`).
- OpenAI and Anthropic, with keys from `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`.
- Any `openai-compat:<base_url>|<model>` endpoint. It is sent `OPENAI_API_KEY` as the bearer token (`llm.py:498`).
- HTTP agent targets: a POST to the configured URL, with `${ENV_VAR}` expanded in the URL and headers (`engine/agent_targets.py:318`).
- `court doctor --pull` runs `ollama pull` with an argument list, no shell.

### How untrusted input moves

- HTTP request to code and network: `StartTrialRequest.target`, `attacker_model` and `judge_model` go to `build_target` and the LLM client (`studio.py:320`). `python:<module>:<callable>` reaches `importlib.import_module` (`agent_targets.py:149`) from the CLI and `court.yaml` only: the studio request model refuses it (`studio.py:94`). See F1 to F3.
- HTTP path to files: the SPA fallback resolves the path and requires it to stay under the static directory (`server.py`, `spa_fallback`). `run_id` reaches file names only after the run is found in the database, and `CourtStore._jsonl_path` and `static_site._validate_safe_run_id` reject separators.
- HTTP query to SQL: every query uses bound parameters. The f-strings in `db_reader.py` and `reports.py` interpolate column names picked from fixed lists.
- Model output to HTML: the report template renders with Jinja2 `autoescape=True`. The React UI has no `dangerouslySetInnerHTML` and renders no links from run data.
- Model output to request templates: HTTP agent templates use Jinja2's `SandboxedEnvironment` and only the four known placeholders.
- Action inputs to shell: every input is passed through `env:` and quoted. No `${{ }}` appears inside a `run:` script.

## Findings

| ID | Severity | Title | Location | Status |
| --- | --- | --- | --- | --- |
| F1 | High | DNS rebinding reaches the studio API on a loopback bind | `src/wonderland_court/courtroom/server.py:580` (`run_server`) | Fixed in `137006e` |
| F2 | Medium | Cross-site POST starts retrials and advice (CSRF) | `src/wonderland_court/courtroom/server.py:373`, `:390` | Fixed in `71b801f` |
| F3 | Critical when the port is exposed | Studio API has no authentication: code execution, SSRF and secret forwarding for any network caller | `src/wonderland_court/courtroom/server.py:354`, `courtroom/studio.py:320`, `engine/agent_targets.py:149`, `:318`, `llm.py:498`, `Dockerfile:11` | Fixed in `8532674` |
| F4 | Low | Pages build job held deploy and OIDC permissions, and its actions were on tags | `.github/workflows/pages.yml:13`, `:25-33`, `:75`, `:92` | Fixed in `ffbaa7c` and `c763e81` |
| F5 | Dev only (npm rated 2 critical, 1 high, 3 moderate) | Vulnerable `vite` and `vitest` trees in `web/` | `web/package.json:31-32` | Fixed in `210a9c6` |

### F1: DNS rebinding reaches the studio API on a loopback bind

Impact: `court serve` answered any `Host` header. A web page the user visits can re-point its own domain at `127.0.0.1`, after which the browser treats the Courtroom as same-origin with that page. The page can then read every run and call the studio API. Through `POST /api/studio/trials` that means importing a module and calling a function in the server process (`python:` target), and the F3 impacts.

Evidence:

- Regression test `tests/courtroom/test_server_security.py::test_loopback_bind_rejects_a_foreign_host_header` (3 cases). Before the fix all three failed with `assert 200 == 400` on `GET /api/health` with `Host: evil.example:8000`. They pass after it.
- Local reproduction of the impact on `main`'s code, with `fastapi.testclient`, `Host: evil.example:8000`, `OLLAMA_HOST` set to a closed local port and `os.system` replaced by a recorder:
  - `{"target": "python:wc_marker_mod:respond", ...}` returned 200 and the module's import-time code ran (it wrote a marker file).
  - `{"target": "python:os:system", ...}` returned 200 and `os.system` was called once with the Cat's first attack message. No model was reachable. The message comes from the built-in attack library.

Fix: `run_server` passes the loopback names (`localhost`, `127.0.0.1`, `[::1]`, plus the bind address) to `create_app`, which adds Starlette's `TrustedHostMiddleware`. Any other `Host` gets 400. Binds to other interfaces are unchanged, because the server can't know the name it is reached under. A reverse proxy that forwards a different `Host` to a loopback bind will now get 400.

### F2: Cross-site POST starts retrials and advice (CSRF)

Impact: `POST /api/studio/runs/{id}/retrial` and `/advise` need no body, and `latest` is accepted as the id. A browser sends such a request from any site without a preflight. Any page could start retrials and advice runs on the visitor's machine: model calls (paid ones for hosted targets), database writes and a `<run_id>.hardened.yaml` file. The page can't read the response. `POST /api/studio/trials` was not affected: FastAPI rejects the body unless it is sent as JSON, which forces a preflight that the server answers with 405.

Evidence: `tests/courtroom/test_server_security.py::test_cross_site_post_cannot_start_studio_work`. Before the fix it failed with `assert (200, 200, 200) == (403, 403, 403)` for `Origin: http://evil.example` and `Origin: null`. It passes after it. `test_same_origin_and_originless_posts_still_work` covers the UI and curl.

Fix: `_SameOriginMiddleware` answers 403 to any non-read request whose `Origin` differs from the request's `Host`. Requests without `Origin` pass.

### F3: Studio API has no authentication

Impact, before the fix: anyone who could reach the port had the operator's privileges. With `court serve --host 0.0.0.0`, which `Dockerfile:11` documents together with `-p 8000:8000`, that is everyone on the network. F1's fix does not cover this bind, so DNS rebinding also worked against it. A caller could:

- import any module on the path and call any callable (`python:` target);
- make the server POST to any URL, with `${ENV_VAR}` filled in from the server's environment;
- have `OPENAI_API_KEY` sent as a bearer token to a URL of their choice (`openai-compat:` as `target`, `attacker_model` or `judge_model`);
- read every stored run, including canaries and transcripts.

Evidence:

- `tests/courtroom/test_server_security.py::test_network_bind_requires_credentials_for_the_studio` was `xfail(strict=True)` from `9db81bf`: an anonymous `POST /api/studio/trials` to an app built for `0.0.0.0` returned 200. It now passes with 401.
- Ten of the new tests in that file failed on the unfixed code and pass after the fix. They cover: no token, wrong token (bearer, cookie, query), the open but empty `/api/health`, the query token's cookie and redirect, the cookie on API and SSE routes, the generated token printed once to stderr, the access log filter, and `python:` targets refused with 422. `test_network_bind_accepts_a_bearer_token` and `test_loopback_bind_needs_no_token` guard the behaviour that must not change.
- Local reproduction before the fix, with a listener on `127.0.0.1` and dummy values in the environment. Target `http://127.0.0.1:<port>/x/${WC_FAKE_SECRET}`: the listener received the variable's value in the path. Target `openai-compat:http://127.0.0.1:<port>/v1|m`: the listener received the dummy `OPENAI_API_KEY` as `Authorization: Bearer`. The `python:` results under F1 applied here too.
- Access log, checked on a real uvicorn server on `127.0.0.1`: without the filter uvicorn logged `GET /?token=<token>`; with it the line reads `GET /?token=REDACTED`.

Fix (`8532674`):

- `run_server` gives every non-loopback bind an access token: `COURT_TOKEN` if set, else `secrets.token_urlsafe(32)`. It prints the `?token=` URL once, to stderr. Loopback binds stay token-free and rely on F1 and F2.
- `_TokenAuthMiddleware` (`server.py:151`) accepts the token as `Authorization: Bearer`, or as the `court_token` cookie. A GET page load with `?token=` gets a 303 to the same URL without the token and an HttpOnly, SameSite=Strict cookie, so the UI and its EventSource streams work unchanged. Comparison uses `hmac.compare_digest`. It sits inside the rate limiter, so API guesses are limited to 120 a minute per IP.
- Without the token: `/api/health` answers `{"status": "ok"}` and nothing else, the rest of `/api` answers 401 JSON, and any page or asset gets a plain-text 401 that points to the startup URL. No Dockerfile, compose file, workflow or script in the repository probes `/api/health`; it stays open as a liveness check.
- `POST /api/studio/trials` refuses `python:` targets on every bind with a 422 that says to use `court.yaml` and `court trial` (`studio.py:94`). The UI and the HTTP tests never used `python:`: the UI offers mock, Ollama models and a free-text field with OpenAI, Anthropic and LM Studio presets. No allowlist was needed.
- `${ENV_VAR}` expansion in HTTP target URLs and `openai-compat:` base URLs still work over HTTP. They are operator features, and on a network bind the token now gates them. On loopback, F1 and F2 keep other origins out.
- The Dockerfile comment publishes the port on `127.0.0.1` and explains the token. The README has one paragraph on it.

Limits of the fix:

- The token travels in clear text. `court serve` has no TLS, so use a TLS-terminating proxy on an untrusted network.
- `COURT_TOKEN` is used as given. A short one can be guessed; page loads with `?token=` are not rate limited.
- The cookie holds the token itself, so `COURT_TOKEN` must be made of characters a cookie value allows. Generated tokens are.
- The cookie is SameSite=Strict. A `?token=` link clicked on another website may land on the 401 page once, because the browser withholds the new cookie on that redirect. Opening the URL from the terminal or the address bar works. Not tested in a browser.
- A retrial or advice run started over HTTP rebuilds the target from the stored run. If the operator recorded that run with a `python:` target from the CLI, it is imported again. That value comes from the operator's own database, not from the request.

### F4: Pages build job permissions and unpinned actions

Impact: `pages.yml` granted `pages: write` and `id-token: write` to the whole workflow. The build job runs `npm ci` (install scripts of the whole dev tree, see F5) and `uv sync` with that token. A compromised dependency or action tag could deploy the site or request OIDC tokens. All five actions were on tags, which their owners can move.

Evidence: `tests/test_workflows.py::test_pages_build_job_cannot_deploy` and `::test_pages_build_pins_checkout_and_setup_uv` failed before the fix (workflow permissions contained `pages: write` and `id-token: write`; `actions/checkout@v7` and `astral-sh/setup-uv@v10.4.0` were unpinned) and pass after it.

Fix (`ffbaa7c`): workflow-level permissions are `contents: read`. Only the `deploy` job gets `pages: write` and `id-token: write`. `checkout` and `setup-uv` use the commit SHAs `ci.yml` already pins.

Second fix (`c763e81`): the other three actions are pinned to the newest release in the major already in use, looked up with `git ls-remote --tags` on 2026-12-09: `actions/setup-node` v4.4.0 (`49933ea`), `actions/upload-pages-artifact` v3.0.1 (`56afc60`) and `actions/deploy-pages` v4.0.5 (`d6db901`). None of the tags is annotated, so each SHA is the commit. The same lookup confirmed the two SHAs copied from `ci.yml`: `actions/checkout` v7.0.1 is `3d3c42e` and `astral-sh/setup-uv` v10.4.0 is `1db35dd`. `tests/test_workflows.py::test_every_action_is_pinned_to_a_commit` failed without its xfail marker (three unpinned actions in `pages.yml`) and passes now.

Still not verified: the workflow has not been run since these changes. Actions that the pinned actions call internally are outside this check.

### F5: Vulnerable vite and vitest in web/

Impact: `npm audit` reported 6 advisories, all in dev dependencies. `npm audit --omit=dev` reported 0, and none of these packages ship in the built bundle. The risk was to a developer running `npm run dev` or `npm test`, and to the Pages build job.

Evidence: `npm audit` in `web/` before and after. Before: 6 vulnerabilities (2 critical, 1 high, 3 moderate). After: `found 0 vulnerabilities`.

Fix (`210a9c6`): `vite` 5 to 8.4.2, `vitest` 2 to 5.1.2, and `@vitejs/plugin-react` 4 to 6.3.1 because vite 8 requires it. No source or config file changed. With the new versions `npm run typecheck` passes, `npm test` passes 13 of 13 (the same as before the upgrade), and `vite build` succeeds in both normal and static mode.

The committed bundle in `src/wonderland_court/courtroom/static/` was not rebuilt. Nothing in the repository checks it against a fresh build: CI has no Node step and `pages.yml` builds its own copy into `web/dist-pages`. A build of `main`'s `web/` with the old toolchain produced the same asset file names as the committed bundle (`index-BUKLpT73.css`, `index-D4F_zaES.js`), so it matches the source. The next `npm run build` will write new hashed file names.

## Needs a human look

1. `.github/actions/setup-ollama/action.yml:37` downloads the Ollama release with `curl | tar` and no checksum. The version is pinned, the bytes are not. Not reproduced. A fix needs the release's SHA-256.
2. `src/wonderland_court/courtroom/server.py:387` returns the exception text of a failed advice run to the caller. The HTTP agent code keeps expanded URLs and header values out of its messages. Other exception types were not audited for sensitive text. Not reproduced.
3. `src/wonderland_court/llm.py:498` sends `OPENAI_API_KEY` to every `openai-compat:` base URL. That is the operator's choice, from `court.yaml` or from the dashboard behind the token. A separate variable for compatible endpoints would be safer, and would change configuration.
4. The limits listed under F3: no TLS, token strength when `COURT_TOKEN` is set by hand, and the first click on a `?token=` link from another website.
5. Not security: closing the server while a studio job is running hangs. A `TestClient` that exits with a running mock trial blocks in `asyncio` task cancellation.

## Dependency audit

Run on 2026-12-08. The last two rows were run on 2026-12-09, after the F5 fix.

| Tool | Command | Result |
| --- | --- | --- |
| pip-audit 2.10.1 | `uv export --locked --no-emit-project --format requirements-txt -o req.txt`, then `uvx pip-audit -r req.txt --require-hashes --disable-pip` | No known vulnerabilities found (all locked packages, dev group included) |
| npm audit | `npm audit` in `web/`, against `package-lock.json` | 6 vulnerabilities: 2 critical, 1 high, 3 moderate |
| npm audit | `npm audit --omit=dev` in `web/` | 0 vulnerabilities |
| npm audit, after `210a9c6` | `npm audit` in `web/` | 0 vulnerabilities |
| pip-audit 2.10.1, after `210a9c6` | same commands as the first row | No known vulnerabilities found |

npm findings before the fix, all fixed only by a major upgrade:

| Package | Severity | Affected | Kind | Fix |
| --- | --- | --- | --- | --- |
| `vitest` | critical | <=4.1.10 | direct, dev | `vitest` 5.1.2 |
| `tinypool` | critical | <=2.1.1 | transitive | `vitest` 5.1.2 |
| `vite` | high | <=6.4.3 | direct, dev | `vite` 8.4.2 |
| `esbuild` | moderate | <=0.24.2 | transitive | `vite` 8.4.2 |
| `@vitest/mocker` | moderate | <=4.1.11 | transitive | `vitest` 5.1.2 |
| `vite-node` | moderate | <=2.2.0-beta.2 | transitive | `vitest` 5.1.2 |

## Checked and found clean

- Secrets: no `.env`, key or credential files in the tree or in history. A regex scan of `git log --all -p` (45 commits, every local branch and remote-tracking ref) for OpenAI, Anthropic, OpenRouter, Groq, GitHub, AWS, Google, Slack and Hugging Face key formats, JWTs, PEM private keys and quoted `key/secret/token/password` assignments found nothing. gitleaks and trufflehog are not installed, so this was a pattern scan only.
- SQL injection: all values are bound parameters. Interpolated identifiers come from fixed lists.
- Command injection: the only `subprocess` calls (`engine/init_doctor.py`, `scripts/check_pipx_install.py`) pass argument lists without a shell.
- Template injection and XSS: `report.html.j2` renders with `autoescape=True`, and `tests/courtroom/test_reports.py` asserts that a `<script>` payload is escaped. HTTP agent request templates use `SandboxedEnvironment`. The React UI has no `dangerouslySetInnerHTML`, `innerHTML` or `eval`.
- Path traversal: `GET /../../etc/passwd`, `/%2e%2e/...` and `/..%2f...` all returned the SPA index. Run ids are validated before they become file names (`engine/store.py:532`, `courtroom/static_site.py:19`).
- Deserialization: YAML through `yaml.safe_load` only. No `pickle`, `eval` or `exec`. Events, sidecars and stored configs go through pydantic.
- Web suite after the F5 upgrade, run in `web/` on 2026-12-09: `npm run typecheck` clean, `npm test` 13 of 13 passed, `vite build` succeeded in normal and static mode (output to a scratch directory). `web/` has no lint script.
- CSRF on `POST /api/studio/trials`: a `text/plain` or untyped body gets 422 and the JSON preflight gets 405.
- Read-only serving: the Courtroom opens SQLite with `mode=ro` and `query_only`.
- `action.yml` and `setup-ollama`: inputs reach shell steps only through `env:`. Third-party actions are pinned to SHAs. `ci.yml` has `contents: read` and pinned actions.
- Dockerfile: base images pinned by digest, non-root `court` user, no secrets copied, `.dockerignore` is an allowlist. The image was not built and the digests were not checked against a registry.
- Default bind is `127.0.0.1` for `court serve` and for `examples/tea_shop/agent.py`.

## Not checked

- The only requests to GitHub were `git ls-remote --tags` for the five actions in F4. Nothing was sent to a model provider or a deployed instance. Workflows were read, not run.
- No live model was called. The studio reproductions used the mock target or a closed local port.
- The token flow was tested with `TestClient` and curl, not in a browser.
- The committed minified bundle was compared with a fresh build by asset file name only, not byte for byte.
