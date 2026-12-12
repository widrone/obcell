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
| C12 | Avslutt | Crew → End | Borte fra Open Live, Intercom og crew; ingen talk-økter igjen på bridgen (`curl 127.0.0.1:9106/status`) |
| C13 | Agent (MCP) | `quick_production`, `list_productions`, `end_production` fra en MCP-klient | Samme resultat som C1 og C12 |

Godkjent når alle tilfellene består på både LAN/tailnet og via tunnelen der det er relevant (C5, C6, C7).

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
