# Rain Alert – Automata csapadékriasztó (AI-asszisztált fejlesztési esettanulmány)

Egy költségmentes, szerver nélküli (serverless) időjárás-figyelő és Telegram-bot, amely a következő 2,5 óra 15 perces csapadékadatait elemzi, riasztási küszöbérték átlépésekor HTML-formázott értesítést küld, és támogatja a kétirányú státuszlekérdezést (`status`, `forecast`).

## Miért készült ez a projekt?

Az eredeti folyamat **n8n Cloud** környezetben futott. A projekt célja a havi üzemeltetési költségek teljes nullázása és egy **karbantartható, külső Python-függőségektől mentes** megoldás kialakítása volt GitHub Actions + cron-job.org alapon.

## AI-alkalmazási és fejlesztési módszertan

Ez a repó tudatosan egy **AI-asszisztált mérnöki munkafolyamat** eredménye:

* **Saját szerepem (rendszerszervező, specifikáció, kritikai audit, üzemeltetés):** az üzleti és működési követelmények meghatározása, az architektúra kiválasztása, a költségoptimalizálás, a biztonsági szempontok kikényszerítése és az iteratív tesztelés.
* **AI szerepe (kódgenerálás, refaktorálás):** a Python-implementáció és a hibatűrő peremesetek gyors előállítása.
* **Iteratív Actor–Critic finomítás (`v3.1 → v3.4`):** több egymást követő kritikai felülvizsgálati kör során kerültek javításra a valós üzemeltetési és megjelenítési peremesetek:
  * kerekítési összhang (`ROUND_HALF_UP`) a riasztási logika és a megjelenített mátrix között,
  * mobilképernyőn is törés- és csúszásmentes, egyoszlopos 15 perces csapadékmátrix (emoji a sor végén),
  * célzott HTML → sima szöveg fallback kizárólag Telegram HTML-entitás (`400`) hibák esetén,
  * típusbiztos `state.json` beolvasás és `mask_secret()` alapú naplóvédelem.

## Architektúra és működés

```text
cron-job.org (HTTP POST / workflow_dispatch)
        │
        ▼
GitHub Actions (ubuntu-latest, Python 3.12, csak stdlib)
        ├── Open-Meteo API (minutely_15, következő 2,5 óra / 10 időszelet)
        ├── Telegram Bot API (HTML kártyák + getUpdates parancskezelés)
        └── state.json (állapot, cooldown, hiba- és helyreálláskövetés)
```

### Főbb technikai döntések

* **Nincs külső függőség:** kizárólag a Python standard library-re épül (`urllib`, `json`, `decimal`, `zoneinfo`, `html`, `re`).
* **Költségoptimalizálás:** az n8n Cloud kiváltása után a `rain-alert` repó **Public** láthatóságra került, így a `cron-job.org` által indított `workflow_dispatch` futások nem terhelik a havi 2 000 perces privát GitHub Actions keretet.
* **Állapotkezelés és zajcsökkentés (`state.json`):**
  * 1 órás cooldown az ismétlődő esőriasztások ellen,
  * 3 egymást követő API-hiba után leállás-értesítés, 3 sikeres futás után helyreállás-jelzés,
  * külön `errorHandlerState` ág futásidejű hibákra (1 órás emlékeztető-korláttal).
* **Kétirányú Telegram-vezérlés:**
  * `status` – rendszerállapot, legutóbbi előrejelzés, aktív cooldown és API/Telegram diagnosztika,
  * `forecast` – azonnali, friss Open-Meteo lekérdezés és 15 perces bontás (időablakon kívül is).
* **Biztonság:** minden érzékeny és személyes adat (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `LATITUDE`, `LONGITUDE`) GitHub Secrets-ben tárolódik, a token pedig a hibaüzenetekből és naplókból automatikusan maszkolásra kerül (`***`).
* **Tesztelhetőség:** a `DRY_RUN=true` és `FORCE_RUN=true` környezeti változókkal éles Telegram-küldés és `state.json`-módosítás nélkül, időablakon kívül is ellenőrizhető a kimenet.

## Riasztási küszöbök és kártyaformátum

* **Riasztási feltétel:** `max_per_15min >= 0.02 mm` vagy `total_window (2,5 óra) >= 0.20 mm`
* **Fokozatok:**
  1. `1. fokozat` – Mérsékelt, áztató eső
  2. `2. fokozat` – Erős eső / intenzív zápor (`≥ 1.5 mm / 15 perc` vagy `≥ 6 mm / 2,5 óra`)
  3. `3. fokozat` – Felhőszakadás / viharos eső (`≥ 3.0 mm / 15 perc` vagy `≥ 12 mm / 2,5 óra`)

### Példa a 15 perces esőmátrixra Telegramon

```text
15:45   0.00 mm  ⬜
16:00   0.01 mm  ▫️
16:15   0.05 mm  🟦
16:30   0.45 mm  🌦️
16:45   1.60 mm  🌧️
```

*⬜ 0  ▫️ <0.02  🟦 0.02–0.29  🌦️ 0.3–1.49  🌧️ 1.5–2.99  ⛈️ ≥3.0 mm*

## Beállítás (saját használatra)

1. Hozz létre egy Telegram-botot (`@BotFather`), és szerezd be a `chat_id`-t.
2. Add meg a repó **Settings → Secrets and variables → Actions** alatt a következő secret-eket (idézőjel nélkül, koordináták esetén tizedesponttal):
   * `TELEGRAM_BOT_TOKEN`
   * `TELEGRAM_CHAT_ID`
   * `LATITUDE`
   * `LONGITUDE`
