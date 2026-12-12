# Testplan: crew, intercom og kamera-feeds

Godkjenningstest for crew-oppsettet: produksjon, personlige sider, intercom (direkte og via talk-bridgen),
mobilkamera og gjest via WHIP, og opprydding. Kjør hele planen før en Obcell tas i bruk og etter endringer i
`roles/crew`, `roles/intercom` eller `roles/openlive`.

**Aldri** gå på lufta med cellen som del av testen (CLAUDE.md, regel 1). Planen bruker bare web og WebRTC.

## Forutsetninger

- `ansible-playbook verify.yml --limit <obcell>` er grønn.
- En nettleser **med H.264**: ekte Chrome, Safari eller en mobil. Playwrights egen Chromium har ikke H.264, og Strom
  stenger WHIP-økten etter 10 s uten video ("nothing arriving from the publisher").
- For de automatiserte delene: Docker på boksen (`tests/browser/run.sh`, se under).
- To enheter: én operatør (PC, innlogget) og én «crew»-mobil (gjerne på mobilnett, for tunneltestene).
- Hodetelefoner til intercomtestene.

## Testtilfeller

| ID | Test | Steg | Forventet |
|---|---|---|---|
| C1 | Quick production | Crew → Quick production: navn, linjene «Talkback, Production», roster med `camera phone`, `director`, `guest`; Go live | Produksjonen blir *active* innen ~30 s; ingen feilmelding; alle tre har personlig side |
| C2 | Intercom opprettet | Intercom-appen (:8443) | Produksjon med samme navn og linjene Talkback og Production |
| C3 | Personlig side (LAN/tailnet) | Åpne regissørens side | Kort for Studio, Intercom (knapp per linje + «All lines»), OwnTracks |
| C4 | Intercom direkte | Trykk «Talkback» på personlig side, skriv navnet, Join | Navnet står **én gang** som aktiv deltaker på linjen; lyd begge veier med en annen deltaker |
| C5 | Talkback via tunnelen | Åpne den offentlige lenken på mobilnett, velg linje, trykk mikrofonknappen | «Mic ON»; personen vises som «Navn - remote» i Intercom; lyd begge veier |
| C6 | Mobilkamera | Kameraets personlige side → «Open the camera page» → Go live | «You are live» står stabilt i minst 2 min; bildet vises i Studio på riktig mikserinngang |
| C7 | Gjest | Gjestens lenke → Go live | Som C6, på gjestens inngang; retur-feed spilles av |
| C8 | Programutgang | Studio: klipp til kamera og gjest | Program og multiview viser bildet (1280×720, 30 fps) |
| C9 | Fjern person under samtale | Mens C5 pågår: Crew → fjern personen | Talkback stopper innen få sekunder; crew-loggen viser «talk revoked»; lenken slutter å virke |
| C10 | Stopp og start | Stop, så Go live igjen | Gjeste- og kameralenkene virker igjen (nye invitasjoner); intercom uendret |
| C11 | Lang kjøring | La produksjonen stå live i 15 min **uten** Studio åpen, med kamera på | Produksjonen forblir active |
| C12b | Brutte talk-økter | Åpne talkback på samme lenke, lukk fanen uten å legge på, tre ganger; vent 30 s; prøv igjen | Fjerde forsøk kobler til (ingen «too many open talk sessions») |
| C12 | Avslutt | Crew → End | Borte fra Open Live, Intercom og crew, også programfeeden (Open Live-output) og senderne; ingen talk-økter igjen på bridgen (`curl 127.0.0.1:9106/status`) eller sendere (`curl 127.0.0.1:9108/status`) |
| C13 | Agent (MCP) | `quick_production`, `list_productions`, `set_sender`, `end_production` fra en MCP-klient | Samme resultat som C1 og C12; `list_productions` viser innsjekk og sendere, aldri strømnøkler |
| C14 | Innsjekk | Send lenkene med «Copy all links» eller «QR sheet»; hver person åpner siden sin, starter kamera eller talkback og setter opp OwnTracks | Check-in-kolonnen blir grønn per person uten omlasting; produksjonen viser «n/m checked in»; `obcell crew` viser det samme |
| C15 | Programfeed (pull) | Go live; åpne URL-en under Signal out → «Pull the program feed» i VLC eller ffplay på LAN/tailnet, to mottakere samtidig | Bilde og lyd hos begge (H.264 1280×720, 30 fps, AAC) |
| C16 | Sender til YouTube | Signal out → YouTube, lim inn strømnøkkelen, Start | «sending» i panelet; strømmen vises i YouTube Studio innen ~30 s |
| C17 | Sender til SRT og RTMP | Signal out → «SRT receiver» og «RTMP(S) server» mot hver sin mottaker | «sending»; mottakerne får bilde og lyd |
| C18 | Mottaker faller ut | Mens C16/C17 går: stopp én mottaker (avslutt strømmen i YouTube eller OBS) | Bare den senderen viser «retrying» og kobler seg på igjen når mottakeren er tilbake; produksjonen, programfeeden og de andre senderne går uforstyrret |
| C19 | Stopp og start med sendere | Stop og Go live, fra crew og fra Studio | Senderne stopper og starter igjen av seg selv innen ~10 s |

