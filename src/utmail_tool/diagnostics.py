"""Read-only local diagnosis; never refresh credentials, open tabs or prompt."""
from __future__ import annotations

import json
import subprocess
import time

from .errors import SessionRequiredError, UsageError, UtmailError
from .paths import vimbrowser_cli
from .session import EXPIRY_LEEWAY_SECONDS, load_session


def _shared_summary(data: dict, tab_id: int) -> dict:
    """Project only fixed enums/booleans; never forward URLs, builds or raw errors."""
    def section(key):
        value = data.get(key)
        return value if isinstance(value, dict) else {}

    def responsive(key):
        return "reachable" if section(key).get("responsive") is True else "unknown"

    def boolean(value):
        return value if isinstance(value, bool) else "unknown"

    build = section("build") if responsive("ui_queue") == "reachable" else {}
    def build_state(key):
        value = build.get(key)
        if value in (None, "", "unknown") or not isinstance(value, str):
            return "unknown"
        return "unavailable" if value == "unavailable" else "reported_not_validated"

    target = section("target")
    target_id = target.get("id")
    exact = (isinstance(target_id, int) and not isinstance(target_id, bool) and target_id == tab_id
             and responsive("ui_queue") == "reachable")
    if not exact:
        target = {}
    evidence = section("auth").get("state") if exact else None
    if evidence not in ("authentication_redirect_evidence", "authentication_endpoint_observed"):
        evidence = "unknown"
    return {"daemonSocket": responsive("daemon_socket"), "uiQueue": responsive("ui_queue"),
            "rendererReadiness": "unknown_not_probed",
            "targetExists": boolean(target.get("exists")),
            "browserPresent": boolean(target.get("browser_present")),
            "mainFrameValid": boolean(target.get("main_frame_valid")),
            "shellBuild": build_state("shell_build"),
            "controlBackendBuild": build_state("control_backend_build"),
            "authenticationEvidence": evidence}


def diagnose(*, tab_id: int | None = None, loader=load_session, runner=subprocess.run, clock=time.time) -> dict:
    if tab_id is not None and (isinstance(tab_id, bool) or not isinstance(tab_id, int) or tab_id <= 0):
        raise UsageError("--tab must be an exact positive numeric tab ID")
    result = {"authentication": "unknown", "browserIpc": "unknown",
              "serverAuthentication": "not_checked",
              "originalSeptember11RootCause": "unknown"}
    try:
        session = loader(require_current=False)
        result["authentication"] = ("expired" if session.expires_at <= clock() + EXPIRY_LEEWAY_SECONDS
                                    else "locally_current")
        result["renewalMode"] = session.renewal_mode
    except SessionRequiredError:
        result["authentication"] = "not_configured"
    except (UtmailError, OSError, ValueError, TypeError):
        result["authentication"] = "invalid_or_unreadable_local_state"
    if tab_id is not None:
        result["browserDiagnostics"] = _shared_summary({}, tab_id)
    try:
        # No renderer/DOM probe, navigation, renewal, or fallback in this helper.
        command = ([vimbrowser_cli(), "protocol"] if tab_id is None else
                   [vimbrowser_cli(), "diagnose", str(tab_id), "--expected-origin", "https://outlook.office.com"])
        response = runner(command, capture_output=True, text=True,
                          timeout=5 if tab_id is None else 8, check=False)
        if response.returncode == 0 and isinstance(response.stdout, str) and len(response.stdout.encode()) <= 65536:
            data = json.loads(response.stdout)
            if isinstance(data, dict):
                if tab_id is None and data.get("protocol") == "vimbrowser-ipc":
                    result["browserIpc"] = "reachable"
                elif tab_id is not None and type(data.get("schema")) is int and data["schema"] == 1:
                    summary = _shared_summary(data, tab_id)
                    result["browserDiagnostics"] = summary
                    # A healthy independent daemon socket does not prove the UI queue responds.
                    result["browserIpc"] = summary["uiQueue"]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass  # Unknown transport health is not proof of expired authentication.
    result["note"] = ("Local expiry and browser IPC are independent observations; "
                      "neither establishes the historical incident's cause. No renewal or sign-in attempted.")
    return result
