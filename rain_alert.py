import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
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
MAX_RETRY_AFTER_SEC = 60
TELEGRAM_TIMEOUT_SEC = 10
TELEGRAM_MAX_MESSAGE_LEN = 4096

ONE_HOUR_SEC = 3600
CONSECUTIVE_THRESHOLD = 3

STATE_FILE = Path("state.json")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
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

LEGACY_STATE_KEYS = ("lastEmailStatus", "lastEmailAt", "lastEmailError")
NON_RETRYABLE_HTTP_CODES = {400, 401, 403, 404}


class TelegramSendError(RuntimeError):
    """Külön kivétel Telegram-hibákra, hogy ne próbáljuk újra ugyanazon a csatornán az Error Handlert."""


def mask_secret(text: str) -> str:
    if not TELEGRAM_BOT_TOKEN:
        return text
    masked = text.replace(TELEGRAM_BOT_TOKEN, "***")
    encoded_token = urllib.parse.quote(TELEGRAM_BOT_TOKEN, safe="")
    if encoded_token != TELEGRAM_BOT_TOKEN:
        masked = masked.replace(encoded_token, "***")
    return masked


def parse_retry_after(error_body: str) -> int | None:
    try:
        payload = json.loads(error_body)
        retry_after = (payload.get("parameters") or {}).get("retry_after")
        if (
            not isinstance(retry_after, bool)
            and isinstance(retry_after, (int, float))
            and retry_after > 0
        ):
            return min(int(math.ceil(retry_after)), MAX_RETRY_AFTER_SEC)
    except Exception:
        pass
    return None


def describe_15min_rain(mm: float) -> str:
    if mm >= 3.0:
        return "felhőszakadás / viharos eső"
    if mm >= 1.5:
        return "erős eső / intenzív zápor"
    if mm >= 0.3:
        return "mérsékelt, áztató eső"
    return "szemerkélő / gyenge eső"


def describe_total_window_rain(mm: float) -> str:
    if mm >= 12.0:
        return "felhőszakadás / viharos eső"
    if mm >= 6.0:
        return "erős eső / intenzív zápor"
    if mm >= 1.0:
        return "mérsékelt, áztató eső"
    return "szemerkélő / gyenge eső"


def validate_config() -> None:
    missing = [
        name
        for name, val in (
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
        )
        if not val
    ]
    if missing:
        msg = f"Hiányzó kötelező környezeti változó(k): {', '.join(missing)}"
        if DRY_RUN:
            print(f"[DRY_RUN FIGYELMEZTETÉS] {msg}")
            return
        raise RuntimeError(msg)

    if any(ch.isspace() for ch in TELEGRAM_BOT_TOKEN) or any(ch.isspace() for ch in TELEGRAM_CHAT_ID):
        msg = "A TELEGRAM_BOT_TOKEN vagy a TELEGRAM_CHAT_ID szóközt tartalmaz – másold be szóközök nélkül!"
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
        "lastTelegramStatus": None,
        "lastTelegramAt": None,
        "lastTelegramError": None,
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return default_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("A state.json gyökéreleme nem JSON objektum.")
        cleaned = {k: v for k, v in data.items() if k not in LEGACY_STATE_KEYS}
        return {**default_state(), **cleaned}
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


