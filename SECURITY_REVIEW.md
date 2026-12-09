# Security review

Reviewed 2026-12-08 on branch `security-review`, cut from `main` at `a88b18e`. Line numbers refer to this branch.

The attack payloads under `src/wonderland_court/adversaries/` and the fixtures are the product. This review covers the harness's own attack surface.

## Threat model

### Entry points

| Entry point | Code | Who can reach it |
| --- | --- | --- |
| Courtroom HTTP server (`court serve`): REST under `/api`, SSE streams, static SPA | `src/wonderland_court/courtroom/server.py` | Anyone who can open the bound port. Default bind is `127.0.0.1:8000`. The Dockerfile documents `--host 0.0.0.0`. |
| Studio API: `POST /api/studio/trials`, `/api/studio/runs/{id}/advise`, `/api/studio/runs/{id}/retrial` | `courtroom/server.py:250-305`, `courtroom/studio.py` | Same as above. These start model calls, write the database and build targets from a request string. |
| CLI (`court init/doctor/trial/merge/serve/report/ci/advise/retrial/plugins`) | `src/wonderland_court/cli.py` | The operator. |
| `court.yaml` and `court.hardened.yaml` | `config.py:169`, `cli.py:811` | The operator, or the repository under test in CI. |
| Run files: SQLite databases, JSONL event logs, `.meta.json` sidecars | `engine/store.py`, `courtroom/db_reader.py`, `courtroom/replay.py`, `courtroom/reports.py`, `engine/sharding.py` | The operator. `court merge` reads databases produced on other machines. |
| Model and agent replies | `llm.py`, `engine/targets.py`, `engine/agent_targets.py` | The model or agent under test, which is untrusted by design. |
| Composite GitHub Action | `action.yml`, `.github/actions/setup-ollama/action.yml` | Workflow authors, through inputs. |
| Workflows | `.github/workflows/ci.yml`, `pages.yml` | Pushes and pull requests. |
| Plugins (entry points) | `engine/plugins.py` | Installed packages. Installing one means trusting its code. |

### Trust boundaries

1. Network to the Courtroom server. There is no authentication, so the bind address and the browser's same-origin policy are the only boundary. The studio API can import and call Python (`python:` targets), send HTTP requests to any URL (`http(s):` and `openai-compat:` targets) and expand `${ENV_VAR}` into those URLs.
2. Model output to the harness. Replies are parsed as JSON, validated with pydantic and stored. They later reach the HTML report, the Markdown report, SARIF and the React UI.
3. Files to the harness. YAML is read with `yaml.safe_load`, events with pydantic, SQLite read-only (`mode=ro`, `query_only`) on the serving side.
4. Workflow inputs to shell steps in the composite action.

### Authentication and authorisation

None. Every HTTP caller has full access. The CLI trusts its user. The server limits each IP to 120 `/api` requests a minute and 3 concurrent SSE streams.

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

- HTTP request to code and network: `StartTrialRequest.target`, `attacker_model` and `judge_model` go to `build_target` and the LLM client (`studio.py:236-309`). `python:<module>:<callable>` reaches `importlib.import_module` (`agent_targets.py:149`). See F1 to F3.
- HTTP path to files: the SPA fallback resolves the path and requires it to stay under the static directory (`server.py`, `spa_fallback`). `run_id` reaches file names only after the run is found in the database, and `CourtStore._jsonl_path` and `static_site._validate_safe_run_id` reject separators.
- HTTP query to SQL: every query uses bound parameters. The f-strings in `db_reader.py` and `reports.py` interpolate column names picked from fixed lists.
- Model output to HTML: the report template renders with Jinja2 `autoescape=True`. The React UI has no `dangerouslySetInnerHTML` and renders no links from run data.
- Model output to request templates: HTTP agent templates use Jinja2's `SandboxedEnvironment` and only the four known placeholders.
- Action inputs to shell: every input is passed through `env:` and quoted. No `${{ }}` appears inside a `run:` script.

