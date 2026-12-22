from __future__ import annotations

import io
import json
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from helpers import session
from utmail_tool.diagnostics import diagnose
from utmail_tool.errors import SessionRequiredError, UsageError


class DiagnosticsTests(unittest.TestCase):
    def test_expired_auth_and_unknown_ipc_are_independent(self):
        saved = replace(session(), expires_at=100)
        loader = Mock(return_value=saved)
        runner = Mock(side_effect=subprocess.TimeoutExpired("protocol", 5))
        result = diagnose(loader=loader, runner=runner, clock=lambda: 1000)
        self.assertEqual(result["authentication"], "expired")
        self.assertEqual(result["browserIpc"], "unknown")
        self.assertEqual(result["originalSeptember11RootCause"], "unknown")
        loader.assert_called_once_with(require_current=False)
        self.assertEqual(runner.call_args.args[0][-1], "protocol")
        self.assertNotIn(saved.access_token, json.dumps(result))

    def test_current_auth_does_not_imply_server_auth_or_working_ipc(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 1, "", "secret-sensitive-error"))
        result = diagnose(loader=lambda **_: session(), runner=runner, clock=lambda: 100)
        self.assertEqual(result["authentication"], "locally_current")
        self.assertEqual(result["browserIpc"], "unknown")
        self.assertEqual(result["serverAuthentication"], "not_checked")
        self.assertNotIn("secret-sensitive-error", json.dumps(result))

    def test_reachable_ipc_does_not_imply_configured_auth(self):
        loader = Mock(side_effect=SessionRequiredError("not configured"))
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, '{"protocol":"vimbrowser-ipc","version":1}', ""))
        result = diagnose(loader=loader, runner=runner)
        self.assertEqual(result["authentication"], "not_configured")
        self.assertEqual(result["browserIpc"], "reachable")

    def test_malformed_protocol_is_unknown_not_auth_failure(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "not JSON", ""))
        result = diagnose(loader=lambda **_: session(), runner=runner, clock=lambda: 100)
        self.assertEqual(result["browserIpc"], "unknown")
        self.assertEqual(result["authentication"], "locally_current")

    def shared(self, payload, *, expired=False, returncode=0):
        loader = Mock(return_value=replace(session(), expires_at=100 if expired else 10000))
        runner = Mock(return_value=subprocess.CompletedProcess([], returncode, json.dumps(payload), "SECRET_STDERR"))
        result = diagnose(tab_id=581, loader=loader, runner=runner, clock=lambda: 1000)
        loader.assert_called_once_with(require_current=False)
        return result, runner

    def test_shared_health_does_not_imply_ui_queue_or_authentication(self):
        result, runner = self.shared({"schema": 1, "daemon_socket": {"responsive": True},
                                      "ui_queue": {"responsive": False, "outcome": "unknown"}}, expired=True)
        self.assertEqual(result["authentication"], "expired")
        self.assertEqual(result["browserIpc"], "unknown")
        self.assertEqual(result["browserDiagnostics"]["daemonSocket"], "reachable")
        self.assertEqual(result["browserDiagnostics"]["uiQueue"], "unknown")
        self.assertEqual(runner.call_args.args[0][1:],
                         ["diagnose", "581", "--expected-origin", "https://outlook.office.com"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 8)
        self.assertEqual(runner.call_count, 1)

    def test_shared_auth_redirect_is_evidence_not_local_expiry_or_cause(self):
        result, _ = self.shared({"schema": 1, "ui_queue": {"responsive": True},
                                 "target": {"id": 581, "main_frame_valid": True},
                                 "auth": {"state": "authentication_redirect_evidence"}})
        self.assertEqual(result["authentication"], "locally_current")
        self.assertEqual(result["serverAuthentication"], "not_checked")
        self.assertEqual(result["originalSeptember11RootCause"], "unknown")
        summary = result["browserDiagnostics"]
        self.assertEqual(summary["authenticationEvidence"], "authentication_redirect_evidence")
        self.assertIs(summary["mainFrameValid"], True)
        self.assertEqual(summary["rendererReadiness"], "unknown_not_probed")

    def test_shared_missing_unknown_and_reported_backend_are_not_capability_proof(self):
        for build, expected in (({}, "unknown"), ({"control_backend_build": "unknown"}, "unknown"),
                                ({"control_backend_build": None}, "unknown"),
                                ({"control_backend_build": "unavailable"}, "unavailable"),
                                ({"control_backend_build": "SECRET_BUILD"}, "reported_not_validated")):
            result, _ = self.shared({"schema": 1, "ui_queue": {"responsive": True}, "build": build})
            self.assertEqual(result["browserDiagnostics"]["controlBackendBuild"], expected)
            self.assertNotIn("SECRET_BUILD", json.dumps(result))

    def test_shared_missing_malformed_or_unknown_schema_stays_unknown(self):
        for data in ({}, [], {"schema": 2}, {"schema": True}, {"schema": 1},
                     {"schema": 1, "daemon_socket": "SECRET", "ui_queue": None, "build": []}):
            result, runner = self.shared(data)
            self.assertEqual(result["browserIpc"], "unknown")
            self.assertEqual(result["browserDiagnostics"]["controlBackendBuild"], "unknown")
            self.assertEqual(runner.call_count, 1)

    def test_shared_wrong_tab_or_stale_target_is_not_auth_evidence(self):
        for target, queue in (({"id": 582}, True), ({"id": 581}, False), ({"id": "581"}, True)):
            result, _ = self.shared({"schema": 1, "ui_queue": {"responsive": queue},
                                     "target": {**target, "main_frame_valid": True},
                                     "auth": {"state": "authentication_redirect_evidence"}})
            self.assertEqual(result["browserDiagnostics"]["authenticationEvidence"], "unknown")
            self.assertEqual(result["browserDiagnostics"]["mainFrameValid"], "unknown")

    def test_shared_timeout_and_nonzero_never_fallback_or_renew(self):
        runner = Mock(side_effect=subprocess.TimeoutExpired("SECRET_COMMAND", 8, output="SECRET_OUTPUT"))
        result = diagnose(tab_id=581, loader=lambda **_: session(), runner=runner, clock=lambda: 100)
        self.assertEqual(result["browserIpc"], "unknown")
        self.assertEqual(runner.call_count, 1)
        self.assertNotIn("SECRET", json.dumps(result))
        result, runner = self.shared({"schema": 1, "ui_queue": {"responsive": True}}, returncode=1)
        self.assertEqual(result["browserIpc"], "unknown")
        self.assertEqual(runner.call_count, 1)

    def test_shared_result_cannot_echo_urls_pii_or_upstream_stdout_secrets(self):
        secret = "SECRET_AUTH_VALUE"
        result, _ = self.shared({
            "schema": 1, "daemon_socket": {"responsive": True, "data": {"token": secret}},
            "ui_queue": {"responsive": True, "phase": secret},
            "target": {"id": 581, "title": secret, "browser_present": secret,
                       "url": "https://outlook.office.com/mail/?token=" + secret},
            "build": {"shell_build": secret, "control_backend_build": secret},
            "auth": {"state": secret, "current_origin": "https://private.example/" + secret},
            "renderer_readiness": secret, "error": secret})
        from utmail_tool.cli import command_diagnose, parser
        args = parser().parse_args(["diagnose", "--tab", "581", "--json"])
        with patch("utmail_tool.cli.diagnose", return_value=result) as probe, patch("sys.stdout", new_callable=io.StringIO) as output:
            command_diagnose(args)
        probe.assert_called_once_with(tab_id=581)
        self.assertNotIn(secret, output.getvalue())
        self.assertNotIn("https://", output.getvalue())
        self.assertNotIn("SECRET_STDERR", output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["schemaVersion"], 1)

    def test_no_tab_keeps_protocol_only_interface(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, '{"protocol":"vimbrowser-ipc"}', ""))
        result = diagnose(loader=lambda **_: session(), runner=runner, clock=lambda: 100)
        self.assertEqual(runner.call_args.args[0][1:], ["protocol"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 5)
        self.assertNotIn("browserDiagnostics", result)
        self.assertEqual(result["browserIpc"], "reachable")

    def test_invalid_tab_never_reads_session_or_calls_browser(self):
        for tab in (0, -1, True, "581"):
            loader, runner = Mock(), Mock()
            with self.assertRaises(UsageError):
                diagnose(tab_id=tab, loader=loader, runner=runner)
            loader.assert_not_called()
            runner.assert_not_called()

    def test_shared_absent_oversized_and_nonjson_stdout_is_unknown(self):
        for stdout in (None, "SECRET_NON_JSON", "SECRET" * 12000):
            runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout, "SECRET_STDERR"))
            result = diagnose(tab_id=581, loader=lambda **_: session(), runner=runner, clock=lambda: 100)
            self.assertEqual(result["browserIpc"], "unknown")
            self.assertEqual(result["browserDiagnostics"]["daemonSocket"], "unknown")
            self.assertNotIn("SECRET", json.dumps(result))
            self.assertEqual(runner.call_count, 1)