Godkjent når alle tilfellene består på både LAN/tailnet og via tunnelen der det er relevant (C5, C6, C7, C14).

## Resultat 2026-12-04 (dev-boksen, automatisert med headless Chrome, falskt kamera og falsk mikrofon)

| ID | Resultat | Merknad |
|---|---|---|
| C1 | ✅ | `zz-testplan` active etter ~5 s |
| C2 | ✅ | Intercom-produksjon 10 med begge linjene |
| C3 | ✅ | |
| C4 | ⚠️ | Lyd og deltakelse virker, men personen ble meldt på **to ganger** (F1) |
| C5 | ✅ | Bridge-økt `connected`, `talking: true`; «Test Regi - remote» på linjen |
| C6 | ✅ | Live i 30 s med 1280×720-video inn i Strom (med Chrome; Chromium faller etter 10 s, se forutsetninger) |
| C7 | ✅ | Stabil i 30 s, video og lyd inn |
| C8 | ✅ | WHEP på program og multiview: 1280×720, 30 fps, frames teller jevnt |
| C9 | ✅ | Både etablert økt («talk revoked 1 session») og økt under oppsett (lukket, klienten får 404) |
| C10 | ✅ | |
| C11 | ❌ | Open Live slo av produksjonen etter 5 min uten Studio, mens kameraet var live (F2) |
| C12 | ✅ | Open Live 404, Intercom borte, crew og `talks` tomme, Strom-flow slettet |
| C13 | – | Ikke kjørt i dag (dekket 2026-12-03, task 020) |

Ikke testet automatisk: lyd faktisk hørbar hos mottaker (krever mennesker), SRT-kamera, OwnTracks, ekte mobil.

## Funn og status