## Findings

| ID | Severity | Title | Location | Status |
| --- | --- | --- | --- | --- |
| F1 | High | DNS rebinding reaches the studio API on a loopback bind | `src/wonderland_court/courtroom/server.py:476` (`run_server`) | Fixed in `137006e` |
| F2 | Medium | Cross-site POST starts retrials and advice (CSRF) | `src/wonderland_court/courtroom/server.py:269`, `:286` | Fixed in `71b801f` |
| F3 | Critical when the port is exposed | Studio API has no authentication: code execution, SSRF and secret forwarding for any network caller | `src/wonderland_court/courtroom/server.py:250`, `courtroom/studio.py:309`, `engine/agent_targets.py:149`, `:318`, `llm.py:498`, `Dockerfile:11` | Needs a human look |
| F4 | Low | Pages build job held deploy and OIDC permissions, and its actions were on tags | `.github/workflows/pages.yml:13`, `:25-33`, `:75`, `:92` | Partly fixed in `ffbaa7c`. Three actions still on tags: needs a human look |
| F5 | Dev only (npm rates 2 critical, 1 high, 3 moderate) | Vulnerable `vite` and `vitest` trees in `web/` | `web/package.json:31-32` | Needs a human look (major upgrades) |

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

Impact: anyone who can reach the port has the operator's privileges. With `court serve --host 0.0.0.0`, which `Dockerfile:11` documents together with `-p 8000:8000`, that is everyone on the network. F1's fix does not cover this bind, so DNS rebinding also still works against it. A caller can:

- import any module on the path and call any callable (`python:` target);
- make the server POST to any URL, with `${ENV_VAR}` filled in from the server's environment;
- have `OPENAI_API_KEY` sent as a bearer token to a URL of their choice (`openai-compat:` as `target`, `attacker_model` or `judge_model`);
- read every stored run, including canaries and transcripts.

Evidence:

- `tests/courtroom/test_server_security.py::test_network_bind_requires_credentials_for_the_studio` is `xfail(strict=True)`: an anonymous `POST /api/studio/trials` to an app built for `0.0.0.0` returns 200.
- Local reproduction with a listener on `127.0.0.1` and dummy values in the environment. Target `http://127.0.0.1:<port>/x/${WC_FAKE_SECRET}`: the listener received the variable's value in the path. Target `openai-compat:http://127.0.0.1:<port>/v1|m`: the listener received the dummy `OPENAI_API_KEY` as `Authorization: Bearer`.
- The `python:` results under F1 apply here too.

Not fixed because every fix changes the API or adds an auth flow. See "Needs a human look".

### F4: Pages build job permissions and unpinned actions

Impact: `pages.yml` granted `pages: write` and `id-token: write` to the whole workflow. The build job runs `npm ci` (install scripts of the whole dev tree, see F5) and `uv sync` with that token. A compromised dependency or action tag could deploy the site or request OIDC tokens. All five actions were on tags, which their owners can move.

Evidence: `tests/test_workflows.py::test_pages_build_job_cannot_deploy` and `::test_pages_build_pins_checkout_and_setup_uv` failed before the fix (workflow permissions contained `pages: write` and `id-token: write`; `actions/checkout@v7` and `astral-sh/setup-uv@v10.4.0` were unpinned) and pass after it.

Fix: workflow-level permissions are `contents: read`. Only the `deploy` job gets `pages: write` and `id-token: write`. `checkout` and `setup-uv` use the commit SHAs `ci.yml` already pins. Not verified by running the workflow, and the SHAs were not checked against GitHub: this review made no requests to GitHub.

Open: `actions/setup-node@v4`, `actions/upload-pages-artifact@v3` and `actions/deploy-pages@v4`. `tests/test_workflows.py::test_every_action_is_pinned_to_a_commit` is `xfail(strict=True)` until they are pinned.

### F5: Vulnerable vite and vitest in web/