3. Állíts be egy külső ütemezőt (pl. `cron-job.org`) a GitHub `workflow_dispatch` végpont hívására a `.github/workflows/rain-alert.yml` workflow-hoz.

## Helyi / száraz tesztelés

```bash
DRY_RUN=true FORCE_RUN=true LATITUDE=47.4979 LONGITUDE=19.0402 python rain_alert.py
```

---

*Megjegyzés: A projekt jelenleg éles, napi használatban lévő személyes automatizmus.*

---

# Rain Alert – Automated Precipitation Alert (AI-Assisted Development Case Study)

A free, serverless weather monitor and Telegram bot that analyzes 15-minute precipitation forecasts for the next 2.5 hours, sends HTML-formatted alerts when thresholds are exceeded, and supports two-way status queries (`status`, `forecast`).

## Why Was This Project Built?

The original workflow ran on **n8n Cloud**. The goal was to eliminate monthly operating costs completely and build a **maintainable, zero-dependency Python solution** powered by GitHub Actions and cron-job.org.

## AI Application and Development Methodology

This repository is intentionally the result of an **AI-assisted engineering workflow**:

* **My role (systems design, specification, critical audit, operations):** defining business and operational requirements, selecting the architecture, optimizing costs, enforcing security practices, and running iterative tests.
* **AI role (code generation, refactoring):** rapidly producing the Python implementation and fault-tolerant edge-case handling.
* **Iterative Actor–Critic refinement (`v3.1 → v3.4`):** multiple consecutive critical review cycles resolved real-world operational and display edge cases:
  * rounding consistency (`ROUND_HALF_UP`) between alert logic and the rendered matrix,
  * a single-column, mobile-friendly 15-minute precipitation matrix that avoids wrapping and misalignment (emoji placed at the end of each row),
  * targeted HTML → plain-text fallback strictly for Telegram HTML entity parse errors (`400`),
  * type-safe `state.json` parsing and `mask_secret()` log protection.

## Architecture and Workflow

```text
cron-job.org (HTTP POST / workflow_dispatch)
        │
        ▼
GitHub Actions (ubuntu-latest, Python 3.12, stdlib only)
        ├── Open-Meteo API (minutely_15, next 2.5 hours / 10 time slots)
        ├── Telegram Bot API (HTML cards + getUpdates command handling)
        └── state.json (state, cooldown, error and recovery tracking)
```

### Key Technical Decisions

* **Zero external dependencies:** built exclusively on the Python standard library (`urllib`, `json`, `decimal`, `zoneinfo`, `html`, `re`).
* **Cost optimization:** after replacing n8n Cloud, the `rain-alert` repository was made **Public**, so `workflow_dispatch` runs triggered by `cron-job.org` do not consume the 2,000-minute monthly private GitHub Actions quota.
* **State management and noise reduction (`state.json`):**
  * 1-hour cooldown to prevent repeated rain alerts,
  * outage alert after 3 consecutive API failures, and recovery notice after 3 consecutive successes,
  * separate `errorHandlerState` branch for runtime errors (with a 1-hour reminder limit).
* **Two-way Telegram control:**
  * `status` – system status, latest forecast, active cooldown, and API/Telegram diagnostics,
  * `forecast` – immediate, fresh Open-Meteo query with a 15-minute breakdown (works outside the scheduled window as well).
* **Security:** all sensitive and personal data (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `LATITUDE`, `LONGITUDE`) are stored in GitHub Secrets, and the bot token is automatically masked (`***`) in error messages and logs.
* **Testability:** `DRY_RUN=true` and `FORCE_RUN=true` environment variables allow verifying output outside the scheduled window without sending live Telegram messages or modifying `state.json`.

## Alert Thresholds and Card Format

* **Alert condition:** `max_per_15min >= 0.02 mm` or `total_window (2.5 hours) >= 0.20 mm`
* **Severity levels:**
  1. `Level 1` – Moderate, steady rain
  2. `Level 2` – Heavy rain / intense showers (`≥ 1.5 mm / 15 min` or `≥ 6 mm / 2.5 hours`)
  3. `Level 3` – Downpour / stormy rain (`≥ 3.0 mm / 15 min` or `≥ 12 mm / 2.5 hours`)

### Sample 15-Minute Rain Matrix on Telegram

```text
15:45   0.00 mm  ⬜
16:00   0.01 mm  ▫️
16:15   0.05 mm  🟦
16:30   0.45 mm  🌦️
16:45   1.60 mm  🌧️
```

*⬜ 0  ▫️ <0.02  🟦 0.02–0.29  🌦️ 0.3–1.49  🌧️ 1.5–2.99  ⛈️ ≥3.0 mm*

## Setup (for Personal Use)

1. Create a Telegram bot (`@BotFather`) and retrieve your `chat_id`.
2. Add the following secrets under **Settings → Secrets and variables → Actions** (without quotes, using decimal points for coordinates):
   * `TELEGRAM_BOT_TOKEN`
   * `TELEGRAM_CHAT_ID`
   * `LATITUDE`
   * `LONGITUDE`
3. Configure an external scheduler (e.g., `cron-job.org`) to call the GitHub `workflow_dispatch` endpoint for `.github/workflows/rain-alert.yml`.

## Local / Dry-Run Testing

```bash
DRY_RUN=true FORCE_RUN=true LATITUDE=47.4979 LONGITUDE=19.0402 python rain_alert.py
```

---

*Note: This project is currently a live, daily-use personal automation.*