def send_telegram(subject: str, body: str, state: dict | None = None) -> None:
    text = f"{subject}\n\n{body}" if subject else body
    if len(text) > TELEGRAM_MAX_MESSAGE_LEN:
        text = text[: TELEGRAM_MAX_MESSAGE_LEN - 3] + "..."

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
    }).encode("utf-8")

    if DRY_RUN:
        print(f"[DRY_RUN] Telegram üzenet kihagyva (payload: {len(payload)} bájt).\n  Szöveg:\n{text}")
        return

    last_err_text = "ismeretlen hiba"
    attempts_used = 0

    for attempt in range(1, MAX_TRIES + 1):
        attempts_used = attempt
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=TELEGRAM_TIMEOUT_SEC) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                if not resp_data.get("ok"):
                    raise RuntimeError(f"Telegram API hiba: {resp_data}")
            if state is not None:
                state["lastTelegramStatus"] = "OK"
                state["lastTelegramAt"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
                state["lastTelegramError"] = None
            return
        except urllib.error.HTTPError as http_exc:
            detail = ""
            try:
                detail = http_exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            raw_msg = f"HTTP {http_exc.code} {http_exc.reason}" + (f" – {detail}" if detail else "")
            last_err_text = mask_secret(raw_msg)
            if http_exc.code in NON_RETRYABLE_HTTP_CODES:
                break
            if attempt < MAX_TRIES:
                wait_sec = WAIT_BETWEEN_TRIES_SEC
                if http_exc.code == 429:
                    retry_after = parse_retry_after(detail)
                    if retry_after is not None:
                        wait_sec = retry_after
                print(
                    f"Telegram próba #{attempt} sikertelen ({last_err_text}), "
                    f"újrapróbálkozás {wait_sec} mp múlva..."
                )
                time.sleep(wait_sec)
        except Exception as exc:
            last_err_text = mask_secret(str(exc))
            if attempt < MAX_TRIES:
                print(
                    f"Telegram próba #{attempt} sikertelen ({last_err_text}), "
                    f"újrapróbálkozás {WAIT_BETWEEN_TRIES_SEC} mp múlva..."
                )
                time.sleep(WAIT_BETWEEN_TRIES_SEC)

    err_text = f"Telegram küldési hiba ({attempts_used} próba után): {last_err_text}"
    if state is not None:
        state["lastTelegramStatus"] = "ERROR"
        state["lastTelegramAt"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
        state["lastTelegramError"] = last_err_text

    raise TelegramSendError(err_text)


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
    attempts_used = 0

    for attempt in range(1, MAX_TRIES + 1):
        attempts_used = attempt
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rain-alert-python/2.2"})
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_SEC) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as http_exc:
            last_err = f"HTTP {http_exc.code} {http_exc.reason}"
            if http_exc.code in NON_RETRYABLE_HTTP_CODES:
                break
            if attempt < MAX_TRIES:
                time.sleep(WAIT_BETWEEN_TRIES_SEC)
        except Exception as err:
            last_err = err
            if attempt < MAX_TRIES:
                time.sleep(WAIT_BETWEEN_TRIES_SEC)

    raise RuntimeError(
        f"Open-Meteo API lekérdezés sikertelen ({attempts_used} próba után): {last_err}"
    )


def analyze_rain(data: dict) -> dict:
    minutely = data.get("minutely_15") or {}
    raw_precip = minutely.get("precipitation") or []
    times = minutely.get("time") or []

    if not times:
        raise RuntimeError("Az Open-Meteo válasz nem tartalmaz időbélyeget.")

    if len(times) != len(raw_precip):
        print(
            f"[FIGYELMEZTETÉS] Open-Meteo lista-eltérés: "
            f"times={len(times)}, precipitation={len(raw_precip)}."
        )

    valid_pairs = []
    for t, p in zip(times, raw_precip):
        if p is None:
            continue
        val = float(p)
        if math.isfinite(val):
            valid_pairs.append((t, max(0.0, val)))

    if not valid_pairs:
        raise RuntimeError("Az Open-Meteo válasz nem tartalmaz érvényes csapadékadatot.")

    first_time = valid_pairs[0][0]
    rain_start_time = next(
        (t for t, val in valid_pairs if val >= 0.1),
        next((t for t, val in valid_pairs if val > 0.0), first_time),
    )
    precip = [val for _, val in valid_pairs]

    max_per_15min = max(precip)
    total_raw = sum(precip)
    total_window = round_half_up(total_raw, 2)
    total_for_level = round_half_up(total_raw, 1)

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
        "totalForLevel": total_for_level,
        "firstTime": first_time,
        "rainStartTime": rain_start_time,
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
        subject = "Hiba a(z) Rain Alert futása közben"
        body = (
            f"Az időjárás-előrejelzés lekérdezése {failures} egymást követő "
            "futáson át sikertelen (kb. 30 perc kiesés).\n\n"
            f"Utolsó hibaüzenet: {error_message}\n\n"
            "Amíg a hiba tart, nem küldök újabb értesítést; helyreálláskor jelzem."
        )
        send_telegram(subject, body, state)
        state["state"] = "ERROR"
        print("Leállás-értesítő Telegram üzenet elküldve.")


def handle_api_success(state: dict) -> None:
    """Az eredeti n8n Track Success State logikája."""
    state["consecutiveFailures"] = 0
    if state.get("state", "OK") == "ERROR":
        next_successes = int(state.get("consecutiveSuccesses", 0)) + 1
        if next_successes >= CONSECUTIVE_THRESHOLD:
            send_telegram(
                "Helyreállt a Rain Alert szolgáltatás",
                "Az időjárás-előrejelzés lekérdezése 30 perce (3 egymást követő futás) "
                "stabilan működik, a Rain Alert szolgáltatás helyreállt.",
                state,
            )
            state["state"] = "OK"
            state["consecutiveSuccesses"] = 0
            print("Helyreállás-értesítő Telegram üzenet elküldve.")
        else:
            state["consecutiveSuccesses"] = next_successes
    else:
        state["consecutiveSuccesses"] = 0


def reset_runtime_error_state(state: dict) -> None:
    state["errorHandlerState"] = "OK"
    state["errorHandlerFailures"] = 0


def handle_runtime_error(state: dict, last_step: str, error_message: str, now_ts: float) -> None:
    """Error Handler ág: ERROR állapotban egy óráig nem küld újabb üzenetet, utána emlékeztetőként újraaktiválódik."""
    last_err = state.get("lastErrorAt")
    if last_err and (now_ts - last_err) > ONE_HOUR_SEC:
        state["errorHandlerState"] = "OK"
        state["errorHandlerFailures"] = 0

    if state.get("errorHandlerState", "OK") == "ERROR":
        return

    state["lastErrorAt"] = now_ts
    failures = min(int(state.get("errorHandlerFailures", 0)) + 1, CONSECUTIVE_THRESHOLD)
    state["errorHandlerFailures"] = failures

    if failures >= CONSECUTIVE_THRESHOLD:
        subject = "Hiba a(z) Rain Alert futása közben"
        body = (
            'A(z) "Rain Alert" munkafolyamat futása hibával leállt.\n\n'
            f"Hibaüzenet: {error_message}\n"
            f"Utolsó lefutott csomópont: {last_step}\n"
            f"Futás azonosítója: {RUN_ID}\n"
            f"Futás megnyitása: {RUN_URL}"
        )
        send_telegram(subject, body, state)
        state["errorHandlerState"] = "ERROR"
        print("Error Handler Telegram értesítő elküldve.")


def main() -> None:
    now_local = datetime.now(TIMEZONE)
    now_ts = time.time()

    validate_config()

    if not FORCE_RUN and not in_schedule_window(now_local):
        print(f"Időablakon kívül ({now_local.strftime('%H:%M')} Europe/Budapest), kilépés.")
        return

    state = load_state()

    try:
        forecast = fetch_forecast()
    except Exception as api_exc:
        print(f"Open-Meteo API hiba: {api_exc}")
        try:
            handle_api_failure(state, str(api_exc))
        except TelegramSendError as tg_exc:
            print(f"Leállás-értesítő Telegram küldése sikertelen: {tg_exc}")
        save_state(state)
        raise SystemExit(1) from api_exc

    current_step = "Analyze Next 2.5 Hours"
    try:
        analysis = analyze_rain(forecast)
        current_step = "Track Success State"
        handle_api_success(state)

        
        # critical = analysis["maxPer15min"] >= 0.1 or analysis["totalWindow"] >= 0.2
        critical = True
        if critical:
            last_alert = state.get("lastAlertSentAt")
            if not last_alert or (now_ts - last_alert) >= ONE_HOUR_SEC:
                current_step = "Send Rain Alert Telegram"
                subject = f"Esőriasztás [{analysis['rainCategory']}]"
                body = (
                    f"{analysis['rainAdvice']}\n\n"
                    f"Várható összmennyiség (következő 2,5 óra): {analysis['totalWindow']} mm "
                    f"({describe_total_window_rain(analysis['totalForLevel'])})\n"
                    f"15 perces csúcsintenzitás: {analysis['maxPer15min']} mm "
                    f"({describe_15min_rain(analysis['maxPer15min'])})\n"
                    f"Várható esőkezdet: {analysis['rainStartTime']}"
                )
                send_telegram(subject, body, state)
                state["lastAlertSentAt"] = now_ts
                print(f"Esőriasztás elküldve Telegramon: {subject}")
            else:
                print("Kritikus eső várható, de 1 órán belül már ment ki riasztás.")
        else:
            print(
                f"Nincs kritikus eső (max={analysis['maxPer15min']} mm, "
                f"total={analysis['totalWindow']} mm)."
            )

        reset_runtime_error_state(state)
    except TelegramSendError as tg_exc:
        print(f"Telegram hiba ({current_step}): {tg_exc}")
        save_state(state)
        raise SystemExit(1) from tg_exc
    except Exception as exc:
        print(f"Futási hiba ({current_step}): {exc}")
        try:
            handle_runtime_error(state, current_step, str(exc), now_ts)
        except TelegramSendError as tg_exc:
            print(f"Error Handler Telegram küldése sikertelen: {tg_exc}")
        save_state(state)
        raise SystemExit(1) from exc

    save_state(state)


if __name__ == "__main__":
    main()
