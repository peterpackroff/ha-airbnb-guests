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

Alternativt kan repositoryet tilføjes i HACS som et **Custom repository** af typen **Integration**.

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

Nye ophold starter som en kopi af disse valg. Et ophold, der allerede findes, ændres ikke.

## 5. Redigér ét ophold

Hver booking står som et **ophold** under integrationen.
Vælg **Edit stay** for at ændre netop det ophold:
antal gæstelogins, **eksisterende brugere der skal tilknyttes**, områder, dashboards, forskydninger og en fast dørkode.
Et ophold, der ikke findes i Airbnb, tilføjer du med **Add stay**.

Tilknyttede brugere (kun ikke-administratorer) bliver begrænset til opholdets gruppe, mens opholdet er aktivt, og sat tilbage bagefter.

## 6. Dørkode (valgfrit)

**Configure → Door codes**: vælg låsen.
Z-Wave JS-, ZHA- og Matter-låse virker direkte.
Til andre låse vælger du to scripts. *Set*-scriptet får `lock_entity`, `slot`, `code` og `name`. *Clear*-scriptet får `lock_entity` og `slot`.
Koden skrives, når adgangen åbner, og slettes, når den lukker.

## 7. Første test uden rigtige gæster

1. Tryk **Add stay**. Giv det et navn, og sæt ankomst til om et par minutter og afrejse til om en time.
2. Vælg ét testområde og ét dashboard.
3. Når adgangen åbner, dukker en notifikation op med brugernavn, adgangskode og eventuel dørkode.
4. Log ind med den bruger i et privat browservindue. Kontrollér, at kun testområdets entiteter kan styres.
5. Slet opholdet. Brugeren, gruppen og dørkoden forsvinder med det samme.

## Kendte forbehold

- Rettighederne (hvilke entiteter gæsten kan se og styre) håndhæves af Home Assistant selv.
  Dashboards i sidemenuen er kun en visning: Home Assistant kan ikke låse et dashboard til en bruger.
- Dørlåse er kun testet mod simulerede tjenester, ikke mod en fysisk lås.
- Home Assistant skal køre, når et ophold slutter. Efter en genstart rydder integrationen op i det, der er overskredet.
- Adgangskoder vises kun i notifikationen, da opholdet starter. Tryk **Reset credentials** på opholdet for nye.

## Opdatering og afinstallation

Ved opdatering erstattes kun `custom_components/airbnb_guests`, hvorefter Home Assistant genstartes.
Hvis du sletter integrationen under **Devices & services**, fjernes alle logins, grupper og dørkoder, den har lavet.
