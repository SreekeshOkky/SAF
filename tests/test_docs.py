"""The interactive docs page lists every config key, and no key that doesn't exist."""

from __future__ import annotations

import json
import re
import types
import typing
from pathlib import Path

from pydantic import BaseModel

from saf.config.models import SAFConfig
from saf.config.secrets import SecretRef

PAGE = Path(__file__).parents[1] / "docs" / "index.html"


def _model_in(annotation: object) -> tuple[type[BaseModel] | None, bool]:
    """The nested config model in a field's type, and whether it is a map of them."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        found = [_model_in(a) for a in typing.get_args(annotation)]
        return next((f for f in found if f[0]), (None, False))
    if origin is dict:
        return _model_in(typing.get_args(annotation)[1])[0], True
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation, False
    return None, False


def _keys(model: type[BaseModel], prefix: str = "") -> set[str]:
    out: set[str] = set()
    for name, field in model.model_fields.items():
        if field.exclude:
            continue
        nested, is_map = _model_in(field.annotation)
        path = f"{prefix}{name}" + (".<name>" if nested and is_map else "")
        if nested is None or nested is SecretRef:
            out.add(path)
        else:
            out |= _keys(nested, path + ".")
    return out


def test_docs_page_lists_every_config_key():
    block = re.search(
        r'<script type="application/json" id="config-keys">(.*?)</script>', PAGE.read_text(), re.S
    )
    assert block
    listed = [key for key, _default, _meaning in json.loads(block.group(1))]
    assert len(listed) == len(set(listed))
    assert set(listed) == _keys(SAFConfig)
