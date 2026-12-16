"""
Read an export request body that may arrive base64-wrapped.

The hosting firewall blocks any request body containing attack strings such
as ``../../etc/passwd``, and generated test cases legitimately contain them.
The browser therefore sends ``{"data_b64": "<base64 of the UTF-8 JSON>"}``;
older clients (and the CLI) still send the raw JSON. Both parse into the same
request model.
"""
import base64
import binascii
import json
from typing import Type, TypeVar

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

M = TypeVar("M", bound=BaseModel)

BAD_B64_MESSAGE = "The export data couldn't be read. Generate the tests again and retry."


def decode_b64_payload(raw):
    """Return the decoded JSON value when ``raw`` is a ``data_b64`` wrapper,
    otherwise ``raw`` unchanged. Raises HTTPException(422) on bad base64."""
    if not (isinstance(raw, dict) and "data_b64" in raw):
        return raw
    encoded = raw.get("data_b64")
    if not isinstance(encoded, str):
        raise HTTPException(status_code=422, detail=BAD_B64_MESSAGE)
    try:
        text = base64.b64decode(encoded, validate=True).decode("utf-8")
        return json.loads(text)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail=BAD_B64_MESSAGE)


async def parse_body(request: Request, model: Type[M]) -> M:
    """Parse the request body (raw JSON or ``data_b64``) into ``model``."""
    try:
        raw = await request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="The request body must be JSON.")
    data = decode_b64_payload(raw)
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise RequestValidationError(e.errors())