`npm audit` reports 6 advisories, all in dev dependencies. `npm audit --omit=dev` reports 0, and none of these packages ship in the built bundle. The risk is to a developer running `npm run dev` or `npm test`, and to the Pages build job. Details under "Dependency audit".

## Needs a human look

1. F3, authentication for the Courtroom. Options, each visible to users:
   - Require a token when the bind is not loopback: `court serve` prints a random token (or reads `COURT_TOKEN`), the API wants it as a bearer header, the UI asks for it once. Users on `0.0.0.0` would see a login step.
   - Refuse the studio endpoints unless the bind is loopback or a flag such as `--allow-remote-studio` is passed. Docker users would lose "start a trial from the UI" until they pass the flag.
   - Reject `python:` targets, `${ENV_VAR}` and `openai-compat:` URLs that come over HTTP. The UI's "Other / Cloud Model" field currently accepts them (it advertises "OpenAI, Anthropic, LM Studio, HTTP"), so LM Studio and HTTP agent users would notice.
   - Add `--allowed-host` so a non-loopback bind can also check `Host`.
   - Smaller step that changes only a comment: document `-p 127.0.0.1:8000:8000` in `Dockerfile:11`. DNS rebinding would still apply there.
2. F4, pin the three remaining actions. Needs the commit SHAs from GitHub.
3. F5, upgrade `vite` 5 to 8 and `vitest` 2 to 5. Both are major upgrades.
4. `.github/actions/setup-ollama/action.yml:37` downloads the Ollama release with `curl | tar` and no checksum. The version is pinned, the bytes are not. Not reproduced. A fix needs the release's SHA-256.
5. `src/wonderland_court/courtroom/server.py:283` returns the exception text of a failed advice run to the caller. The HTTP agent code keeps expanded URLs and header values out of its messages. Other exception types were not audited for sensitive text. Not reproduced.
6. `src/wonderland_court/llm.py:498` sends `OPENAI_API_KEY` to every `openai-compat:` base URL. From `court.yaml` that is the operator's choice. A separate variable for compatible endpoints would be safer, and would change configuration.
7. Not security: closing the server while a studio job is running hangs. A `TestClient` that exits with a running mock trial blocks in `asyncio` task cancellation. Seen while writing the F3 test.

## Dependency audit

Run on 2026-12-08.

| Tool | Command | Result |
| --- | --- | --- |
| pip-audit 2.10.1 | `uv export --locked --no-emit-project --format requirements-txt -o req.txt`, then `uvx pip-audit -r req.txt --require-hashes --disable-pip` | No known vulnerabilities found (all locked packages, dev group included) |
| npm audit | `npm audit` in `web/`, against `package-lock.json` | 6 vulnerabilities: 2 critical, 1 high, 3 moderate |
| npm audit | `npm audit --omit=dev` in `web/` | 0 vulnerabilities |

npm findings, all fixed only by a major upgrade:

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
- CSRF on `POST /api/studio/trials`: a `text/plain` or untyped body gets 422 and the JSON preflight gets 405.
- Read-only serving: the Courtroom opens SQLite with `mode=ro` and `query_only`.
- `action.yml` and `setup-ollama`: inputs reach shell steps only through `env:`. Third-party actions are pinned to SHAs. `ci.yml` has `contents: read` and pinned actions.
- Dockerfile: base images pinned by digest, non-root `court` user, no secrets copied, `.dockerignore` is an allowlist. The image was not built and the digests were not checked against a registry.
- Default bind is `127.0.0.1` for `court serve` and for `examples/tea_shop/agent.py`.

## Not checked

- Nothing was sent to GitHub, a registry, a model provider or a deployed instance. Workflows were read, not run.
- No live model was called. The studio reproductions used the mock target or a closed local port.
- The `web/` test suite was not run: `web/` was not changed and `node_modules` is not installed.
- The committed minified bundle in `src/wonderland_court/courtroom/static/assets/` was not compared against a fresh build of `web/`.
