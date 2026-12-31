# Airbnb Guests for Home Assistant

Every Airbnb booking becomes a **stay**. A stay gets its own permission **group**, its own **guest logins** and its own **door code**. All three exist only while the guests are there: they are created when access opens and deleted when it closes.

- **Group per stay.** Choose which **areas** (and extra entities) and which **dashboards** the group gets. Guests can only see and control entities in those areas.
- **Guest logins.** Create one or more Home Assistant users for each stay, and/or attach existing users to the stay's group. Attached users are restricted while the stay is active and put back exactly as they were afterwards.
- **Invitation.** Every stay has a personal link where the guest creates extra logins for the people they travel with, only during the stay, up to a limit you set. The link can be mailed to the guest.
- **Door code.** A separate PIN that is written to your lock when access opens and wiped when it closes. Not needed if your lock already gets codes from Airbnb itself (for example Danalock's Airbnb integration): leave *Door codes* empty then.
- **Offsets.** A start and an end offset in minutes, each of which can be negative or positive: `-120` = 2 hours before check-in, `+60` = 1 hour after check-out.

Needs Home Assistant **2026.12.1 or newer**.

## How it works

1. Add your Airbnb iCal link with the built-in **Remote Calendar** integration (Airbnb: *Calendar → Availability → Connect calendars → Export calendar*).
2. Add **Airbnb Guests** under **Settings → Devices & services** and pick that calendar.
3. Each booking appears as a **stay** (a sub-entry of the integration) with a status sensor and a **Reset credentials** button.
4. At check-in (plus start offset) the group's guest logins are created and your notify service receives each username and password and the door code. Guests can read Home Assistant notifications, so secrets never appear there.
5. At check-out (plus end offset) every login (including the ones the guest created), the group and the door code are removed. Guests who are signed in are signed out.

Airbnb has no API for private hosts, so the iCal link is the only source and the integration cannot write to guests through Airbnb. It sends you the invitation link through your notify service, and mails it if you type the guest's address on the stay (see *Invitations*).

Airbnb calendars contain **dates only**, no guest names and no e-mail addresses. Check-in and check-out times are therefore settings (default 15:00 and 11:00), and the logins are named after the reservation code, for example `Airbnb HMABC12345`. If the booking has a phone number, its last 4 digits can be used as the door code.

## Settings

**Settings → Devices & services → Airbnb Guests → Configure**

| Page | What it controls |
| --- | --- |
| Calendar, times and offsets | Calendar, check-in/out time, start/end offset, how far ahead stays are created, number of guest logins, how many logins a guest may create themselves, whether guests may only log in from the home network |
| Default access for new stays | Areas, dashboards and extra entities (for example the door lock: guests get its *guest door*, see below) |
| Door codes | Locks, slot range, PIN type and length, scripts for unsupported locks |
| Messages | The notify service that receives logins and codes (needed to see them), and whether the invitation is mailed to the guest |

Every new stay starts as a **copy** of these defaults, so changing a default never rewrites a stay that already exists.

## Editing one stay

Open the integration, find the stay and choose **Edit stay**. Here you set, for this stay only:

- number of guest logins,
- **existing users to attach** (non-administrators only),
- **areas**, **dashboards** and **extra entities**,
- the start and end **offsets**,
- a **fixed door code** (otherwise one is generated),
- the **guest's e-mail** (Airbnb does not share it, so you type it) and how many logins the guest may create themselves,
- and for stays you add yourself with **Add stay** (not in the Airbnb calendar): the name, arrival and departure.

Changes apply immediately. Deleting a stay removes its logins, group and door code at once. A deleted Airbnb booking is not created again while it is still in the calendar; to give that visit access later, add it with **Add stay**.

## Invitations

Each stay has a secret link (`…/api/airbnb_guests/invite/<token>`). It is sent to your notify service and, when the guest's e-mail is set on the stay, mailed to them when access opens. The mail is bilingual (Danish and English).

- The page asks for a username and a password and creates a login in **that stay's group only**: same areas, same dashboards, never an administrator. The guest can create up to the limit you set (default 4); 0 turns it off for the stay.
- The page works **only while access is open**. Before that it says when it opens; after that the link is gone. Every login a guest created is deleted with the stay.
- The link works from outside the house when Home Assistant has an external address (Nabu Casa or your own). The mail uses that address, else the internal one.
- The token is long and random, wrong links are refused, and a burst of wrong guesses from one address is blocked for ten minutes. **Reset credentials** gives the stay a new link, so the old one stops working, and deletes every login made on the page.
- Mail is sent through the **SMTP** integration (Settings → Devices & services). It is tried a few times, and **Send invitation** on the stay sends it again. If SMTP is not set up only your notify service gets the link.
- Logins made on the page follow the *home network only* setting. Turn that off in *Calendar, times and offsets* if guests should log in from outside.

## What a guest can and cannot do

This part is enforced by Home Assistant's own permission system, not by hiding things:

- A guest login belongs to **only** the stay's group. The group's policy lists exactly the entities in the chosen areas (plus extra entities) with read and control permission. Everything else is refused: states, history and service calls.
- Guests are never administrators. They cannot change settings, users or dashboards.
- A guest **never gets a real lock**. Whoever may control a lock entity in Home Assistant may also call that lock's own services, and for Z-Wave JS, ZHA and Matter locks those write and delete door codes. So every lock you choose (as an extra entity or through its area) is swapped for a **guest door**: an entity named after the lock, for example `lock.front_door_guests`, that shows the lock's state and can only lock, unlock and open it. Put the guest door, not the lock itself, on the dashboards guests use.
- If an administrator moves a guest into another group in the user editor, it is put back at the next pass.
- When devices move between areas, the group follows within seconds.

This part is **presentation only**:

- Only the chosen dashboards (and the first one as the start page) are shown in the guest's sidebar. Home Assistant has no per-user dashboard permission, so a guest who knows the address of another dashboard can open it, but its cards can neither show nor control anything outside the allowed entities.
- A change of areas during a stay reaches a guest who is already signed in at their next reload or sign-in.

Known limits:

- Home Assistant has no public API for custom permission groups. The integration adds its groups to the auth store, which loads and saves such groups natively. If a future Home Assistant version changes that, the integration refuses to start creating stays and logs why, rather than creating logins with the wrong rights.
- Guests can see the *names* of areas, devices and entities (not their state); that is how the Home Assistant frontend works.

## Door codes

The code is written when access opens and cleared when it closes, in a numbered slot. The default slots are 10 to 19; one slot per running stay.

| Lock | Method |
| --- | --- |
| Z-Wave JS | `zwave_js.set_lock_usercode` / `clear_lock_usercode` |
| ZHA | `zha.set_lock_user_code` / `clear_lock_user_code` |
| Matter | `matter.set_lock_user` + `set_lock_credential` / `clear_lock_credential` |
| Anything else | Two scripts of yours |

For other locks pick two scripts. The *set* script receives `lock_entity`, `slot`, `code` and `name`; the *clear* script receives `lock_entity` and `slot`.

If a lock cannot be reached the write is retried every minute. If a **wipe** fails, it is remembered and retried until it works, even after the stay is gone. Home Assistant must be running when a stay ends; after a restart the pass runs again and removes anything overdue.

## Credentials

Passwords, door codes and the invitation link exist in plain text only in the notify message sent when access opens; the Home Assistant notification never shows them. Passwords a guest chooses on the invitation page are never shown to you. Home Assistant stores nothing but a hash. If the message is lost or a guest should be locked out, press **Reset credentials** on the stay: new passwords and a new door code are issued and everything signed in is signed out. Passwords and codes are never put in entity attributes.

## Services

- `airbnb_guests.refresh`: read the calendar now and apply everything.

## Uninstalling

Deleting the integration removes every login, group and door code it created and puts attached users back as they were.
