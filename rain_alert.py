import json
import math
import os
import smtplib
import time
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

# --- Konfiguráció ---
LATITUDE = "46.227767415836325"
LONGITUDE = "20.167480990047505"
TIMEZONE = ZoneInfo("Europe/Budapest")
API_URL = "https://api.open-meteo.com/v1/forecast"

MAX_TRIES = 3
API_TIMEOUT_SEC = 6
WAIT_BETWEEN_TRIES_SEC = 10
SMTP_TIMEOUT_SEC = 10

ONE_HOUR_SEC = 3600
CONSECUTIVE_THRESHOLD = 3

STATE_FILE = Path("state.json")

SMTP_USER = os.environ.get("GMAIL_USER", "")
SMTP_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
RECIPIENT = os.environ.get("ALERT_RECIPIENT", "")
FORCE_RUN = os.environ.get("FORCE_RUN", "").lower() == "true"
DRY_RUN = os.environ.get("DRY_RUN", "").lower() == "true"

RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
SERVER_URL = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "")
RUN_URL = (
    f"{SERVER_URL}/{REPOSITORY}/actions/runs/{RUN_ID}"
    if REPOSITORY and RUN_ID != "local"
    else "n/a"
)


class SmtpSendError(RuntimeError):
    """Külön kivétel SMTP-hibákra, hogy ne próbáljuk újra ugyanazon a szerveren az Error Handlert."""


def get_rain_description(mm: float) -> str:
    if mm < 1:
        return "szemerkélő eső"
    elif mm <= 5:
        return "gyenge eső"
    elif mm <= 50:
        return "intenzív eső"
    else:
        return "felhőszakadás"

def validate_config() -> None:
    missing = [
        name
        for name, val in (
            ("GMAIL_USER", SMTP_USER),
            ("GMAIL_APP_PASSWORD", SMTP_APP_PASSWORD),
            ("ALERT_RECIPIENT", RECIPIENT),
        )
        if not val
    ]
    if missing:
        msg = f"Hiányzó kötelező környezeti változó(k): {', '.join(missing)}"
        if DRY_RUN:
            print(f"[DRY_RUN FIGYELMEZTETÉS] {msg}")
            return
        raise RuntimeError(msg)

    if any(ch.isspace() for ch in SMTP_APP_PASSWORD):
        msg = "A GMAIL_APP_PASSWORD szóközt tartalmaz – másold be szóközök nélkül!"
        if DRY_RUN:
            print(f"[DRY_RUN FIGYELMEZTETÉS] {msg}")
            return
        raise RuntimeError(msg)


def round_half_up(value: float, digits: int = 0) -> float:
    quant = Decimal("1") if digits == 0 else Decimal(f"1e-{digits}")
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))


def default_state() -> dict:
    return {
        "state": "OK",
        "consecutiveFailures": 0,
        "consecutiveSuccesses": 0,
        "lastAlertSentAt": None,
        "errorHandlerState": "OK",
        "errorHandlerFailures": 0,
        "lastErrorAt": None,
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return default_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("A state.json gyökéreleme nem JSON objektum.")
        return {**default_state(), **data}
    except Exception as exc:
        raise RuntimeError(f"Sérült vagy olvashatatlan state.json: {exc}") from exc


def save_state(state: dict) -> None:
    if DRY_RUN:
        print(f"[DRY_RUN] state.json nem lett mentve: {json.dumps(state, ensure_ascii=False)}")
        return
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def send_email(subject: str, body: str) -> None:
    if DRY_RUN:
        print(f"[DRY_RUN] E-mail küldés kihagyva.\n  Tárgy: {subject}\n  Szöveg:\n{body}")
        return

    msg = EmailMessage()
    msg["From"] = SMTP_USER
    msg["To"] = RECIPIENT
    msg["Subject"] = subject
    msg.set_content(body)

    last_err = None
    for attempt in range(1, MAX_TRIES + 1):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=SMTP_TIMEOUT_SEC) as server:
                server.login(SMTP_USER, SMTP_APP_PASSWORD)
                server.send_message(msg)
            return
        except Exception as exc:
            last_err = exc
            if attempt < MAX_TRIES:
                print(f"SMTP próba #{attempt} sikertelen ({exc}), újrapróbálkozás {WAIT_BETWEEN_TRIES_SEC} mp múlva...")
                time.sleep(WAIT_BETWEEN_TRIES_SEC)

    raise SmtpSendError(f"SMTP levélküldési hiba ({MAX_TRIES} próba után): {last_err}") from last_err