| # | Alvor | Funn | Status |
|---|---|---|---|
| F1 | Middels | **Dobbel påmelding i Intercom** første gang en lenke åpnes uten lagret navn: Join-skjemaet melder på linjen, og auto-join fyrer i tillegg når navnet lagres, før skjemaets anrop står i `calls` (`calls-page.tsx`) | **Fikset** med lokal patch (`roles/intercom/files/patches/intercom-frontend-no-double-join.patch`): auto-join hopper over linjen skjemaet tar. «All lines» melder fortsatt på resten |
| F2 | **Høy** | **Open Live sin idle-watchdog slo av en produksjon etter 5 min uten Studio åpen**, selv med kameraer live | **Fikset**: `openlive_idle_timeout_sec: 43200` (12 t) → `IDLE_TIMEOUT_SEC` |
| F3 | Middels | Crew beholdt talk-økter som bridgen alt hadde ryddet (lukket fane, mistet nett); etter tre slike fikk lenken 429 til crew ble startet på nytt | **Fikset**: ved grensen spør crew bridgens `/status` og glemmer døde økter |
| F4 | Lav | Crew-API `POST /api/live` uten `on` **stoppet** produksjonen i stillhet | **Fikset**: `on` må være «1» eller «0», ellers 400 |
| F5 | Lav | Én av tre H.264-koderblokker i hver Strom-flow (`vah264enc`, VA-API) feiler på hver frame (~30 loggfeil/s). Program og multiview virker | Åpen: finne hvilken utgang (trolig strøm/opptak) |
| F6 | Lav | Open Live sin watchdog prøver hvert minutt å slå av produksjoner som er slettet («Failed to deactivate … deleted») | Åpen, oppstrøms; ufarlig støy |
| F7 | Lav | Intercom-manageren tillater 10 long-poll-kall i minuttet per IP mot deltakerlisten. Med mange linjer og mange som kobler til samtidig (eller mange bak samme NAT) får klienten 429 og listen henger litt etter; appen prøver igjen selv | Åpen, oppstrøms |

## Etter fiksene (2026-12-04, `zz-testplan2`)

| Test | Resultat |
|---|---|
| F1: første besøk på «All lines» (to linjer) i ny nettleser | ✅ Navnet én gang på hver linje |
| F2: produksjon live uten Studio | ✅ Fortsatt active etter mer enn 5 min |
| F3: tre brutte talk-økter, så en fjerde | ✅ Fjerde kobler til («Mic ON»); de døde radene er ryddet |
| F4: `POST /api/live` uten `on` | ✅ 400 med forklaring; produksjonen fortsatt active |
| Program-WHEP | ✅ Frames teller jevnt |

## Produsentens arbeidsflyt (gjennomgang 2026-12-12)

Fra produsenten setter seg ved terminalen til alt er meldt inn, uten radiodelen:

1. **Crew → Quick production:** navn, linjer og roster i ett skjema; produksjonen er live etter ~8 s, med programfeed.
2. **Send lenkene:** «Copy all links» (én linje per person, til en gruppechat) eller «QR sheet» (alle kodene på én side, på
   skjerm eller papir). Med tunnelen virker lenkene fra hvilket som helst nett.
3. **Crew melder seg på:** mobilkamera og gjest via tunnelen (WHIP), talkback via tunnelen (talk-bridgen) eller Intercom-appen
   på LAN/tailnet, OwnTracks via tunnelen.
4. **Følg innsjekken:** Check-in-kolonnen (side, feed, intercom, kart) og «n/m checked in»; i et skall `obcell crew`.
5. **Signal out:** hent programfeeden over SRT, eller start sendere (YouTube, RTMP(S), SRT push), også mens det er live.
6. **End:** alt ryddes, også programfeed og sendere.

### Resultat 2026-12-12 (dev-boksen, `zz-producer-walk`: mobilkamera, gjest, regissør, lyd)

| ID | Resultat | Merknad |
|---|---|---|
| C1 | ✅ | active etter ~8 s, programfeed på SRT :9010 |
| C4 | ✅ | Lyd (Tor Lie) i Intercom-appen over tailnet, én gang per linje (F1 holder) |
| C5 | ✅ | Regissør og kameraoperatør via tunnelen: `connected`, `talking: true` |
| C6, C7 | ✅ | Mobilkamera og gjest via tunnelen, «ON AIR» stabilt |
| OwnTracks | ✅ | Posisjon postet via tunnelen kommer på kartet; feil token gir 404 |
| C14 | ✅ | 4/4 innsjekket: alle sider åpnet, begge feeds, tre på Intercom (to via talk-bridgen, én direkte), fire på kartet |
| C15 | ✅ | To mottakere samtidig, 30 fps hver; keyframe hvert 2. s (godt nok for YouTube) |
| C16 | – | Ikke kjørt (krever en ekte YouTube-nøkkel); samme vei er testet med RTMP mot en lokal mottaker |
| C17 | ✅ | RTMP mot lokal ffmpeg-mottaker og SRT push mot lokal mottaker, begge «sending» |
| C18 | ✅ | RTMP-mottakeren drept midt i: den senderen fikk «Broken pipe», prøvde igjen og sendte igjen; SRT push uten avbrudd; 0 pipeline-feil i Strom; produksjonen active |
| C19 | ✅ | Stopp fra Open Live-API-et (som Studio): senderne stoppet innen 10 s; Go live: tilbake |
| C12 | ✅ | Open Live 404, ingen outputs, ingen sendere, `talks` og crew-tabellene tomme |
| Offentlig | ✅ | `/crew/sheet/…`, `/crew/api/cells`, `/crew/api/state` og POST-ene gir 404 via tunnelen; senders-API-et svarer bare på 127.0.0.1 |

