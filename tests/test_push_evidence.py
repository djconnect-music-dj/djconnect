"""Transport evidence must never echo raw inputs or imply device delivery."""
import logging
import unittest

from tests.test_push import install_push_stubs

install_push_stubs()

from custom_components.djconnect.push_evidence import (  # noqa: E402
    PushChannel,
    PushOutcome,
    PushRoute,
    ask_dj_correlation,
    confirmed_push_outcome,
    log_push_evidence,
    ordinary_alert_route,
)


class PushEvidenceTests(unittest.TestCase):
    def test_allowed_provider_outcomes_and_malformed_inputs(self):
        logger = logging.getLogger("test.push.evidence")
        for state, status, expected in (
            ("provider_accepted", 200, "state=provider_accepted provider_status=200"),
            ("provider_rejected", 410, "state=provider_rejected provider_status=410"),
            ("withheld", None, "state=withheld provider_status=None"),
            ("unknown", None, "state=unknown provider_status=None"),
            ("surface_visible", 200, "state=unknown provider_status=None"),
            ("provider_accepted", 200.0, "state=unknown provider_status=None"),
            ("provider_rejected", 200, "state=unknown provider_status=None"),
            ("provider_accepted", "not-a-public-value", "state=unknown provider_status=None"),
            ("not-a-public-value", None, "state=unknown provider_status=None"),
        ):
            with self.subTest(state=state, status=status), self.assertLogs(logger, level="DEBUG") as evidence:
                log_push_evidence(logger, PushChannel.ASK_DJ, PushRoute.ORDINARY_IOS, state, status)
            self.assertEqual(evidence.output, [
                "DEBUG:test.push.evidence:DJConnect push evidence: channel=ask_dj route=ordinary_ios "
                + expected,
            ])

    def test_watch_and_phone_have_independent_labels_and_no_dynamic_routes(self):
        logger = logging.getLogger("test.push.evidence")
        with self.assertLogs(logger, level="DEBUG") as evidence:
            for channel in (PushChannel.WATCH_SMART_STACK, PushChannel.WIDGETKIT):
                log_push_evidence(logger, channel, PushRoute.WIDGET_SIGNAL, PushOutcome.UNKNOWN)
        self.assertIn("channel=watch_smart_stack ", evidence.output[0])
        self.assertIn("channel=widgetkit ", evidence.output[1])
        with self.assertNoLogs(logger, level="DEBUG"):
            log_push_evidence(logger, "not-a-public-value", PushRoute.WIDGET_SIGNAL, PushOutcome.UNKNOWN)
            log_push_evidence(logger, PushChannel.WIDGETKIT, "not-a-public-value", PushOutcome.UNKNOWN)


    def test_only_bounded_locator_and_explicit_provider_status_survive(self):
        correlation = "A0B1C2D3-0123-4567-89AB-CDEF01234567"
        self.assertEqual(ask_dj_correlation(correlation), correlation.lower())
        for invalid in ("text", correlation + "\n", "prefix" + correlation, None):
            self.assertIsNone(ask_dj_correlation(invalid))
        self.assertIs(confirmed_push_outcome("provider_accepted", 200), PushOutcome.PROVIDER_ACCEPTED)
        self.assertIsNone(confirmed_push_outcome("provider_accepted", 200.0))
        self.assertIsNone(confirmed_push_outcome("unknown", 200))
        self.assertIsNone(confirmed_push_outcome("surface_visible", 200))
        self.assertIs(ordinary_alert_route("ios"), PushRoute.ORDINARY_IOS)
        self.assertIs(ordinary_alert_route("macos"), PushRoute.ORDINARY_MACOS)
        self.assertIsNone(ordinary_alert_route("watchos"))