def fetch_forecast() -> dict:
    params = urllib.parse.urlencode({
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "minutely_15": "precipitation",
        "forecast_minutely_15": "10",
        "timezone": "Europe/Budapest",
    })
    url = f"{API_URL}?{params}"
    last_err = None

    for attempt in range(1, MAX_TRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rain-alert-python/1.5"})
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_SEC) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as err:
            last_err = err
            if attempt < MAX_TRIES:
                time.sleep(WAIT_BETWEEN_TRIES_SEC)

    raise RuntimeError(f"Open-Meteo API lekérdezés sikertelen ({MAX_TRIES} próba után): {last_err}")


def analyze_rain(data: dict) -> dict:
    minutely = data.get("minutely_15") or {}
    raw_precip = minutely.get("precipitation") or []
    times = minutely.get("time") or []

    precip = []
    for p in raw_precip:
        if p is None:
            continue
        val = float(p)
        if math.isfinite(val):
            precip.append(val)

    if not precip:
        raise RuntimeError("Az Open-Meteo válasz nem tartalmaz érvényes csapadékadatot.")
    if not times:
        raise RuntimeError("Az Open-Meteo válasz nem tartalmaz időbélyeget.")

    max_per_15min = max(precip)
    total_raw = sum(precip)
    total_window = round_half_up(total_raw, 2)
    total_for_level = round_half_up(total_raw, 1)
    first_time = times[0]

    if max_per_15min >= 3 or total_for_level >= 12:
        level = 3
        category = "3. fokozat - Felhőszakadás / viharos eső"
        advice = (
            "FIGYELEM: Felhőszakadás-szerű, viharos eső várható 2,5 órán belül – "
            "a szabadtéri futás hamarosan veszélyessé és élvezhetetlenné válik!"
        )
    elif max_per_15min >= 1.5 or total_for_level >= 6:
        level = 2
        category = "2. fokozat - Erős eső / intenzív zápor"
        advice = (
            "Erős, intenzív esőzés érkezik 2,5 órán belül – "
            "indulj el futni azonnal, vagy ma inkább csak esőkabátban / futópadon tervezz!"
        )
    else:
        level = 1
        category = "1. fokozat - Mérsékelt, áztató eső"
        advice = (
            "Mérsékelt eső közeleg 2,5 órán belül – "
            "ha még ma nem futottál, most érdemes elindulni, hogy szárazon megúszd!"
        )

    return {
        "maxPer15min": max_per_15min,
        "totalWindow": total_window,
        "firstTime": first_time,
        "rainLevel": level,
        "rainCategory": category,
        "rainAdvice": advice,
    }


def in_schedule_window(now_local: datetime) -> bool:
    """Budapest idő szerint 09:58–18:15 (óraeltolódás és indulási késés elleni ráhagyással)."""
    minutes_since_midnight = now_local.hour * 60 + now_local.minute
    return (9 * 60 + 58) <= minutes_since_midnight <= (18 * 60 + 15)


def handle_api_failure(state: dict, error_message: str) -> None:
    """API-hiba ág: ERROR állapotban már nem növeli feleslegesen a számlálót."""
    state["consecutiveSuccesses"] = 0
    if state.get("state", "OK") == "ERROR":
        return

    failures = int(state.get("consecutiveFailures", 0)) + 1
    state["consecutiveFailures"] = failures

    if failures >= CONSECUTIVE_THRESHOLD:
        subject = "Hiba a(z) Rain Alert Email futása közben"
        body = (
            f"Az időjárás-előrejelzés lekérdezése {failures} egymást követő "
            "futáson át sikertelen (kb. 30 perc kiesés).\n\n"
            f"Utolsó hibaüzenet: {error_message}\n\n"
            "Amíg a hiba tart, nem küldök újabb értesítést; helyreálláskor jelzem."
        )
        send_email(subject, body)
        state["state"] = "ERROR"
        print("Leállás-értesítő e-mail elküldve.")


def handle_api_success(state: dict) -> None:
    """Az eredeti n8n Track Success State logikája."""
    state["consecutiveFailures"] = 0
    if state.get("state", "OK") == "ERROR":
        next_successes = int(state.get("consecutiveSuccesses", 0)) + 1
        if next_successes >= CONSECUTIVE_THRESHOLD:
            send_email(
                "Helyreállt a Rain Alert Email szolgáltatás",
                "Az időjárás-előrejelzés lekérdezése 30 perce (3 egymást követő futás) "
                "stabilan működik, a Rain Alert Email szolgáltatás helyreállt.",
            )
            state["state"] = "OK"
            state["consecutiveSuccesses"] = 0
            print("Helyreállás-értesítő e-mail elküldve.")
        else:
            state["consecutiveSuccesses"] = next_successes
    else:
        state["consecutiveSuccesses"] = 0


