"""Column types that mask credentials as a row is written (Trade D733: stored records too).

An exception's text carries the request URL and a vendor's reply can quote the key back, so error
columns are declared with these instead of masking at each write. The one redactor is
:mod:`utils.logging`.
"""

from sqlalchemy.types import JSON, Text, TypeDecorator

from utils.logging import redact_stored, redact_text


class RedactedText(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return redact_text(value) if isinstance(value, str) else value


class RedactedJSON(TypeDecorator):
    """Error fields only; every string with ``every_string`` (free text such as an execution log)."""

    impl = JSON
    cache_ok = True

    def __init__(self, every_string: bool = False):
        super().__init__()
        self.every_string = every_string

    def process_bind_param(self, value, dialect):
        return redact_stored(value, every_string=self.every_string)
