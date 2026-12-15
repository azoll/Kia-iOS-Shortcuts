"""Read-only Kia questions and evidence-based command replies."""

from datetime import UTC, datetime
import math
import re

from hyundai_kia_connect_api.const import ORDER_STATUS
from natural_language import CAR, normalize

QUESTIONS = {
    "summary": rf"(?:status|vehicle status|check(?: on)? {CAR}|how is {CAR}|what's {CAR}'s status)",
    "locks": rf"(?:is {CAR} (?:un)?locked|are (?:my |the )?doors (?:un)?locked|lock status)",
    "engine": rf"(?:is {CAR} (?:running|on|off)|is (?:the )?engine running|engine status)",
    "fuel": r"(?:how much (?:gas|fuel)(?: do i have| is left)?(?: left)?|fuel level|gas level)",
    "range": r"(?:range|driving range|how (?:many miles|far) (?:until empty|to empty|do i have left|can i (?:go|drive)))",
    "tires": r"(?:(?:what's|what is) (?:my |the )?)?(?:tire pressure|tire pressure warning|tire status)",
    "service": r"(?:(?:when is|when's) (?:my |the )?next service(?: due)?|next service|service status)",
    "openings": r"(?:are (?:any |my |the )?(?:doors or windows|windows or doors|doors|windows) (?:open|closed)|door status|window status)",
    "location": rf"(?:where did i park|where is {CAR}(?: parked)?|where's {CAR}|find {CAR})",
}


def question(text):
    if isinstance(text, str) and len(text) <= 400:
        phrase = normalize(text).rstrip("? ")
        for topic, pattern in QUESTIONS.items():
            if re.fullmatch(pattern, phrase):
                return topic
    return None


def age(timestamp):
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        return "Kia didn't report the update time."
    seconds = (datetime.now(UTC) - timestamp).total_seconds()
    if seconds < -60:
        return "Kia's update time looks incorrect."
    if seconds < 60:
        return "Updated just now."
    minutes = int(seconds // 60)
    value, unit = (minutes, "minute") if minutes < 60 else (minutes // 60, "hour")
    return f"Updated {value} {unit}{'s' if value != 1 else ''} ago."


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def openings(vehicle):
    labels = []
    missing = False
    for part in ("door", "window"):
        for position in ("front_left", "front_right", "back_left", "back_right"):
            value = getattr(vehicle, f"{position}_{part}_is_open", None)
            if value is True:
                labels.append(position.replace("_", " ") + " " + part)
            elif value is not False:
                missing = True
    for part in ("hood", "trunk"):
        value = getattr(vehicle, part + "_is_open", None)
        if value is True:
            labels.append(part)
        elif value is not False:
            missing = True
    if labels:
        return "Kia reports these open. " + ", ".join(labels) + "."
    if missing:
        return "Kia hasn't confirmed that every door and window is closed."
    return "The doors, windows, hood and trunk are closed."


def report(vehicle, topic):
    result = {"status": "reported"}
    answers = []
    for key, field, yes, no in (
        ("locks", "is_locked", "Sirius is locked.", "Sirius is unlocked."),
        ("engine", "engine_is_running", "The engine is running.", "The engine is off."),
        ("tires", "tire_pressure_all_warning_is_on", "The tire pressure warning is on.",
         "The tire pressure warning is off."),
    ):
        flag = getattr(vehicle, field, None)
        if topic in (key, "summary") and type(flag) is bool:
            answers.append(yes if flag else no)
    fuel = getattr(vehicle, "fuel_level", None)
    if topic in ("fuel", "summary") and numeric(fuel) and fuel <= 100:
        answers.append(f"Fuel is at {fuel:.0f} percent.")
    if topic in ("range", "summary"):
        for field, units in (("total_driving_range", "total_driving_range_unit"),
                             ("fuel_driving_range", "_fuel_driving_range_unit")):
            distance = getattr(vehicle, field, None)
            unit = getattr(vehicle, units, None)
            if numeric(distance) and unit in ("mi", "km"):
                miles = distance if unit == "mi" else distance / 1.609344
                answers.append(f"Estimated range is {miles:.0f} miles.")
                break
    if topic == "service":
        service = getattr(vehicle, "next_service_distance", None)
        if numeric(service):
            answers.append(f"Kia lists the next service mileage as {service:.0f} miles.")
    if topic == "openings":
        answers.append(openings(vehicle))
    timestamp = getattr(vehicle, "last_updated_at", None)
    if topic == "location":
        lat = getattr(vehicle, "location_latitude", None)
        lon = getattr(vehicle, "location_longitude", None)
        timestamp = getattr(vehicle, "location_last_updated_at", None)
        if (type(lat) in (float, int) and type(lon) in (float, int)
                and -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon)):
            result["open_url"] = f"https://maps.apple.com/?ll={lat},{lon}&q=Sirius"
            answers.append("Opening the last location Kia reported for Sirius.")
    if answers:
        answers.append(age(timestamp))
    else:
        answers.append("Kia hasn't provided that reading for Sirius.")
    result["message"] = " ".join(answers)
    return result


def confirmation(client, vehicle_id, action, command_id, sent_at):
    """A cleared Kia command queue alone cannot prove a state change."""
    fields = {
        "lock": ("is_locked", True, "Sirius is locked."),
        "unlock": ("is_locked", False, "Sirius is unlocked."),
        "start_climate": ("air_control_is_on", True, "Climate control is on in Sirius."),
        "stop_climate": ("air_control_is_on", False, "Climate control is off in Sirius."),
    }
    try:
        outcome = client.check_action_status(vehicle_id, command_id, synchronous=True, timeout=10)
        if outcome == ORDER_STATUS.FAILED:
            return {"status": "failed", "message": "Kia rejected the request. Check Kia Access."}
        if outcome == ORDER_STATUS.SUCCESS:
            client.update_vehicle_with_cached_state(vehicle_id)
            vehicle = client.vehicles[vehicle_id]
            updated = vehicle.last_updated_at
            field, expected, message = fields[action]
            if (isinstance(updated, datetime) and updated.tzinfo is not None
                    and sent_at <= updated <= datetime.now(UTC)
                    and getattr(vehicle, field, None) is expected):
                return {"status": "confirmed", "message": message}
    except Exception:
        # A failed status read must never reissue the command.
        pass
    return {"status": "submitted",
            "message": "Kia received the request. I couldn't confirm it yet. Check Kia Access."}
