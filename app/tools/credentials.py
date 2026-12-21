"""OS-keychain credential storage (macOS Keychain via the `keyring` package). This module is
the ONLY place a secret ever touches keyring -- the database only ever stores a lookup
reference (app/db/migrations/0004_form_filling.sql's site_credentials table), never the
secret itself. Mirrors app/tools/claude_headless.py's "one place that does the sensitive
thing" shape.

`keyring` is imported at module level (unlike playwright in browser_automation.py): it's this
module's entire purpose, not an optional heavy extra with a separate binary-install step, and
a module-level import is what lets tests patch it cleanly via
`patch("app.tools.credentials.keyring", ...)`.
"""
from __future__ import annotations

from typing import Optional

import keyring

SERVICE_PREFIX = "agent-system"


def service_name(platform_domain: str) -> str:
    return f"{SERVICE_PREFIX}:{platform_domain}"


def store_credential(platform_domain: str, username: str, password: str) -> None:
    keyring.set_password(service_name(platform_domain), username, password)


def get_credential(platform_domain: str, username: str) -> Optional[str]:
    return keyring.get_password(service_name(platform_domain), username)


def delete_credential(platform_domain: str, username: str) -> None:
    keyring.delete_password(service_name(platform_domain), username)
