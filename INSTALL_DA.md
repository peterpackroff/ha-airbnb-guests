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
  Gæsterne kan ikke hente andre dashboards.
  Vælger du ingen, får gæsterne kun de oversigtssider, Home Assistant selv bygger ud fra de entiteter, gæsten kan se.
- **Extra entities**: fx dørlåsen, hvis den ikke ligger i et område.
- **Dørlåse**: gæster får aldrig selve låsen, for så kunne de selv lægge og slette dørkoder på den.
  Vælger du en lås (som ekstra entitet eller via dens område), får gæsterne i stedet en **gæstedør**, fx `lock.front_door_guests`, som kun kan låse og låse op.
  Sæt gæstedøren, ikke selve låsen, på de dashboards, gæsterne bruger.
- **Booking-kalenderen** gives aldrig til gæster, heller ikke hvis den ligger i et af de valgte områder.

Nye ophold starter som en kopi af disse valg. Et ophold, der allerede findes, ændres ikke.

## 5. Hvad en gæst kan og ikke kan

En gæst er enhver bruger, der lige nu ligger i et opholds gruppe:
de logins, integrationen opretter, de brugere, gæsten selv opretter via invitationslinket, og tilknyttede brugere, så længe de er tilknyttet.
Administratorer, ejeren og husets øvrige brugere mærker intet til det.

Home Assistant beskytter selv kun entiteters tilstand og tjenester.
Alt andet svarer Home Assistant normalt på over for enhver, der er logget ind.
Derfor har integrationen en **gæstevagt**: for gæster er alt afvist, undtagen en kort liste.

**En gæst kan:**

- Se og styre entiteterne i opholdets områder (og de ekstra entiteter), og låse og låse op med gæstedøren.
- Se de dashboards, du har valgt til opholdet, og sin egen profilside (sprog, tema, egen adgangskode).
- Se historik og logbog for sine egne entiteter.

**En gæst kan ikke:**

- Læse kalenderen eller se, hvem de næste gæster er.
  Kalenderen, andre opholds navne, datoer og koder er ikke til at få frem ad nogen vej.
- Bruge **skabeloner (templates)**.
  Et Markdown-kort eller et andet kort med en skabelon viser derfor en fejl for en gæst.
  Brug kun kort uden skabeloner på gæsternes dashboards.
- Se navne på husets øvrige entiteter, enheder, områder, etager og etiketter.
  Listerne indeholder kun gæstens egne.
- Læse Home Assistants notifikationer. En gæst har ingen.
- Åbne andre dashboards, logbogen for hele huset, energi- og mediesiderne, Assist eller indkøbslisten.
- Køre **scripts** eller andre tjenester, som Home Assistant ikke selv kontrollerer (fx `notify`, MQTT og shell-kommandoer).
  Vil du lade gæster køre et bestemt script, så tilføj scriptet under opholdets **Extra entities**.
- Bruge appen **Home Assistant Companion**. Gæster skal bruge en browser.
- Oprette adgangsnøgler (tokens) eller ændre andet på profilen end sprog, tema og egen adgangskode.

**Det, en gæst stadig kan se:**
husets navn, placering, tidszone og Home Assistant-version, navnene på de installerede integrationer, temaer, adresserne på egne kort (custom cards) og opsætningen af de dashboards, du har valgt til opholdet.
Står der entiteter på et valgt dashboard, som gæsten ikke har adgang til, kan gæsten se deres navne, men hverken tilstand eller styring.

**Det skal du vide om gæstevagten:**

- Den er kontrolleret mod Home Assistant **2026.12.1**.
  Kør testene igen efter hver opgradering af Home Assistant (se `TESTING.md`), for en ny version kan indeholde nye kommandoer.
  Nye kommandoer er afvist for gæster fra start.
- Den er en del af integrationen.
  Mens integrationen genindlæses (et øjeblik), eller hvis den ikke kan starte, er vagten slået fra, og kun Home Assistants egne rettigheder gælder.
- Slår du integrationen fra (**Disable**), fjernes al gæsteadgang først.
- En tilknyttet bruger, der havde en browser åben, før opholdet startede, bliver begrænset med det samme.
  Det, browseren allerede havde bedt om (fx notifikationer), bliver stille.

## 6. Redigér ét ophold

