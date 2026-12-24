"""generate_env_secrets：签出的 role key 能被同一个 JWT_SECRET 验过，且不覆盖已有真实值。"""

from __future__ import annotations

import stat

import jwt
import pytest

from scripts.generate_env_secrets import generate, main, read_env, sign_role_key


def test_role_keys_verify_with_jwt_secret() -> None:
    values = generate()
    for key, role in (("ANON_KEY", "anon"), ("SERVICE_ROLE_KEY", "service_role")):
        claims = jwt.decode(values[key], values["JWT_SECRET"], algorithms=["HS256"])
        assert claims["role"] == role
        assert claims["iss"] == "supabase"
        assert claims["exp"] > claims["iat"]
    assert len(values["JWT_SECRET"]) >= 32
    assert values["POSTGRES_PASSWORD"].isalnum()


def test_existing_jwt_secret_is_reused() -> None:
    secret = "s" * 40
    values = generate({"JWT_SECRET": secret, "ANON_KEY": "<replace-with-supabase-anon-key>"})
    assert "JWT_SECRET" not in values
    assert jwt.decode(values["ANON_KEY"], secret, algorithms=["HS256"])["role"] == "anon"


def test_refuses_new_secret_when_keys_already_signed() -> None:
    signed = sign_role_key("old-secret-" + "x" * 30, "anon")
    with pytest.raises(SystemExit):
        generate({"JWT_SECRET": "<replace-with-jwt-secret-at-least-32-chars>", "ANON_KEY": signed})


def test_env_file_fills_only_placeholders(tmp_path, capsys) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "APP_NAME=NeoFlow\n"
        "SECRET_KEY=<replace-with-app-secret-key>\n"
        "POSTGRES_PASSWORD=keep-me\n"
        "# JWT_SECRET=<comment stays>\n"
        "JWT_SECRET=<replace-with-jwt-secret-at-least-32-chars>\n"
        "ANON_KEY=<replace-with-supabase-anon-key>\n"
        "SERVICE_ROLE_KEY=\n",
        encoding="utf-8",
    )
    assert main(["--env-file", str(env)]) == 0
    printed = capsys.readouterr().out
    _, values = read_env(env)
    assert values["POSTGRES_PASSWORD"] == "keep-me"
    assert values["APP_NAME"] == "NeoFlow"
    assert "# JWT_SECRET=<comment stays>" in env.read_text(encoding="utf-8")
    for key in ("SECRET_KEY", "JWT_SECRET", "ANON_KEY", "SERVICE_ROLE_KEY"):
        assert not values[key].startswith("<") and values[key]
        assert values[key] not in printed
    claims = jwt.decode(values["SERVICE_ROLE_KEY"], values["JWT_SECRET"], algorithms=["HS256"])
    assert claims["role"] == "service_role"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600

    before = env.read_text(encoding="utf-8")
    assert main(["--env-file", str(env)]) == 0
    assert env.read_text(encoding="utf-8") == before