### Funn fra gjennomgangen

| # | Alvor | Funn | Status |
|---|---|---|---|
| F8 | **Høy** | Strom sin RTMP-output (Open Live-output av typen rtmp) stopper **hele** pipelinen når plattformen kobler fra: program, multiview og alle andre outputs stopper, mens Open Live fortsatt sier active | **Unngått:** senders-containeren (én ffmpeg per mål) henter programfeeden; Open Live sine RTMP-outputs brukes ikke. Kandidat til oppstrømsrapport |
| F9 | **Høy** | Open Live v0.8.0 gir Strom SRT-outputens passphrase kryptert; Strom avviser flowen, og produksjonen går ikke live i det hele tatt | **Fikset:** backport av oppstrøms v0.9.0-fiks (`open-live-srt-output-decrypt.patch`) |
| F10 | Middels | Produsenten så ikke hvem som hadde meldt seg: side åpnet, feed, intercom, kart | **Fikset:** innsjekk på dashbordet, i `obcell crew` og i `list_productions` |
| F11 | Middels | Ingen vei ut av boksen med signalet fra dashbordet | **Fikset:** programfeed (SRT pull) og sendere (YouTube, RTMP(S), SRT push) |
| F12 | Lav | Lenkene måtte sendes én og én («Page & QR») | **Fikset:** «Copy all links» og «QR sheet» |
| F13 | Lav | Dashbordet var bredere enn en mobilskjerm (402 px på 390) | **Fikset:** tabeller ruller inne i panelet |
| F14 | Lav | En output lagt til mens produksjonen er live, blir først med ved neste Go live (Open Live) | Dokumentert; panelet sier «Stop, then Go live». Programfeeden legges til før aktivering |

## Verktøy

`tests/browser/` kjører Playwright med Google Chrome (H.264) og falskt kamera og falsk mikrofon i Docker, med
host-nettverk. Skriptene beskriver argumentene sine øverst.

```bash
tests/browser/run.sh cam_live.py '<kamera- eller gjestelenke>' 30            # C6, C7
tests/browser/run.sh talk.py '<offentlig personlig side>' 1 talk.png 30        # C5, C9, C12b
tests/browser/run.sh ic_join.py '<https://<navn>:8443/calls?guest=1&lines=P:L>' 'Navn' ic.png 30   # C4
tests/browser/run.sh whep.py http://127.0.0.1:8080/whep/pgm-<id>               # C8
curl -s 127.0.0.1:9106/status                                                  # talk-bridgens økter
```

Når containeren ikke finner tailnet-navnet: `ADD_HOST=<navn>:<tailnet-IP> tests/browser/run.sh …`.

Programfeed og sendere (C15–C19):

```bash
obcell crew                                                                    # innsjekk, programfeed og sendere
curl -s 127.0.0.1:9108/status                                                  # sendernes tilstand (uten URL-er)
sudo docker run --rm --network host --entrypoint ffprobe openlive-rtmps-relay -v error \
  -show_entries stream=codec_name,width,height,r_frame_rate 'srt://127.0.0.1:<port>?mode=caller&passphrase=<passphrase>'
```

Et svart program (ingen kamera klippet inn) gir bare noen titalls kb/s; det er normalt.
