# Real Home Assistant browser checks

These Playwright checks operate against a **running, authenticated Home Assistant instance with Reminders installed**. PR CI provisions a disposable Home Assistant installation for browser journeys; manual runs can target an authorized test instance. They are not a substitute for verifying mobile notification delivery on a physical device.

1. On a disposable/test HA installation, install this branch of Reminders and open its management panel once in a browser.
2. From `frontend/`, run `npm ci` to install the locked Playwright version, then `npx playwright install chromium`.
3. Create a Playwright auth-state file for an authorized test account. Store it outside the repository and **never commit it**. For example, use `npx playwright codegen --save-storage=/private/path/ha-auth.json https://YOUR-HA-HOST/`, log in through the opened browser, then close it.
4. Set `HA_URL` to your HA origin (such as `https://ha.example.test`) and `HA_STORAGE_STATE` to the auth-state file path. Run `npx playwright test -c e2e/playwright.config.mjs` from `frontend/`.
5. Set `HA_E2E_MUTATE=1` only on a test server where creating, delivering, editing and deleting synthetic reminders is acceptable. On a freshly provisioned `http://localhost:8123` instance, also set `HA_E2E_DISPOSABLE=1` to exercise first-run defaults and preference changes. Keep both switches off on household installations.

The suite tests live panel loading, view navigation, search, unsaved form cancellation, keyboard focus, authorized deep-link fallback, and optional create/delete. Failure traces/screenshots are saved in `frontend/e2e/artifacts/`; they may contain private HA state, so treat them as sensitive and do not upload them to public PRs.

Also manually check a *real* mobile Companion App notification link, each selected Assist target, a non-admin user's restricted options, an HA restart during a waiting reminder, and multiple outstanding occurrences. Those workflows cannot be certified by mocked JavaScript tests or browser tests without corresponding devices.

## Validation boundary

The release workflow stages the requested version in each disposable server and waits for every browser job to pass. Publication checks out that same commit and stops if the main branch has moved. Running the browser workflow alone never publishes anything.

The ordinary Node and Python suites cover pure logic and mocked WebSocket/DOM scenarios. Browser CI binds the disposable server to the runner's IPv4 loopback interface and creates the two login files with owner-only permissions. The checkout does not retain Git credentials.

CI provisions fresh, disposable Home Assistant containers for the supported minimum (2026.7.0), the previous baseline (2026.9.4), and the exact version pinned in `requirements-test.txt`. `scripts/ha_test_matrix.py` supplies the same version matrix to the Python and browser workflows, so dependency updates exercise their actual target image. Each container runs the authenticated Playwright smoke and create/delete journeys with separate administrator/ordinary accounts. Accounts and auth states exist only on the runner; private traces are not uploaded. `bootstrap.mjs` refuses existing installations and is intended only for those localhost containers. Physical phone and Assist checks remain manual.
