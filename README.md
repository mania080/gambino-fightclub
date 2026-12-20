# Fight club

Statistikk for Fight club i Gambino Mafia. Appen kobles til din egen konto og henter kamper, rating og annen informasjon om kontoen fra spillet. Alt vises på et dashbord i nettleseren.

Hver spiller kjører sin egen kopi, på sin egen PC eller server, med sin egen innlogging. Det er ingen felles tjeneste, og ingenting sendes noe annet sted enn til gambinomafia.no.

- **For spillere:** se [Installere og bruke appen](#for-spillere-installere-og-bruke-appen).
- **For utviklerne av Gambino Mafia:** første del forklarer nøyaktig hva appen sender til spillet, hvor ofte, og hva den aldri gjør.

---

## Kort fortalt

- **Appen leser bare.** Den gjør ingen handlinger i spillet: ingen kamper, trening, kriminalitet, kjøp, bud, reiser, drap, detektivsøk eller talentvalg. Spilleren gjør alt selv, i spillet.
- **Appen bruker spillerens egen innlogging.** Spilleren kopierer ett kall fra nettleseren («Copy as cURL»). Appen bruker cookie, CSRF-token, User-Agent og Referer fra det kallet.
- **Appen kjører hos spilleren.** Trafikken går fra spillerens egen maskin rett til gambinomafia.no. Innloggingen og dataene lagres bare der, og sendes ingen andre steder.
- **Trafikken har en fast grense.** Hele appen deler én kvote: minst 10 sekunder mellom to forespørsler, og høyst 20 forespørsler per 10 minutter. Det meste hentes bare mens spilleren har dashbordet åpent.
- **Appen stopper ved antibot.** Ved første tegn på antibot slutter appen helt å sende noe til spillet. Den varsler spilleren tydelig og starter aldri igjen av seg selv.

## Tempoet før og nå

Tempoet ble satt kraftig ned 19.12.2026, samtidig som antibot-vakten ble lagt til.

| | Før 19.12.2026 | Nå |
|---|---|---|
| Grense for hele appen | Ingen | Minst 10 s mellom forespørsler, høyst 20 per 10 min |
| Antibot | Bare Fight club-status stoppet, og bare når API-et svarte `ANTIBOT` | Alt stopper ved første tegn, med alarm. Starter aldri igjen av seg selv |
| Svar appen ikke kjenner igjen | Appen fortsatte | Appen stopper |
| Fight club-status, trening klar | Hvert ~12. s | Hvert 3. min |
| Fight club-status, kamp klar | Hvert 30. s | Hvert 2. min |
| Fight club-status, minste avstand | 2 s | 60 s |
| Fight club-status, dashbordet lukket | Hvert 10. min | Hvert 15. min |
| Min side | Hvert 15. s (minst 5 s mellom) | Hvert 3. min (minst 30 s mellom) |
| Sjekk av om spilleren sitter inne | Hvert 2. min | Hvert 10. min |
| Andre spillsider (firma, lotto osv.) | Hvert 5.–30. min, og én runde ved oppstart | Hvert 30.–60. min, bare med åpent dashbord |
| Auksjoner | Hvert 60. s, hvert 15. s de siste 30 min | Hvert 5. min, hvert 60. s de siste 30 min |
| Narkotikahandel, minste avstand | 5 s | 60 s |
| Live-strømmen | Åpen hele døgnet | Bare med åpent dashbord, og spilleren kan slå den av |

## Alle forespørsler appen gjør

Hver eneste forespørsel går gjennom samme funksjon (`_http` i `app/gm_sync.py`). Live-strømmen går gjennom kvotesjekken `_gate`. Begge sjekker stoppen og kvoten før noe sendes. Er kvoten brukt opp, sendes forespørselen ikke, og den aktuelle delen prøver igjen senere.

«Dashbordet åpent» betyr at spilleren har appens side åpen i nettleseren. Appen regner det som åpent i 2 minutter etter at siden er lukket.

| Hva | Kall | Dashbordet åpent | Dashbordet lukket |
|---|---|---|---|
| Fight club-status: rating, siste kamper, lobby og nedtellinger | `POST /api/fightClub/state` | Hvert 3. min, og hvert 2. min når kamp er klar. Hvert minutt hvis live-strømmen er nede uten at spilleren har slått den av. Også når live-strømmen melder `fightClubUpdate`, eller når pengene endrer seg. Aldri tettere enn hvert 60. s | Omtrent hvert 15. min |
| Kamphistorikk, 30 kamper per side | `POST /api/fightClub/history` `{page, matchId: 0}` | Bare ved første tilkobling, når spilleren selv ber om full synk, eller når alle de siste kampene var nye (et hull i historikken). Minst 10 s mellom sidene | Som til venstre |
| Live-strømmen | `GET /sse/LiveStream?ts=…&tabId=fightclub-xxxxxxxx` | Én tilkobling som står åpen. Lukkes rundt 2 min etter at dashbordet lukkes, og med en gang spilleren trykker «Stopp live». Etter et brudd venter appen omtrent 2–60 s før den kobler til igjen, og hver tilkobling teller i kvoten | Ingen |
| Min side: nedtellinger, menytellere, profil og achievements | `GET /?side=my_page` | Én gang etter oppstart, og så hvert 3. min mens live-strømmen er på. Også når en handling går fra klar til brukt, når spilleren blir sperret inne eller slipper ut, og når pengene på hånden går ned. Aldri tettere enn hvert 30. s | Ingen |
| FAQ og Wanted, for å vise kravene til achievements | `GET /?side=faq`, `GET /?side=wanted` | Høyst én gang i døgnet | Ingen |
| Firma, lotto | `GET /?side=firma`, `/?side=lotto` | Hvert 30. min, og like etter firmautbetaling eller lottotrekning | Ingen |
| Eiendeler, sesong, stemmer, poker | `GET /?side=assets`, `season`, `vote_for_us`, `poker` | Hvert 60. min | Ingen |
| Kulefabrikker | `GET /?side=buy_bullets` | Hvert 30. min, og etter reise | Ingen |
| Detektiv: pågående søk og søkehistorikk | `GET /?side=detective_search` | Hvert 30. min. Også når live-strømmen melder `standardDetectiveEvent`, og like etter at et pågående søk er ferdig | Ingen |
| Drap: dine drap og de 10 siste i spillet | `GET /?side=drap` | Hvert 30. min, og når drapstallet på Min side endrer seg | Ingen |
| Talenttreet, for å se om «Drap+» er valgt | `GET /api/talentTree/getTalentTrees` | Hver 6. time | Ingen |
| GM Hub-saker (bare for kontoer med tilgang) | `POST /api/trelloHub/getMyCards`, `POST /api/trelloHub/getDiscussionCards` | Hvert 30. min, og når varselboksene i sidemenyen endrer seg. Uten tilgang prøver appen igjen etter 6 timer | Ingen |
| Narkotikahandel: by og om alt er kjøpt | `GET /?side=drug_trafficking` | Første gang live-strømmen sender data etter oppstart, etter reise, og når pengene går ned i Medellin. Aldri tettere enn hvert 60. s | Ingen |
| Om spilleren sitter inne, og hvor | `GET` på Fight club-siden (adressen fra cURL-en, slik den var) | Hvert 10. min, bare mens live-strømmen sier at spilleren er sperret inne | Ingen |
| Auksjoner | `POST /api/auction/getAuctions` | Én gang etter oppstart. Ellers bare når det kan være aktive auksjoner (ifølge menytelleren, eller fordi appen vet om en som ikke er ferdig): hvert 5. min, og hvert 60. s de siste 30 min av en auksjon spilleren er med i | Hvert 30. min, og hvert 10. min de siste 30 min av en auksjon spilleren er med i |
| Nytt CSRF-token | `GET` på Fight club-siden | Bare når et API-kall svarer med HTTP 419, og da én gang | Som til venstre |

**Til sammen** blir det omtrent 8–12 forespørsler per 10 minutter med dashbordet åpent. Det er et anslag ut fra intervallene. Rett etter oppstart henter appen alle sidene for første gang, så de første minuttene når den grensen på 20 per 10 minutter. Grensen gjelder uansett, og det som ikke får plass, venter.

Med dashbordet lukket henter appen Fight club-status omtrent hvert 15. minutt. I tillegg henter den auksjonene hvis det kan være aktive auksjoner.

## Antibot-vakten

Koden ligger i `app/gm_sync.py`: `antibot_seen`, `_http`, `_gate`, `_antibot` og `resume_after_antibot`.

### Dette regnes som antibot

Hvert svar fra spillet sjekkes, også svar fra live-strømmen. Appen stopper ved:

- HTTP 429
- omdirigering til en adresse med «antibot»
- antibot-siden i HTML-en: `window.__antibotLockoutActive = true`, `name="submitAntibot"`, `class="antibot-v…"`, `<h1>Antibot</h1>` eller `api/antibot/`
- `ANTIBOT` i et JSON-svar, eller et felt om antibot med en sann verdi
- en hendelse i live-strømmen som har «antibot» i navnet, eller som har et antibot-felt med en sann verdi

Vanlige sider inneholder oversettelsene `shell.ANTIBOT_TITLE` og `ANTIBOT_COOLDOWN`. Derfor er ordet alene i en HTML-side ikke nok til at appen stopper.

### Dette skjer da

1. Appen slutter med en gang å sende noe til spillet. En åpen live-strøm lukkes med en gang, og alle planlagte hentinger avbrytes.
2. Stoppen lagres, så den gjelder også etter en omstart, og også om spilleren kobler kontoen fra og til igjen.
3. Siden som utløste stoppen lagres lokalt (`data/sider/antibot-*.html`), så den kan undersøkes senere.
4. Spilleren varsles:
   - et rødt felt øverst på alle sider i appen
   - alarmlyd, som gjentas hvert 2. minutt til spilleren har klikket på siden
   - fanetittelen «⚠ ANTIBOT»
   - varsel på skrivebordet

### Slik starter appen igjen

Bare spilleren kan starte appen igjen, og bare med knappen «Jeg har løst sjekken i spillet, start appen igjen» i det røde feltet. Først må spilleren bekrefte i et spørsmål at sjekken er løst i spillet. Appen venter så minst 30 sekunder før første forespørsel, og starter med tom kvote.

Knappen «Synk nå» virker ikke så lenge antibot-stoppen gjelder. Appen prøver aldri å løse antibot-sjekken selv.

### Andre ganger appen stopper

- **Et svar appen ikke kjenner igjen.** Det kan være Min side uten nedtellingene, eller et API-kall som svarer med en nettside i stedet for data. Appen stopper da all henting, viser et gult felt og lagrer siden lokalt. Spilleren starter igjen med «Synk nå».
- **Spilleren er logget ut.** Ved HTTP 401 eller 403, eller når API-et svarer med en nettside, stopper appen til spilleren limer inn en ny cURL.
- **Feil fra live-strømmen.** Ved `authFailed` holder appen strømmen av i 10 minutter, og ved `tooManyConnections` i 15 minutter.

## Slik ser forespørslene ut

- Appen sender `Cookie`, `User-Agent`, `X-CSRF-Token`, `Referer` og `Accept-Language` fra kallet spilleren kopierte. Forespørslene ser derfor ut som de kommer fra spillerens nettleser. Mangler User-Agent i cURL-en, brukes en vanlig Firefox-streng.
- Selve forespørslene sendes med Pythons `urllib`, med `Accept-Encoding: gzip, deflate`.
- Live-strømmen har en egen fane-id som begynner på `fightclub-` (i noen eldre installasjoner `homeserv-`). Den kan brukes til å skille appens strøm fra spillerens egne faner.
- Ventetidene varierer litt tilfeldig, for eksempel mellom 0,85 og 1,25 ganger intervallet, så hentingene ikke skjer på samme sekund.

## Det appen aldri gjør

- Den byr ikke på auksjoner. `api/auction/addBid` brukes ikke.
- Den starter ikke detektivsøk og organiserer ikke drap.
- Den endrer ikke talenter. Den leser bare talenttreet med `GET`.
- Den trener ikke, slåss ikke, reiser ikke, kjøper ikke og sender ikke meldinger.
- Den henter ikke handlingssidene med antibot-nøkkel (`k=`), som kriminalitet og utpressing. Nedtellingene leses fra Min side i stedet.
- Den leser ikke forum, chat eller innholdet i meldinger. Den viser bare antall nye meldinger.
- Den prøver aldri å løse eller gå rundt antibot-sjekken.

Dette kan sjekkes i koden. Alle kall til spillet ligger i `app/gm_sync.py`. `server.py`, `ocr.py` og `index.html` snakker ikke med spillet. Nettsiden har bare vanlige lenker til gambinomafia.no, og laster ikke inn bilder eller annet fra spillet.

## Kart over koden

| Fil | Hva den gjør |
|---|---|
| `app/gm_sync.py` | All kontakt med spillet. Kvote og stopp (`_gate`), forespørsler og antibot-sjekk (`_http`, `antibot_seen`, `_antibot`). Fight club (`sync_once`, `loop`), live-strømmen (`sse_loop`, `_sse_stream`, `_sse_event`), Min side (`_mypage_check`), andre sider (`EXTRA`, `_extra_tick`), FAQ (`_faq_check`), narkotikahandel (`_narko_check`), sperret inne (`_watch_confinement`) og auksjoner (`_auction_loop`, `_auction_fetch`) |
| `app/server.py` | Lokal webserver for dashbordet, med Pythons standardbibliotek og SQLite. Snakker ikke med spillet |
| `app/index.html` | Dashbordet i nettleseren. Snakker bare med den lokale serveren |
| `app/ocr.py` | Leser skjermbilder av kamper (Tesseract). Brukes ikke lenger av siden |
| `start.py`, `start.sh`, `Start Fight club.bat`, `Start Fight club.command` | Starter appen på en vanlig PC |
| `Dockerfile`, `docker-compose.yml` | Kjører appen på en server |

Kvoten står øverst i `app/gm_sync.py` (`REQ_MIN_GAP`, `REQ_MAX_10MIN`), sammen med intervallene for Fight club og Min side. De andre sidene har intervallene sine i `EXTRA`, og auksjonene i `AUC_EVERY*`.

Hvis dere har et tydeligere signal for antibot, for eksempel en egen statuskode eller et fast felt i JSON-svarene, kan vakten bruke det. Det samme gjelder hvis dere vil at appen skal spørre sjeldnere, eller la være å hente noe av dette.

---

# For spillere: installere og bruke appen

Alt kjører på din egen maskin. Ingenting sendes noe annet sted enn til gambinomafia.no.

## Før du begynner

Appen bruker innloggingen din og spør spillet av seg selv, men gjør aldri noe i spillet for deg. Spillets regler gjelder fortsatt, også §20 om bot.

Spør spillet om antibot-sjekk, stopper appen all henting med en gang og varsler deg. Sjekken må du likevel løse selv, i spillet, med en gang. Bruk appen på egen risiko.

## Oppsett, steg for steg

Gjør de fire stegene i rekkefølge. Det tar 5–10 minutter første gang.

### Steg 1: Last ned Fight club

Velg én av måtene.

**A. Som ZIP-fil (enklest)**
1. Gå til <https://github.com/mania080/gambino-fightclub>. Du trenger ikke å logge inn.
2. Trykk den grønne knappen **Code** og velg **Download ZIP**.
3. Pakk ut ZIP-filen der du vil ha programmet, for eksempel i Dokumenter. Windows: høyreklikk og velg **Pakk ut alle**. macOS og Linux: dobbeltklikk.

**B. Med Git**
1. Installer Git fra <https://git-scm.com/downloads> hvis du ikke har det.
2. Åpne et terminalvindu og kjør:
   ```
   git clone https://github.com/mania080/gambino-fightclub.git
   ```

### Steg 2: Installer Python

Fight club trenger **Python 3.9 eller nyere**. Sjekk først om du allerede har det, i et terminalvindu (Windows: **Ledetekst** eller **PowerShell**, macOS: **Terminal**):

| System | Kommando | Riktig svar |
|---|---|---|
| Windows | `py --version` | `Python 3.9` eller høyere |
| macOS / Linux | `python3 --version` | `Python 3.9` eller høyere |

Får du en feilmelding eller en lavere versjon: last ned og installer siste versjon fra **<https://www.python.org/downloads/>**. Siden har installasjonsprogram for Windows og macOS, og lenker til instruksjoner for Linux.

- **Windows:** kryss av for **Add python.exe to PATH** nederst i det første vinduet i installasjonen.
- **macOS:** åpne den nedlastede `.pkg`-filen og følg stegene.

Startskriptet viser deg også til den siden hvis Python mangler.

### Steg 3: Start Fight club

Åpne mappen du lastet ned i steg 1.

| System | Slik starter du |
|---|---|
| **Windows** | Dobbeltklikk `Start Fight club.bat`. Advarer Windows om ukjent program, velger du **Mer informasjon** og så **Kjør likevel**. |
| **macOS** | Høyreklikk `Start Fight club.command` og velg **Åpne**, og bekreft med **Åpne**. Fra neste gang holder det å dobbeltklikke. |
| **Linux** | Åpne et terminalvindu i mappen og kjør `sh start.sh`. |

Virker ikke det, kan du starte det samme fra et terminalvindu i mappen på alle systemer:

```
python3 start.py        (macOS / Linux)
py start.py             (Windows)
```

Første gang lager skriptet et eget Python-miljø i mappen `.venv` og laster ned to pakker (Pillow og tzdata). Ingenting annet på maskinen endres. Etterpå åpnes **<http://localhost:8090>** i nettleseren.

Vinduet som åpnes må stå åpent mens du bruker siden. Lukk det, eller trykk Ctrl+C, for å stoppe.

### Steg 4: Koble til kontoen din

Fight club bruker innloggingen din fra nettleseren for å lese tallene dine. Den leser bare, og trykker aldri på noe i spillet for deg.

1. Logg inn på gambinomafia.no og åpne **Fight club** i spillet.
2. Trykk **F12** (macOS: **Cmd + Alt + I**) for å åpne utviklerverktøyene, og velg fanen **Nettverk** / **Network**.
3. Last inn siden på nytt (**F5**, macOS: **Cmd + R**).
4. Skriv `fightClub` i filterfeltet. Høyreklikk på raden **state**, og velg:
   - **Firefox:** **Kopier verdi** → **Kopier som cURL**. På Windows virker både «(Windows)» og «(POSIX)».
   - **Chrome / Edge:** **Copy** → **Copy as cURL (bash)**.
5. Gå tilbake til Fight club på `localhost:8090`, åpne **Innstillinger**, lim inn og trykk **Koble til**.

Innloggingen lagres bare i mappen `data/` på din egen maskin. Logger du ut av spillet, slutter hentingen, og du kobler til på nytt på samme måte.

## Live-strømmen

Mens dashbordet er åpent, lytter appen på spillets live-strøm, slik spillet selv gjør i en fane. Knappen **Stopp live** / **Start live** øverst slår strømmen av og på. Valget huskes etter omstart. Med live av hentes Fight club like sjelden som før, men tallene fra spillet (penger, helse, handlinger klare) oppdateres ikke fortløpende.

## Hvis spillet ber om antibot-sjekk

Da stopper appen all henting fra spillet med en gang. Du får et rødt felt øverst, en alarmlyd og et varsel.

1. Gå til spillet og løs sjekken selv, med en gang.
2. Trykk **Jeg har løst sjekken i spillet, start appen igjen** i det røde feltet.

Appen starter aldri igjen av seg selv.

## Oppdatere

Dataene dine ligger i mappen `data/`. Den må du ta vare på.

- **Lastet ned som ZIP:** last ned ny ZIP og pakk den ut. Kopier mappen `data/` fra den gamle mappen over i den nye.
- **Med Git:** kjør `git pull` i mappen.

Start som vanlig etterpå.

## Valg ved oppstart

```
python3 start.py --lan          la andre på hjemmenettet åpne siden
python3 start.py --port 8091    bruk en annen port
python3 start.py --no-browser   ikke åpne nettleseren
```

(På Windows: `py` i stedet for `python3`.)

## Når noe ikke virker

| Melding / problem | Løsning |
|---|---|
| «Python 3 mangler» eller «trenger Python 3.9 eller nyere» | Steg 2 |
| «Port 8090 er i bruk» | Start med `--port 8091` og åpne `http://localhost:8091` |
| «Installasjonen feilet» | Første start må ha internett for å laste ned pakkene. Prøv igjen. |
| «mangler modulen venv» | Installer Python på nytt fra <https://www.python.org/downloads/> |
| Rødt felt: «⚠ ANTIBOT» | Se [Hvis spillet ber om antibot-sjekk](#hvis-spillet-ber-om-antibot-sjekk). |
| Gult felt: «Appen har stoppet all henting fra spillet» | Spillet svarte med noe appen ikke kjente igjen. Åpne spillet i nettleseren og sjekk at alt er normalt, og trykk så **Synk nå**. |
| Siden henter ikke lenger fra spillet | Du er logget ut av spillet. Koble til på nytt (steg 4). |

Kampene kan lastes ned som regneark fra `http://localhost:8090/api/export.csv`.

---

## På en server med Docker

Krever Docker med Compose, se <https://docs.docker.com/get-docker/>.

```
docker compose up -d --build
```

Åpne `http://<serverens-ip>:8090`. Dataene ligger i `data/` ved siden av `docker-compose.yml`.

| Variabel | Standard | Hva den gjør |
|---|---|---|
| `FC_PASSWORD` | tom | Passord for siden (bruk det hvis den skal nås utenfra) |
| `FC_TZ` | `Europe/Oslo` | Tidssone |
| `GM_INTERVAL` | `60` | Sekunder mellom henting av Fight club-status når dashbordet er åpent og live-strømmen er nede (med live: 3 ganger så lenge). Grensen på 20 forespørsler per 10 min gjelder uansett |
| `GM_INTERVAL_IDLE` | `900` | Sekunder mellom henting av Fight club-status når dashbordet er lukket |

## Lisens

MIT, se [LICENSE](LICENSE). Du kan bruke, endre og dele koden fritt, så lenge lisensteksten følger med. Koden leveres som den er, uten garanti.
