"""The optional site-wide credential. The owner API is its only writer."""

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from backend.security import password_hash


@dataclass(frozen=True)
class Credential:
    version: str = ""
    password_hash: str = ""


def configured():
    return bool(os.getenv("SITE_ACCESS_FILE"))


def unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError()
    return record


def load():
    path = os.getenv("SITE_ACCESS_FILE")
    if not path:
        return Credential()
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        if not isinstance(record, dict) or set(record) != {"version", "password_hash"}:
            raise ValueError()
        version, encoded = record["version"], record["password_hash"]
        if version == encoded == "":
            return Credential()
        if not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{32}", version):
            raise ValueError()
        if not isinstance(encoded, str) or not re.fullmatch(r"scrypt\$16384\$8\$1\$[0-9a-f]{32}\$[0-9a-f]{128}", encoded):
            raise ValueError()
        return Credential(version, encoded)
    except (OSError, ValueError):
        raise HTTPException(503, "Настройка доступа временно недоступна. Повторите позже.") from None


def validate_session(row, current=None):
    if current is None:
        current = load()
    if row.get("credential_version", "") != current.version:
        raise HTTPException(401, "Пароль обновился. Войдите снова.")


def reject_separate_password():
    if load().version:
        raise HTTPException(409, "Общий пароль меняется в кабинете Mexico Agents.")


class ChangePassword(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    password: str = Field(min_length=12, max_length=1024)
    confirm: str = Field(min_length=12, max_length=1024)

    @field_validator("current_password", "password", "confirm")
    @classmethod
    def valid_text(cls, value):
        value.encode("utf-8")
        return value

    @model_validator(mode="after")
    def matching_passwords(self):
        if self.password != self.confirm:
            raise ValueError("Пароли не совпадают.")
        return self


def save(password):
    path = Path(os.environ["SITE_ACCESS_FILE"])
    record = Credential(uuid4().hex, password_hash(password))
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            json.dump({"version": record.version, "password_hash": record.password_hash}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except OSError:
        raise HTTPException(503, "Не удалось сохранить общий пароль. Повторите позже.") from None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
