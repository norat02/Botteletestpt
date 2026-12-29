import pytest

from config import ConfigurationError, build_webhook_url, load_settings


TEST_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def configure(monkeypatch, **values):
    for key in ("BOT_TOKEN", "MONGODB_URI", "WEBHOOK_URL", "WEBHOOK_SECRET", "OWNER_ID",
                "DATA_ENCRYPTION_KEY"):
        monkeypatch.delenv(key, raising=False)
    values.setdefault("DATA_ENCRYPTION_KEY", TEST_KEY)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_required_variables_and_defaults(monkeypatch):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost:27017")
    config = load_settings(env_file=None)
    assert config.verification_hours == 24
    assert config.warning_limit == 3
    assert config.webhook_url is None


@pytest.mark.parametrize("owner_id", ["0", "-1001234567890"])
def test_owner_id_must_be_a_positive_user_id(monkeypatch, owner_id):
    configure(
        monkeypatch,
        BOT_TOKEN="token-test",
        MONGODB_URI="mongodb://localhost:27017",
        OWNER_ID=owner_id,
    )

    with pytest.raises(ConfigurationError, match="OWNER_ID.*dương"):
        load_settings(env_file=None)


def test_positive_owner_id_is_accepted(monkeypatch):
    configure(
        monkeypatch,
        BOT_TOKEN="token-test",
        MONGODB_URI="mongodb://localhost:27017",
        OWNER_ID="123456789",
    )

    assert load_settings(env_file=None).owner_id == 123456789


def test_missing_secrets_are_reported_without_echoing_them(monkeypatch):
    configure(monkeypatch)
    with pytest.raises(ConfigurationError) as error:
        load_settings(env_file=None)
    assert "BOT_TOKEN" in str(error.value)
    assert "MONGODB_URI" in str(error.value)


def test_encryption_key_is_required_and_validated(monkeypatch):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              DATA_ENCRYPTION_KEY="")
    with pytest.raises(ConfigurationError, match="DATA_ENCRYPTION_KEY"):
        load_settings(env_file=None)
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              DATA_ENCRYPTION_KEY="not-base64")
    with pytest.raises(ConfigurationError, match="DATA_ENCRYPTION_KEY"):
        load_settings(env_file=None)
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              DATA_ENCRYPTION_KEY="AAAA")
    with pytest.raises(ConfigurationError, match="32 byte"):
        load_settings(env_file=None)


def test_webhook_requires_https_and_secret(monkeypatch):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost", WEBHOOK_URL="http://example.com")
    with pytest.raises(ConfigurationError, match="HTTPS"):
        load_settings(env_file=None)
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost", WEBHOOK_URL="https://example.com")
    with pytest.raises(ConfigurationError, match="WEBHOOK_SECRET"):
        load_settings(env_file=None)


def test_webhook_accepts_secure_configuration(monkeypatch):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              WEBHOOK_URL="https://example.com", WEBHOOK_SECRET="A" * 32)
    config = load_settings(env_file=None)
    assert config.webhook_url == "https://example.com"


@pytest.mark.parametrize("url", [
    "https://example.com?token=unsafe",
    "https://example.com#fragment",
    "https://user:password@example.com",
])
def test_webhook_rejects_query_fragment_and_userinfo(monkeypatch, url):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              WEBHOOK_URL=url, WEBHOOK_SECRET="safe_secret")
    with pytest.raises(ConfigurationError):
        load_settings(env_file=None)


def test_webhook_url_builder_preserves_prefix_and_appends_path():
    assert build_webhook_url("https://example.com/base/", "/telegram/webhook") == (
        "https://example.com/base/telegram/webhook"
    )


def test_webhook_rejects_short_secret(monkeypatch):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              WEBHOOK_URL="https://example.com", WEBHOOK_SECRET="short_secret")
    with pytest.raises(ConfigurationError, match="32–256"):
        load_settings(env_file=None)


@pytest.mark.parametrize("path", ["", "///", "telegram/webhook?x=1", "telegram/#frag"])
def test_webhook_rejects_invalid_path(monkeypatch, path):
    configure(monkeypatch, BOT_TOKEN="token-test", MONGODB_URI="mongodb://localhost",
              WEBHOOK_PATH=path)
    with pytest.raises(ConfigurationError, match="WEBHOOK_PATH"):
        load_settings(env_file=None)
