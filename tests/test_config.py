from app.config import Settings


def test_allowed_tables_are_read_from_a_comma_separated_value(monkeypatch):
    monkeypatch.setenv("ALLOWED_TABLES", "orders, products")
    assert Settings(_env_file=None).allowed_tables == ("orders", "products")


def test_env_example_lists_every_setting_and_no_key():
    lines = open(".env.example", encoding="utf-8").read().splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
    assert {name.upper() for name in Settings.model_fields} <= set(values)
    assert values["GEMINI_API_KEY"] == ""


def test_secrets_are_hidden_when_settings_are_printed():
    settings = Settings(_env_file=None, gemini_api_key="top-secret")
    assert "top-secret" not in repr(settings)
    assert "assistant_ro_dev" not in repr(settings)
