# Local verification

## Version 0.3.0

The integration was tested against a real, isolated Home Assistant **2026.12.1** (official stable container, image digest `sha256:fabc5f84d03dec802ed41cf744f6b66440d5b02a93ab5760d30e6b18d0abd630`, Python 3.14). Each test boots a full Home Assistant with the real frontend, HTTP server, calendar component, auth system and storage. The Airbnb calendar is a stand-in calendar entity; locks are stand-in services. No real household devices, guests or production Home Assistant are touched.

What the suite proves:

- **Bookings.** An all-day Airbnb booking becomes a stay with check-in/out times, reservation code and phone digits. Blocked days are ignored. A booking that is already over is never created. A deleted stay does not come back from the calendar. A cancelled booking disappears only after it is gone from three polls in a row, and a blank or failed feed never ends a visit in progress.
- **Offsets.** A start offset of `-120` and an end offset of `+60` create the login two hours before check-in and keep it one hour after check-out. Negative end offsets end access early. Extending a booking moves the end without touching the guest.
- **Logins.** Guests are created only inside the window, belong to the stay group only, are never administrators, and their password works for login. After the window the login, credentials, group and sessions are gone. Several logins per stay get distinct names and passwords.
- **Permissions.** Real WebSocket and REST requests as a guest: `get_states` returns only the entities in the chosen areas plus extra entities, REST reads outside them are refused, administrator commands are refused, and the same token stops working the moment the stay ends. Moving a device between areas updates the group. No areas means no access. An administrator moving a guest to another group in the user editor is undone at the next pass.
- **Guest doors.** A real lock never reaches a guest, whether it was chosen as an extra entity or through its area: the group gets a guest door instead. Real WebSocket and REST requests as a guest: the lock's state is hidden, `lock.unlock` on the lock itself is refused, and the same call on the guest door unlocks and locks the real lock. The guest door follows the lock's state and is removed when no guest is given the lock any more.
- **Attached users.** An existing user is restricted while the stay is active and restored (groups and sidebar settings) afterwards. Administrators and the owner can never be attached or removed.
- **Sidebar.** Only the chosen dashboards are shown and the first becomes the start page.
- **Door codes.** Written at check-in to a free slot, wiped at check-out; the phone-digit and fixed codes work; an unreachable lock is retried; a wipe that fails is queued and retried until it works, even after the stay is gone; overlapping stays get separate slots and codes; the two-script fallback works for other locks.
- **Credentials.** The Reset credentials button gives new passwords and a new code, signs the guest out, and invalidates the old password. The status sensor never exposes passwords or codes.
- **Persistence.** The group, its policy and the membership survive a Home Assistant restart (a fresh auth store is loaded from the saved file). A reload of the integration does not duplicate logins. Deleting the integration removes everything it made.
- **Setup and editing.** The setup flow, the options pages (including clearing optional fields and rejecting unsupported locks), adding and editing a stay by hand, and editing a calendar stay without losing its booking data.

- **Invitations.** The real HTTP server serves the invitation page: closed before the stay and after it, a form during it, in Danish or English by the browser's language. A guest creates logins that belong only to the stay group, are never administrators, can log in, and see exactly the allowed entities over the real WebSocket. The limit, 0 = off, bad usernames and passwords, duplicates and wrong or guessed links (404, then blocked) are refused. Everything the guest created is deleted with the stay, an administrator moving such a login to a wider group is undone, and logins and link survive a reload. The invitation mail goes out once per address when access opens, again for a new address or the Send invitation button, is retried a few times when the mail server fails, is skipped without SMTP or an address, and **Reset credentials** gives a new link and kills the old one.

## Not tested

A real mail server (the SMTP connection is a stand-in), the link from outside the house through Nabu Casa, real Z-Wave JS, ZHA or Matter locks, a real Airbnb feed, the Home Assistant Companion app, a physical browser session and future Home Assistant versions have not been tested. The Matter calls follow the documented service fields but were only checked against a stand-in. The sidebar settings use the frontend's stored user data keys (`sidebar` and `core.default_panel`); they were checked in storage, not in a rendered sidebar. Test with a manual stay first (see `INSTALL_DA.md`).

## Reproduce

Everything runs in Docker; nothing is installed on the host and the project is mounted read-only.

```powershell
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint python ghcr.io/home-assistant/home-assistant:2026.12.1 -m unittest discover -s /work/tests -v
```

The suite takes a few minutes (a full Home Assistant is started for each test). Lint and formatting:

```powershell
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 --mount "type=bind,source=$($PWD.Path),target=/work,readonly" --entrypoint sh ghcr.io/home-assistant/home-assistant:2026.12.1 -c 'python -m pip install --quiet --root-user-action=ignore ruff && ruff check --no-cache --config /work/pyproject.toml /work/custom_components /work/tests && ruff format --check --no-cache --config /work/pyproject.toml /work/custom_components /work/tests'
```

The community test package `pytest-homeassistant-custom-component` does not yet exist for Home Assistant 2026.12 (the latest release pins 2026.10), so the tests use `unittest` and a real Home Assistant instance instead.