Hver booking står som et **ophold** under integrationen.
Vælg **Edit stay** for at ændre netop det ophold:
antal gæstelogins, **eksisterende brugere der skal tilknyttes**, områder, dashboards, forskydninger og en fast dørkode.
Et ophold, der ikke findes i Airbnb, tilføjer du med **Add stay**.

Tilknyttede brugere (kun ikke-administratorer) bliver begrænset til opholdets gruppe, mens opholdet er aktivt, og sat tilbage bagefter.
En bruger kan kun være tilknyttet **ét ophold ad gangen**.
Formularen afviser en bruger, der allerede er tilknyttet et ophold i samme periode.

Sletter du et ophold, fjernes brugere, gruppe og dørkode med det samme.
En slettet Airbnb-booking oprettes ikke igen, så længe den står i kalenderen.

### Når en booking forsvinder fra kalenderen

Remote Calendar henter Airbnb-kalenderen cirka én gang i døgnet.
En enkelt fejlhentning kan derfor få en booking til at se væk ud i mange timer.
Et ophold fjernes først, når bookingen har manglet i **tre aflæsninger** (højst én tælles pr. 15 minutter) **og i mindst 24 timer**.
Kommer bookingen tilbage inden da, er intet sket, og dine rettelser på opholdet er bevaret.

Forsvinder bookingen for gæster, der **er i huset**, får du en notifikation i Home Assistant.
Gæsterne beholder adgangen: indtil bookingen har været væk i 24 timer, eller så længe hele kalenderen er tom (en tom kalender kan være en fejl).
**Slet opholdet**, hvis adgangen skal fjernes med det samme.

## 7. Invitation til gæsten

Hvert ophold har et personligt link, hvor gæsten selv opretter ekstra brugere til dem, de rejser med.
Brugerne får præcis samme områder og dashboards som opholdet, og de slettes, når opholdet slutter.
Linket virker kun, mens adgangen er åben, og sendes til din notify-tjeneste, når adgangen starter.

- Antal brugere pr. ophold: **Configure → Calendar, times and offsets → Logins a guest can create themselves** (0 slår det fra).
- Mail til gæsten: Airbnb deler ikke gæstens e-mail, så skriv den på opholdet under **Edit stay → Guest e-mail**.
  Det kræver, at **SMTP**-integrationen er sat op under **Settings → Devices & services**.
  Knappen **Send invitation** på opholdet sender mailen igen.
- Uden SMTP eller uden e-mail får kun din notify-tjeneste linket, og du sender det selv.
- Linket bruger Home Assistants **https**-adresse, hvis der er en.
  Findes der kun en http-adresse, virker linket stadig, men adgangskoderne sendes ukrypteret, og det står i beskeden til dig.
  Giv Home Assistant en https-adresse under **Settings → System → Network**.

## 8. Beskeder til dig

**Configure → Messages**: skriv notify-tjenesten til **din egen telefon**, fx `notify.mobile_app_din_telefon`.
Det er den eneste, der får logins, dørkode og invitationslink.

- `notify.notify`, `notify.persistent_notification` og andre mål, der når alle, bliver afvist.
- Formularen kan ikke genkende en notify-gruppe, du selv har lavet.
  Indeholder gruppen en andens telefon, får de også logins og dørkode.
- Kan beskeden ikke sendes, står det i notifikationen, og integrationen prøver igen med længere og længere pauser.
  En adgangskode, der aldrig nåede frem, kan ikke læses igen.
  Derfor får de logins **nye adgangskoder**, når det lykkes, og de sendes sammen med dørkoden.

## 9. Dørkode (valgfrit)

Bruger du Danalocks egen Airbnb-integration, så lad **Door codes** stå tomt. Så sætter Airbnb og Danalock koden selv.

**Configure → Door codes**: vælg låsen.
Z-Wave JS-, ZHA- og Matter-låse virker direkte.
Koden skrives, når adgangen åbner, og slettes, når den lukker.

Svarer en lås ikke, prøves kun den lås igen: efter 1 minut, så 2, 4, 8 og så videre, højst én gang i timen.
Så tømmer en lås uden forbindelse ikke sit batteri.
Tjenesten `airbnb_guests.refresh` og knappen **Reset credentials** prøver alle låse med det samme.
Kan en kode ikke slettes, huskes det, og der prøves igen, også efter at opholdet er væk.

### Scripts til andre låse

