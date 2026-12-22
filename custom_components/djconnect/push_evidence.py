"""Log only provider evidence available at the Core boundary, never UI delivery."""
from enum import StrEnum
import re


class PushChannel(StrEnum):
    ASK_DJ = "ask_dj"
    MOMENTS = "moments"
    WIDGETKIT = "widgetkit"
    LIVE_ACTIVITY = "live_activity"
    WATCH_SMART_STACK = "watch_smart_stack"


class PushRoute(StrEnum):
    ORDINARY_IOS = "ordinary_ios"
    ORDINARY_MACOS = "ordinary_macos"
    RELAY_IOS = "relay_ios"
    RELAY_WATCHOS = "relay_watchos"
    WATCH_MOMENT_OWNED = "watch_moment_owned"
    ACTIVITYKIT_END = "activitykit_end"
    ACTIVITYKIT_UPDATE = "activitykit_update"
    WIDGET_SIGNAL = "widget_signal"


class PushOutcome(StrEnum):
    PROVIDER_ACCEPTED = "provider_accepted"
    PROVIDER_REJECTED = "provider_rejected"
    WITHHELD = "withheld"
    UNKNOWN = "unknown"


_ASK_DJ_CORRELATION = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def ask_dj_correlation(value):
    """Only an opaque reply locator may be carried by alert paths."""
    return value.lower() if type(value) is str and _ASK_DJ_CORRELATION.fullmatch(value) else None


def ordinary_alert_route(client_type):
    """Translate a known native lane for diagnostics, without choosing authority."""
    return {"ios": PushRoute.ORDINARY_IOS, "macos": PushRoute.ORDINARY_MACOS}.get(client_type)


def confirmed_push_outcome(state, status):
    """Normalize strict provider evidence, not an accepted application response."""
    if type(state) not in (str, PushOutcome):
        return None
    try:
        outcome = PushOutcome(state)
    except ValueError:
        return None
    if outcome is PushOutcome.PROVIDER_ACCEPTED:
        valid = type(status) is int and status == 200
    elif outcome is PushOutcome.PROVIDER_REJECTED:
        valid = type(status) is int and 100 <= status <= 599 and status != 200
    else:
        valid = status is None
    return outcome if valid else None


def log_push_evidence(logger, channel: PushChannel, route: PushRoute, state, status=None):
    """Emit a bounded, redacted outcome; inconsistent input is not evidence."""
    if type(channel) is not PushChannel or type(route) is not PushRoute:
        return
    outcome = confirmed_push_outcome(state, status)
    if outcome is None:
        outcome, status = PushOutcome.UNKNOWN, None
    logger.debug(
        "DJConnect push evidence: channel=%s route=%s state=%s provider_status=%s",
        channel, route, outcome, status,
    )
