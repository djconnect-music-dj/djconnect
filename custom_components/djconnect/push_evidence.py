"""Log only provider evidence available at the Core boundary, never UI delivery."""
from enum import StrEnum


class PushChannel(StrEnum):
    ASK_DJ = "ask_dj"
    MOMENTS = "moments"
    WIDGETKIT = "widgetkit"
    LIVE_ACTIVITY = "live_activity"
    WATCH_SMART_STACK = "watch_smart_stack"


class PushRoute(StrEnum):
    ORDINARY_IOS = "ordinary_ios"
    ACTIVITYKIT_END = "activitykit_end"
    WIDGET_SIGNAL = "widget_signal"


class PushOutcome(StrEnum):
    PROVIDER_ACCEPTED = "provider_accepted"
    PROVIDER_REJECTED = "provider_rejected"
    WITHHELD = "withheld"
    UNKNOWN = "unknown"


def log_push_evidence(logger, channel: PushChannel, route: PushRoute, state, status=None):
    """Emit a bounded, redacted outcome; inconsistent input is not evidence."""
    if type(channel) is not PushChannel or type(route) is not PushRoute:
        return
    if type(state) in (str, PushOutcome):
        try:
            state = PushOutcome(state)
        except ValueError:
            state = PushOutcome.UNKNOWN
    else:
        state = PushOutcome.UNKNOWN
    if state is PushOutcome.PROVIDER_ACCEPTED:
        valid = type(status) is int and status == 200
    elif state is PushOutcome.PROVIDER_REJECTED:
        valid = type(status) is int and 100 <= status <= 599 and status != 200
    else:
        valid = status is None
    if not valid:
        state, status = PushOutcome.UNKNOWN, None
    logger.debug(
        "DJConnect push evidence: channel=%s route=%s state=%s provider_status=%s",
        channel, route, state, status,
    )
