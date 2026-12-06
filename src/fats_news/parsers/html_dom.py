"""Parse HTML while preserving valid UTF-8 from publishers without declarations."""
import re
from lxml import html

_ENCODING = re.compile(rb"(?:charset\s*=|<\?xml[^>]*encoding\s*=)", re.I)


def html_document(body):
    encoding = None
    if isinstance(body, bytes) and not _ENCODING.search(body[:8192]):
        # Do not reinterpret declared legacy encodings. For an undeclared,
        # valid UTF-8 response, lxml's legacy default corrupts multilingual
        # labels. Invalid UTF-8 retains lxml's normal detection.
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            encoding = "utf-8"
    return html.fromstring(body, parser=html.HTMLParser(
        recover=True, no_network=True, encoding=encoding))