Til andre låse vælger du to scripts.
*Set*-scriptet får `lock_entity`, `slot`, `code` og `name`.
*Clear*-scriptet får `lock_entity` og `slot`.
Fejler scriptet, regner integrationen koden som ikke skrevet og prøver igen senere.

Gæster kan ikke køre scripts.
Men alle andre brugere i huset kan køre ethvert script, også disse to, og Home Assistant kontrollerer ikke, hvem der kalder et script.
Lad derfor de to scripts afvise et kald, der kommer fra en bruger.
Integrationen kalder dem som Home Assistant selv, uden bruger, så `context.user_id` er tom for dens kald og udfyldt for alle andres:

```yaml
script:
  guest_set_code:
    sequence:
      - condition: template
        value_template: "{{ context.user_id is none }}"
      - action: din_laas.set_code # det, din lås kræver
        data:
          entity_id: "{{ lock_entity }}"
          slot: "{{ slot }}"
          code: "{{ code }}"
  guest_clear_code:
    sequence:
      - condition: template
        value_template: "{{ context.user_id is none }}"
      - action: din_laas.clear_code
        data:
          entity_id: "{{ lock_entity }}"
          slot: "{{ slot }}"
```

Med den betingelse gør scriptene heller ikke noget, når du selv kører dem fra script-editoren eller Developer tools.
Test dem i stedet med et manuelt ophold (se nedenfor).

## 10. Første test uden rigtige gæster

1. Tryk **Add stay**. Giv det et navn, og sæt ankomst til om et par minutter og afrejse til om en time.
2. Vælg ét testområde og ét dashboard.
3. Når adgangen åbner, får din telefon brugernavn, adgangskode, invitationslink og eventuel dørkode (vælg først notify-tjenesten under **Configure → Messages**).
4. Log ind med den bruger i et privat browservindue. Kontrollér, at kun testområdets entiteter kan styres.
5. Åbn invitationslinket i et privat vindue, opret en ekstra bruger, og log ind med den.
6. Slet opholdet. Brugeren, gruppen og dørkoden forsvinder med det samme.

## Kendte forbehold

- Rettighederne (hvilke entiteter gæsten kan se og styre) håndhæves af Home Assistant selv.
  Alt det øvrige håndhæves af gæstevagten (se afsnit 5).
- Dørlåse er kun testet mod simulerede tjenester, ikke mod en fysisk lås.
- Home Assistant skal køre, når et ophold slutter. Efter en genstart rydder integrationen op i det, der er overskredet.
  Hvert login og hver kode gemmes i samme øjeblik, det oprettes, så en genstart midt i arbejdet mister intet.
- Adgangskoder sendes kun til din notify-tjeneste, da opholdet starter. De står aldrig i Home Assistants notifikationer. Tryk **Reset credentials** på opholdet for nye.
  Brugere, gæsten selv har oprettet via invitationslinket, slettes samtidig og oprettes igen via det nye link.
  Den nye dørkode er altid tilfældig, også når koder normalt kommer fra telefonnummeret.
- Gæsters navne, brugernavne og e-mailadresser skrives ikke i Home Assistants log.
  Loggen nævner et ophold ved dets datoer.

## Opdatering, deaktivering og afinstallation

Ved opdatering erstattes kun `custom_components/airbnb_guests`, hvorefter Home Assistant genstartes.
Ophold, logins og koder bevares.

Efter opdatering fra 0.3.0:

- Tjek **Configure → Messages**. `notify.notify` og andre fælles mål bruges ikke længere. Vælg din egen telefon.
- Bruger gæsterne et dashboard med et Markdown-kort eller et andet kort med skabelon, så udskift kortet.
- Bruger du de to dørkode-scripts, så tilføj betingelsen fra afsnit 9.

Slår du integrationen fra (**Disable**), fjernes alle gæstelogins og dørkoder med det samme.
Opholdene og deres indstillinger bevares, og når du slår den til igen, oprettes adgangen på ny med nye adgangskoder og ny kode.
En genindlæsning eller en genstart af Home Assistant fjerner intet.

Hvis du sletter integrationen under **Devices & services**, fjernes alle logins, grupper og dørkoder, den har lavet.

Kan en dørkode ikke fjernes fra en lås i det øjeblik (låsen svarer ikke), får du en notifikation med låsens navn og kodepladsens nummer.
Integrationen prøver igen, når den slås til eller sættes op igen. Slet indtil da selv koden på låsen.
