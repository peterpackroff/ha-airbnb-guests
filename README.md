# Airbnb Guests for Home Assistant

Every Airbnb booking becomes a **stay**. A stay gets its own permission **group**, its own **guest logins** and its own **door code**. All three exist only while the guests are there: they are created when access opens and deleted when it closes.

- **Group per stay.** Choose which **areas** (and extra entities) and which **dashboards** the group gets. Guests can only see and control entities in those areas.
- **Guest guard.** Home Assistant itself only protects entity states and entity services. The integration closes the rest for guests: templates, the calendar, the registries, notifications, other dashboards, scripts and everything else a signed-in user can normally ask for. See *What a guest can and cannot do*.
- **Guest logins.** Create one or more Home Assistant users for each stay, and/or attach existing users to the stay's group. Attached users are restricted while the stay is active and put back exactly as they were afterwards.
- **Invitation.** Every stay has a personal link where the guest creates extra logins for the people they travel with, only during the stay, up to a limit you set. The link can be mailed to the guest.
- **Door code.** A separate PIN that is written to your lock when access opens and wiped when it closes. Not needed if your lock already gets codes from Airbnb itself (for example Danalock's Airbnb integration): leave *Door codes* empty then.
- **Offsets.** A start and an end offset in minutes, each of which can be negative or positive: `-120` = 2 hours before check-in, `+60` = 1 hour after check-out.

Needs Home Assistant **2026.12.1 or newer**. The guest guard was verified against **2026.12.1**: after every Home Assistant upgrade, run the test suite again (see `TESTING.md`), because a new version can add commands.

## How it works

1. Add your Airbnb iCal link with the built-in **Remote Calendar** integration (Airbnb: *Calendar → Availability → Connect calendars → Export calendar*).
2. Add **Airbnb Guests** under **Settings → Devices & services** and pick that calendar.
3. Each booking appears as a **stay** (a sub-entry of the integration) with a status sensor and a **Reset credentials** button.
4. At check-in (plus start offset) the group's guest logins are created and your notify service receives each username and password and the door code. Secrets never appear in Home Assistant's own notifications.
5. At check-out (plus end offset) every login (including the ones the guest created), the group and the door code are removed. Guests who are signed in are signed out.

Airbnb has no API for private hosts, so the iCal link is the only source and the integration cannot write to guests through Airbnb. It sends you the invitation link through your notify service, and mails it if you type the guest's address on the stay (see *Invitations*).

Airbnb calendars contain **dates only**, no guest names and no e-mail addresses. Check-in and check-out times are therefore settings (default 15:00 and 11:00), and the logins are named after the reservation code, for example `Airbnb HMABC12345`. If the booking has a phone number, its last 4 digits can be used as the door code.

### When a booking disappears from the calendar

Remote Calendar fetches the Airbnb feed about once a day, so one bad fetch can make a booking look gone for hours. A stay is therefore removed only when its booking has been missing from **three calendar reads** (at most one is counted per 15 minutes) **and for at least 24 hours**. If the booking comes back in the meantime, nothing has happened and your edits to the stay are still there.

If the booking of guests who are **in the house** disappears, you get a Home Assistant notification. Their access continues: until the booking has been gone for 24 hours, or for as long as the whole calendar is empty (an empty calendar can be an error). **Delete the stay** to remove the access at once.

## Settings

**Settings → Devices & services → Airbnb Guests → Configure**

| Page | What it controls |
| --- | --- |
| Calendar, times and offsets | Calendar, check-in/out time, start/end offset, how far ahead stays are created, number of guest logins, how many logins a guest may create themselves, whether guests may only log in from the home network |
| Default access for new stays | Areas, dashboards and extra entities (for example the door lock: guests get its *guest door*, see below) |
| Door codes | Locks, slot range, PIN type and length, scripts for unsupported locks |
| Messages | The notify service that receives logins and codes (needed to see them), and whether the invitation is mailed to the guest |

Every new stay starts as a **copy** of these defaults, so changing a default never rewrites a stay that already exists.

**Messages: use the notify service of your own phone only**, for example `notify.mobile_app_phone`. `notify.notify`, `notify.persistent_notification` and anything else that reaches every device or every user are refused. The form cannot recognise a notify *group* you made yourself: if such a group contains somebody else's phone, they get the logins and the door code too.

## Editing one stay

Open the integration, find the stay and choose **Edit stay**. Here you set, for this stay only:

- number of guest logins,
- **existing users to attach** (non-administrators only),
- **areas**, **dashboards** and **extra entities**,
- the start and end **offsets**,
- a **fixed door code** (otherwise one is generated),
- the **guest's e-mail** (Airbnb does not share it, so you type it) and how many logins the guest may create themselves,
- and for stays you add yourself with **Add stay** (not in the Airbnb calendar): the name, arrival and departure.

Changes apply immediately. Deleting a stay removes its logins, group and door code at once. A deleted Airbnb booking is not created again while it is still in the calendar; to give that visit access later, add it with **Add stay**. The deleted booking is forgotten when it has not been in the calendar for 30 days.

An existing user can be attached to **one stay at a time**. The form refuses a user who is already attached to a stay in the same period.

## Invitations

Each stay has a secret link (`…/api/airbnb_guests/invite/<token>`). It is sent to your notify service and, when the guest's e-mail is set on the stay, mailed to them when access opens. The mail is bilingual (Danish and English).

- The page asks for a username and a password and creates a login in **that stay's group only**: same areas, same dashboards, never an administrator. The guest can create up to the limit you set (default 4); 0 turns it off for the stay.
- The page works **only while access is open**. Before that it says when it opens; after that the link is gone. Every login a guest created is deleted with the stay.
- The link uses Home Assistant's **https** address when there is one (Nabu Casa or your own). If there is only an http address, the link still works, but the passwords typed on the page travel unencrypted, and the message to you says so.
- The token is long and random, wrong links are refused, and a burst of wrong guesses from one address is blocked for ten minutes. A correct link always works, also from an address that is blocked for guessing. **Reset credentials** gives the stay a new link, so the old one stops working, and deletes every login made on the page.
- Mail is sent through the **SMTP** integration (Settings → Devices & services). It is tried a few times, and **Send invitation** on the stay sends it again. If SMTP is not set up only your notify service gets the link.
- Logins made on the page follow the *home network only* setting. Turn that off in *Calendar, times and offsets* if guests should log in from outside.

## What a guest can and cannot do

A **guest** is every user who sits in a stay's group right now: the logins the integration creates, the logins a guest makes on the invitation page, and attached users for as long as they are attached. Administrators, the owner and the other users of the house are not touched by any of this.

### Enforced by Home Assistant's own permission system

- A guest login belongs to **only** the stay's group. The group's policy lists exactly the entities in the chosen areas (plus extra entities) with read and control permission. States and entity services of everything else are refused.
- Guests are never administrators. They cannot change settings, users or dashboards.
- A guest **never gets a real lock**. Whoever may control a lock entity in Home Assistant may also call that lock's own services, and for Z-Wave JS, ZHA and Matter locks those write and delete door codes. So every lock you choose (as an extra entity or through its area) is swapped for a **guest door**: an entity named after the lock, for example `lock.front_door_guests`, that shows the lock's state and can only lock, unlock and open it. Put the guest door, not the lock itself, on the dashboards guests use.
- The **booking calendar** and the status sensors and buttons of the stays are never put in a stay's group, also when they are in one of the chosen areas.
- If an administrator moves a guest into another group in the user editor, it is put back at the next pass.
- When devices move between areas, the group follows within seconds.

### Enforced by the guest guard

Home Assistant answers many questions for any signed-in user, without looking at the entity permissions. A guest could otherwise read every state in the house through a template (the booking calendar with the next guests included), list every device and entity, read the notifications, open any dashboard, see the logbook and run any script. For guests the guard turns the rule around: **everything is refused except a short list.**

**Refused for guests** (the answer is "unauthorized", or 403 for a web address):

- **Templates.** A Markdown card or any other card that uses a template shows an error for a guest. Put only cards without templates on the dashboards guests use.
- Everything about other entities: the logbook, history and statistics of entities outside the group, camera, image and media player pictures of other entities, to-do lists, weather forecasts and calendars outside the group.
- The lists of integrations, config entries, persons, zones, helpers, tags, areas of the whole house, searches for related items, the energy and media dashboards, Assist and conversation, shopping list.
- **Scripts and every service that Home Assistant does not check itself**: scripts, `notify.*`, `persistent_notification.*`, MQTT, shell and REST commands, this integration's own `refresh`. A guest can call the services of the entities in their group (light, switch, cover, climate, the guest door and so on), `homeassistant.turn_on/turn_off/toggle` for those entities, and a script only if you put that script in the stay's entities.
- Registering the **Home Assistant Companion app**. A registered app gets an address of its own that renders templates and fires events without any check, so guests use a browser.
- Changing profile settings other than language, theme and their own password; long-lived access tokens.
- Every web address under `/api/` except the ones listed below, and every command that Home Assistant or a custom integration adds later.

**Narrowed to the guest's own entities** (a dashboard cannot work without these):

- The entity, device, area, floor and label lists contain only the entities in the group and their devices, areas, floors and labels. Nothing else in the house is even named, and no other stay.
- Notifications: a guest has none.
- The sidebar and the dashboards: only the dashboards chosen for the stay (and the user's own profile page). If no dashboard is chosen for a stay, the guest gets only the overview pages that Home Assistant builds itself from the entities the guest can see. The configuration of other dashboards cannot be fetched.
- The list of services: only what the guest can call.
- Changes in the house (entities, devices, areas, services): a guest is told about their own only.
- History, logbook and statistics work for the guest's own entities.

**What remains visible to a guest:** the name, location, time zone, units and version of the Home Assistant installation, the list of loaded integrations by name, the themes, the addresses of custom cards, the configuration of the dashboards you chose for the stay (including the names of the entities on them, also ones the guest cannot use), and the names and states of the entities in the group. The frontend's own files are public to everybody, as in every Home Assistant.

**What the guard cannot do:**

- It is part of this integration. While the integration is being reloaded (a moment) or if it fails to start, the guard is off, while Home Assistant's own permissions still apply. If the integration is **disabled**, all guest access is removed first.
- A command or web address that another integration adds is guarded within 30 seconds at the latest (normally at once).
- An attached user's browser that was open before the stay started keeps running. What it had asked for earlier (for example the stream of notifications) goes silent the moment the user is attached, and everything it asks from then on is guarded.
- It was verified against Home Assistant 2026.12.1. New commands in a later version are refused for guests by default, but a changed command on the short list could behave differently: run the test suite after an upgrade.

This part is **presentation only**:

- A change of areas during a stay reaches a guest who is already signed in at their next reload or sign-in.

Known limits:

- Home Assistant has no public API for custom permission groups. The integration adds its groups to the auth store, which loads and saves such groups natively. If a future Home Assistant version changes that, the integration refuses to start creating stays and logs why, rather than creating logins with the wrong rights.

## Door codes

The code is written when access opens and cleared when it closes, in a numbered slot. The default slots are 10 to 19; one slot per running stay.

| Lock | Method |
| --- | --- |
| Z-Wave JS | `zwave_js.set_lock_usercode` / `clear_lock_usercode` |
| ZHA | `zha.set_lock_user_code` / `clear_lock_user_code` |
| Matter | `matter.set_lock_user` + `set_lock_credential` / `clear_lock_credential` + `clear_lock_user` |
| Anything else | Two scripts of yours |

If a lock cannot be reached, only that lock is tried again: after 1 minute, then 2, 4, 8 and so on, at most once an hour, so a lock that is out of reach does not drain its battery. The `airbnb_guests.refresh` service and **Reset credentials** try every lock at once. If a **wipe** fails, it is remembered and retried in the same way until it works, even after the stay is gone. A code that may have reached the lock without the lock confirming it is wiped too.

Home Assistant must be running when a stay ends; after a restart the pass runs again and removes anything overdue. Every login and code is saved the moment it is made, so a restart in the middle of the work loses nothing.

### Scripts for other locks

For other locks pick two scripts. The *set* script receives `lock_entity`, `slot`, `code` and `name`; the *clear* script receives `lock_entity` and `slot`. The integration waits for the script and takes an error in it as "not written", so it tries again later.

Guests cannot run scripts (see above). But every other user of the house can run any script, also these two, and Home Assistant does not check who calls a script. Let the two scripts refuse a call that comes from a user. The integration calls them as Home Assistant itself, without a user, so `context.user_id` is empty for its calls and filled in for everybody else's:

```yaml
script:
  guest_set_code:
    sequence:
      - condition: template
        value_template: "{{ context.user_id is none }}"
      - action: your_lock.set_code # whatever your lock needs
        data:
          entity_id: "{{ lock_entity }}"
          slot: "{{ slot }}"
          code: "{{ code }}"
  guest_clear_code:
    sequence:
      - condition: template
        value_template: "{{ context.user_id is none }}"
      - action: your_lock.clear_code
        data:
          entity_id: "{{ lock_entity }}"
          slot: "{{ slot }}"
```

With this condition the scripts also do nothing when you run them yourself from the script editor or Developer tools. Test them with a manual stay instead (see `INSTALL_DA.md`).

## Credentials

Passwords, door codes and the invitation link exist in plain text only in the notify message sent when access opens; the Home Assistant notification never shows them. Passwords a guest chooses on the invitation page are never shown to you. Home Assistant stores nothing but a hash.

If the message cannot be sent (your phone's notify service is not there, or the call fails), the notification says so and the integration tries again, with growing pauses. A password that never reached you cannot be read back, so when sending works again those logins get **new passwords**, and they are sent together with the door code. The same happens when you choose a notify service after a stay has started.

If a guest should be locked out, press **Reset credentials** on the stay: new passwords and a new door code are issued and everything signed in is signed out. The new code is always random, also when codes normally come from the phone number. Passwords and codes are never put in entity attributes.

## Services

- `airbnb_guests.refresh`: read the calendar now and apply everything. Locks that did not answer are tried again at once. Administrators only.

## Privacy

Guest names, login names and e-mail addresses are not written to the Home Assistant log (only at debug level). The log names a stay by its dates. The status sensor shows the login names while the stay runs, but they are not kept in the history database.

## Disabling and uninstalling

**Disabling** the integration removes every guest login and door code at once: nothing would end the access while it is switched off. The stays and their settings are kept, and enabling it again creates the access again, with new passwords and a new code. A plain reload or a restart of Home Assistant removes nothing.

**Deleting** the integration removes every login, group and door code it created and puts attached users back as they were.

If a door code cannot be removed from a lock at that moment (the lock does not answer), a Home Assistant notification names the lock and the code slot. The integration goes on trying when it is enabled or set up again; until then, delete that code on the lock yourself.

## Upgrading from 0.3.0

Replace `custom_components/airbnb_guests` and restart Home Assistant. Stored stays, logins and codes are kept as they are. After the upgrade:

- Check **Configure → Messages**: `notify.notify` and other shared targets are no longer used. Choose your own phone.
- If guests use a dashboard with a Markdown or other template card, replace that card: templates are refused for guests.
- If you use the two door-code scripts, add the condition shown above.
