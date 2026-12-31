# Installér Airbnb Guests og prøv det af

Airbnb Guests installeres på **Home Assistant**, ikke på telefonen.
Det kræver Home Assistant **2026.12.1 eller nyere**.

## 1. Læg integrationen i Home Assistant

1. Find konfigurationsmappen på Home Assistant, altså mappen med `configuration.yaml`.
   På HA OS er den normalt `/config`.
2. Kopiér mappen `custom_components/airbnb_guests` ind i `custom_components` dér.
   Slutresultatet skal være `…/custom_components/airbnb_guests/manifest.json`.
   Brug fx Samba, SSH/SFTP eller Studio Code Server.
3. Genstart Home Assistant under **Settings → System → Restart**.

Alternativt kan repositoryet tilføjes i HACS (Marketplace) med **Add from link**: `https://github.com/Vandmollevej/ha-airbnb-guests`.
Ved en opdatering skal Home Assistant genstartes bagefter.

## 2. Hent din Airbnb-kalender

1. I Airbnb: **Calendar → Availability → Connect calendars → Export calendar**. Kopiér iCal-linket.
2. I Home Assistant: **Settings → Devices & services → Add integration → Remote Calendar**.
   Indsæt linket. Du får en kalender-entitet, fx `calendar.airbnb`.

## 3. Tilføj Airbnb Guests

1. **Settings → Devices & services → Add integration → Airbnb Guests**.
2. Vælg kalenderen, check-in- og check-ud-tid (Airbnb giver kun datoer) og antal gæstelogins pr. ophold.
3. **Start-forskydning** og **slut-forskydning** er minutter og kan være negative:
   `-120` giver adgang 2 timer før check-in, `60` beholder adgangen 1 time efter check-ud.

## 4. Vælg, hvad gæsterne må

**Settings → Devices & services → Airbnb Guests → Configure → Default access for new stays**

- **Areas**: gæsterne kan kun se og styre entiteter i de valgte områder.
- **Dashboards**: kun disse vises i gæsternes sidemenu, og det første bliver deres startside.
- **Extra entities**: fx dørlåsen, hvis den ikke ligger i et område.
- **Dørlåse**: gæster får aldrig selve låsen, for så kunne de selv lægge og slette dørkoder på den.
  Vælger du en lås (som ekstra entitet eller via dens område), får gæsterne i stedet en **gæstedør**, fx `lock.front_door_guests`, som kun kan låse og låse op.
  Sæt gæstedøren, ikke selve låsen, på de dashboards, gæsterne bruger.

Nye ophold starter som en kopi af disse valg. Et ophold, der allerede findes, ændres ikke.

## 5. Redigér ét ophold

Hver booking står som et **ophold** under integrationen.
Vælg **Edit stay** for at ændre netop det ophold:
antal gæstelogins, **eksisterende brugere der skal tilknyttes**, områder, dashboards, forskydninger og en fast dørkode.
Et ophold, der ikke findes i Airbnb, tilføjer du med **Add stay**.

Tilknyttede brugere (kun ikke-administratorer) bliver begrænset til opholdets gruppe, mens opholdet er aktivt, og sat tilbage bagefter.

## 6. Invitation til gæsten

Hvert ophold har et personligt link, hvor gæsten selv opretter ekstra brugere til dem, de rejser med.
Brugerne får præcis samme områder og dashboards som opholdet, og de slettes, når opholdet slutter.
Linket virker kun, mens adgangen er åben, og sendes til din notify-tjeneste, når adgangen starter.

- Antal brugere pr. ophold: **Configure → Calendar, times and offsets → Logins a guest can create themselves** (0 slår det fra).
- Mail til gæsten: Airbnb deler ikke gæstens e-mail, så skriv den på opholdet under **Edit stay → Guest e-mail**.
  Det kræver, at **SMTP**-integrationen er sat op under **Settings → Devices & services**.
  Knappen **Send invitation** på opholdet sender mailen igen.
- Uden SMTP eller uden e-mail får kun din notify-tjeneste linket, og du sender det selv.

## 7. Dørkode (valgfrit)

Bruger du Danalocks egen Airbnb-integration, så lad **Door codes** stå tomt. Så sætter Airbnb og Danalock koden selv.

**Configure → Door codes**: vælg låsen.
Z-Wave JS-, ZHA- og Matter-låse virker direkte.
Til andre låse vælger du to scripts. *Set*-scriptet får `lock_entity`, `slot`, `code` og `name`. *Clear*-scriptet får `lock_entity` og `slot`.
Koden skrives, når adgangen åbner, og slettes, når den lukker.

## 8. Første test uden rigtige gæster

1. Tryk **Add stay**. Giv det et navn, og sæt ankomst til om et par minutter og afrejse til om en time.
2. Vælg ét testområde og ét dashboard.
3. Når adgangen åbner, får din telefon brugernavn, adgangskode, invitationslink og eventuel dørkode (vælg først notify-tjenesten under **Configure → Messages**).
4. Log ind med den bruger i et privat browservindue. Kontrollér, at kun testområdets entiteter kan styres.
5. Åbn invitationslinket i et privat vindue, opret en ekstra bruger, og log ind med den.
6. Slet opholdet. Brugeren, gruppen og dørkoden forsvinder med det samme.

## Kendte forbehold

- Rettighederne (hvilke entiteter gæsten kan se og styre) håndhæves af Home Assistant selv.
  Dashboards i sidemenuen er kun en visning: Home Assistant kan ikke låse et dashboard til en bruger.
- Dørlåse er kun testet mod simulerede tjenester, ikke mod en fysisk lås.
- Home Assistant skal køre, når et ophold slutter. Efter en genstart rydder integrationen op i det, der er overskredet.
- Adgangskoder sendes kun til din notify-tjeneste, da opholdet starter. Gæster kan læse Home Assistants notifikationer, så de står ikke der. Tryk **Reset credentials** på opholdet for nye.
  Brugere, gæsten selv har oprettet via invitationslinket, slettes samtidig og oprettes igen via det nye link.

## Opdatering og afinstallation

Ved opdatering erstattes kun `custom_components/airbnb_guests`, hvorefter Home Assistant genstartes.
Hvis du sletter integrationen under **Devices & services**, fjernes alle logins, grupper og dørkoder, den har lavet.
