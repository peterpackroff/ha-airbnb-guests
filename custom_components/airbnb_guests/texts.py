"""The texts the owner and the guest read: the messages, the notifications and the mail.

Danish and English. Which one is used follows Home Assistant's language; the mail to the
guest carries both.
"""

from __future__ import annotations

TEXT = {
    "en": {
        "title": "Airbnb guests: {stay}",
        "period": "Access: {start} – {end}",
        "login": "Login for {name}: username `{username}`, password `{password}`",
        "pin": "Door code: `{pin}` (lock slot {slot}) on {locks}",
        "pin_pending": "Door code `{pin}` could not be written yet to: {locks}. Retrying.",
        "no_login": "No guest login was created for this stay.",
        "reset": "Use the *Reset credentials* button on the stay's device to issue new ones.",
        "invite": (
            "Invitation link (the guest can create up to {n} more logins, "
            "only during the stay): {url}"
        ),
        "invite_http": (
            "Warning: this link is not encrypted (http), so the passwords typed on the page "
            "can be read on the network. Give Home Assistant an https address under "
            "Settings → System → Network."
        ),
        "invite_mailed": "The invitation was mailed to {email}.",
        "invite_failed": "The invitation could not be mailed to {email}. Send the link yourself.",
        "sent": "Logins, door code and invitation link were sent to your notify service.",
        "not_sent": (
            "Logins, door code and invitation link are not shown here, because guests can read "
            "this. Choose a notify service under Configure → Messages: new logins and the "
            "door code are then sent there."
        ),
        "send_failed": (
            "Logins, door code and invitation link could not be sent to {target}. "
            "Trying again. New passwords are sent when it works."
        ),
        "send_shared": (
            "Logins, door code and invitation link were not sent: {target} can reach other "
            "people than you. Choose the notify service of your own phone under "
            "Configure → Messages: new logins and the door code are then sent there."
        ),
        "missing_title": "Airbnb guests: booking gone from the calendar",
        "missing_empty": (
            "The booking for {stay} is no longer in the calendar, and the calendar is empty. "
            "That can be an error in the calendar, so the guests keep their access while the "
            "calendar is empty. If the booking was cancelled, delete the stay to remove the "
            "access now."
        ),
        "missing_gone": (
            "The booking for {stay} is no longer in the calendar. The guests keep their access "
            "until the booking has been gone for 24 hours. Delete the stay to remove the "
            "access now."
        ),
        "pending_title": "Airbnb guests: door codes not removed",
        "pending": (
            "These door codes could not be removed:\n\n{items}\n\n"
            "Airbnb Guests tries again when it is set up or enabled again. "
            "Until then, delete the codes on the lock yourself."
        ),
        "pending_item": "- {lock}, code slot {slot}",
    },
    "da": {
        "title": "Airbnb-gæster: {stay}",
        "period": "Adgang: {start} – {end}",
        "login": "Login til {name}: brugernavn `{username}`, adgangskode `{password}`",
        "pin": "Dørkode: `{pin}` (låseplads {slot}) på {locks}",
        "pin_pending": "Dørkoden `{pin}` kunne endnu ikke skrives til: {locks}. Prøver igen.",
        "no_login": "Der blev ikke oprettet nogen gæstelogin til dette ophold.",
        "reset": "Brug knappen *Nulstil adgangskoder* på opholdets enhed for at udstede nye.",
        "invite": (
            "Invitationslink (gæsten kan selv oprette op til {n} brugere mere, "
            "kun under opholdet): {url}"
        ),
        "invite_http": (
            "Advarsel: linket er ikke krypteret (http), så de adgangskoder, der skrives på "
            "siden, kan læses på netværket. Giv Home Assistant en https-adresse under "
            "Settings → System → Network."
        ),
        "invite_mailed": "Invitationen blev sendt på mail til {email}.",
        "invite_failed": "Invitationen kunne ikke sendes på mail til {email}. Send linket selv.",
        "sent": "Logins, dørkode og invitationslink er sendt til din notify-tjeneste.",
        "not_sent": (
            "Logins, dørkode og invitationslink vises ikke her, fordi gæster kan læse det. "
            "Vælg en notify-tjeneste under Configure → Messages: så sendes nye logins og "
            "dørkoden dertil."
        ),
        "send_failed": (
            "Logins, dørkode og invitationslink kunne ikke sendes til {target}. "
            "Prøver igen. Der sendes nye adgangskoder, når det lykkes."
        ),
        "send_shared": (
            "Logins, dørkode og invitationslink blev ikke sendt: {target} kan nå andre end dig. "
            "Vælg notify-tjenesten til din egen telefon under Configure → Messages: så sendes "
            "nye logins og dørkoden dertil."
        ),
        "missing_title": "Airbnb-gæster: booking væk fra kalenderen",
        "missing_empty": (
            "Bookingen for {stay} står ikke længere i kalenderen, og kalenderen er tom. "
            "Det kan være en fejl i kalenderen, så gæsterne beholder adgangen, så længe "
            "kalenderen er tom. Er bookingen aflyst, så slet opholdet for at fjerne adgangen nu."
        ),
        "missing_gone": (
            "Bookingen for {stay} står ikke længere i kalenderen. Gæsterne beholder adgangen, "
            "indtil bookingen har været væk i 24 timer. Slet opholdet for at fjerne "
            "adgangen nu."
        ),
        "pending_title": "Airbnb-gæster: dørkoder ikke fjernet",
        "pending": (
            "Disse dørkoder kunne ikke fjernes:\n\n{items}\n\n"
            "Airbnb Guests prøver igen, når den sættes op eller slås til igen. "
            "Slet indtil da selv koderne på låsen."
        ),
        "pending_item": "- {lock}, kodeplads {slot}",
    },
}

MAIL = {
    "en": (
        "Hello!\n\n"
        "You are invited to the house's Home Assistant for your stay ({begin} – {end}).\n\n"
        "Create your own login here:\n{url}\n\n"
        "You can create up to {n} logins, for example for the people you travel with. "
        "The link works only during your stay, and every login is deleted when it ends."
    ),
    "da": (
        "Hej!\n\n"
        "Du er inviteret til husets Home Assistant under dit ophold ({begin} – {end}).\n\n"
        "Opret din egen bruger her:\n{url}\n\n"
        "Du kan oprette op til {n} brugere, fx til dem, du rejser med. "
        "Linket virker kun under dit ophold, og alle brugere slettes, når det slutter."
    ),
}
MAIL_SUBJECT = "Adgang til huset / Access to the house"
