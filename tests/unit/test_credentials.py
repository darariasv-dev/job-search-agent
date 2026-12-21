"""Never touches the real OS keychain -- app.tools.credentials.keyring is patched in every
test here."""
from unittest.mock import MagicMock, patch

from app.tools import credentials
from app.workers import credentials as credentials_worker


def test_service_name_convention():
    assert credentials.service_name("boards.greenhouse.io") == "agent-system:boards.greenhouse.io"


def test_store_and_get_round_trip():
    fake_keyring = MagicMock()
    fake_keyring.get_password.return_value = "s3cret"
    with patch("app.tools.credentials.keyring", fake_keyring):
        credentials.store_credential("example.com", "me@example.com", "s3cret")
        result = credentials.get_credential("example.com", "me@example.com")
    fake_keyring.set_password.assert_called_once_with(
        "agent-system:example.com", "me@example.com", "s3cret"
    )
    assert result == "s3cret"


def test_get_credential_missing_returns_none():
    fake_keyring = MagicMock()
    fake_keyring.get_password.return_value = None
    with patch("app.tools.credentials.keyring", fake_keyring):
        assert credentials.get_credential("example.com", "nobody") is None


def test_site_credentials_columns_never_password_shaped(db_conn):
    cols = [r[1] for r in db_conn.execute("PRAGMA table_info(site_credentials)").fetchall()]
    forbidden = {"password", "secret", "token", "credential"}
    for col in cols:
        assert not any(bad in col.lower() for bad in forbidden), f"suspicious column: {col}"


def test_link_account_stores_reference_only(db_conn):
    fake_keyring = MagicMock()
    with patch("app.tools.credentials.keyring", fake_keyring):
        credentials_worker.link_account(db_conn, "boards.greenhouse.io", "me@example.com", "me@example.com", "s3cret")
    row = db_conn.execute("SELECT * FROM site_credentials WHERE platform_domain = ?", ("boards.greenhouse.io",)).fetchone()
    assert row is not None
    assert row["keyring_username"] == "me@example.com"
    assert row["keyring_service_name"] == "agent-system:boards.greenhouse.io"
    row_values = " ".join(str(v) for v in dict(row).values())
    assert "s3cret" not in row_values
    fake_keyring.set_password.assert_called_once_with(
        "agent-system:boards.greenhouse.io", "me@example.com", "s3cret"
    )


def test_link_account_upserts_on_conflict(db_conn):
    fake_keyring = MagicMock()
    with patch("app.tools.credentials.keyring", fake_keyring):
        credentials_worker.link_account(db_conn, "example.com", "old@example.com", "old@example.com", "pw1")
        credentials_worker.link_account(db_conn, "example.com", "new@example.com", "new@example.com", "pw2")
    rows = db_conn.execute("SELECT * FROM site_credentials WHERE platform_domain = ?", ("example.com",)).fetchall()
    assert len(rows) == 1
    assert rows[0]["keyring_username"] == "new@example.com"


def test_get_credentials_for_domain_exact_match(db_conn):
    fake_keyring = MagicMock()
    fake_keyring.get_password.return_value = "s3cret"
    with patch("app.tools.credentials.keyring", fake_keyring):
        credentials_worker.link_account(db_conn, "boards.greenhouse.io", "hint", "me@example.com", "s3cret")
        result = credentials_worker.get_credentials_for_domain(db_conn, "boards.greenhouse.io")
    assert result == ("me@example.com", "s3cret")


def test_get_credentials_for_domain_suffix_match(db_conn):
    fake_keyring = MagicMock()
    fake_keyring.get_password.return_value = "s3cret"
    with patch("app.tools.credentials.keyring", fake_keyring):
        credentials_worker.link_account(db_conn, "myworkdayjobs.com", "hint", "me@example.com", "s3cret")
        result = credentials_worker.get_credentials_for_domain(db_conn, "acme.wd5.myworkdayjobs.com")
    assert result == ("me@example.com", "s3cret")


def test_get_credentials_for_domain_no_match_returns_none(db_conn):
    result = credentials_worker.get_credentials_for_domain(db_conn, "nowhere.example.com")
    assert result is None


def test_list_credentials_excludes_secret_columns(db_conn):
    fake_keyring = MagicMock()
    with patch("app.tools.credentials.keyring", fake_keyring):
        credentials_worker.link_account(db_conn, "example.com", "hint", "me@example.com", "s3cret")
    listed = credentials_worker.list_credentials(db_conn)
    assert len(listed) == 1
    assert "keyring_username" not in listed[0]
    assert set(listed[0].keys()) == {"id", "platform_domain", "identifier_hint", "created_at"}