def reset_runtime_error_state(state: dict) -> None:
    state["errorHandlerState"] = "OK"
    state["errorHandlerFailures"] = 0


def handle_runtime_error(state: dict, last_step: str, error_message: str, now_ts: float) -> None:
    """Error Handler ág: ERROR állapotban nem generál felesleges state.json commitokat."""
    last_err = state.get("lastErrorAt")
    if last_err and (now_ts - last_err) > ONE_HOUR_SEC:
        state["errorHandlerState"] = "OK"
        state["errorHandlerFailures"] = 0

    if state.get("errorHandlerState", "OK") == "ERROR":
        return

    state["lastErrorAt"] = now_ts
    failures = int(state.get("errorHandlerFailures", 0)) + 1
    state["errorHandlerFailures"] = failures

    if failures >= CONSECUTIVE_THRESHOLD:
        subject = "Hiba a(z) Rain Alert Email futása közben"
        body = (
            'A(z) "Rain Alert Email" munkafolyamat futása hibával leállt.\n\n'
            f"Hibaüzenet: {error_message}\n"
            f"Utolsó lefutott csomópont: {last_step}\n"
            f"Futás azonosítója: {RUN_ID}\n"
            f"Futás megnyitása: {RUN_URL}"
        )
        send_email(subject, body)
        state["errorHandlerState"] = "ERROR"
        print("Error Handler értesítő e-mail elküldve.")


def main() -> None:
    now_local = datetime.now(TIMEZONE)
    now_ts = time.time()

    if not FORCE_RUN and not in_schedule_window(now_local):
        print(f"Időablakon kívül ({now_local.strftime('%H:%M')} Europe/Budapest), kilépés.")
        return

    validate_config()
    state = load_state()

    try:
        forecast = fetch_forecast()
    except Exception as api_exc:
        print(f"Open-Meteo API hiba: {api_exc}")
        try:
            handle_api_failure(state, str(api_exc))
        except SmtpSendError as mail_exc:
            print(f"Leállás-értesítő e-mail küldése sikertelen: {mail_exc}")
        save_state(state)
        raise SystemExit(1) from api_exc

    current_step = "Analyze Next 2.5 Hours"
    try:
        analysis = analyze_rain(forecast)
        current_step = "Track Success State"
        handle_api_success(state)

        critical = analysis["maxPer15min"] >= 0.02 or analysis["totalWindow"] >= 0.2
        if critical:
            last_alert = state.get("lastAlertSentAt")
            if not last_alert or (now_ts - last_alert) >= ONE_HOUR_SEC:
                current_step = "Send Rain Alert Email"
                subject = f"Esőriasztás [{analysis['rainCategory']}]"
                body = (
                    f"{analysis['rainAdvice']}\n\n"
                    f"Várható összmennyiség (következő 2,5 óra): {analysis['totalWindow']} mm ({get_rain_description(analysis['totalWindow'])})\n"
                    f"15 perces csúcsintenzitás: {analysis['maxPer15min']} mm ({get_rain_description(analysis['maxPer15min'])})\n"
                    f"Az előrejelzés kezdete: {analysis['firstTime']}"
                )
                send_email(subject, body)
                state["lastAlertSentAt"] = now_ts
                print(f"Esőriasztás elküldve: {subject}")
            else:
                print("Kritikus eső várható, de 1 órán belül már ment ki riasztás.")
        else:
            print(
                f"Nincs kritikus eső (max={analysis['maxPer15min']} mm, "
                f"total={analysis['totalWindow']} mm)."
            )

        reset_runtime_error_state(state)
    except SmtpSendError as mail_exc:
        print(f"SMTP hiba ({current_step}): {mail_exc}")
        save_state(state)
        raise SystemExit(1) from mail_exc
    except Exception as exc:
        print(f"Futási hiba ({current_step}): {exc}")
        try:
            handle_runtime_error(state, current_step, str(exc), now_ts)
        except SmtpSendError as mail_exc:
            print(f"Error Handler e-mail küldése sikertelen: {mail_exc}")
        save_state(state)
        raise SystemExit(1) from exc

    save_state(state)


if __name__ == "__main__":
    main()
