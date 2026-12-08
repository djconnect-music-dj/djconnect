"""Transport evidence must never echo raw inputs or imply device delivery."""
import logging
import unittest

from custom_components.djconnect.push_evidence import (
    PushChannel,
    PushOutcome,
    PushRoute,
    log_push_evidence,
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
