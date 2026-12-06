"""An XMP sidecar, uploaded with each file, that tells Immich what Photos shows.

Immich reads a sidecar before the file's own metadata, each time it extracts metadata: the date,
place and caption a photo has in Photos hold, even for a video whose file says UTC.
"""

from xml.sax.saxutils import escape, quoteattr

from immich_icloud_sync.rules.metadata import Metadata

TEMPLATE = """<?xpacket begin='﻿' id='W5M0MpCehiHzreSzNTczkc9d'?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:exif="http://ns.adobe.com/exif/1.0/"
    xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"
    xmlns:dc="http://purl.org/dc/elements/1.1/"
{attributes}>{caption}
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end='w'?>
"""
CAPTION = (
    '\n   <dc:description><rdf:Alt><rdf:li xml:lang="x-default">{text}</rdf:li></rdf:Alt>'
    "</dc:description>"
)


def sidecar(shown: Metadata) -> bytes:
    taken = shown.taken_at.isoformat(timespec="milliseconds")
    if shown.taken_at.microsecond == 0:
        taken = shown.taken_at.isoformat(timespec="seconds")
    attributes = {"exif:DateTimeOriginal": taken, "photoshop:DateCreated": taken}
    if shown.place is not None:
        attributes["exif:GPSLatitude"] = _coordinate(shown.place.latitude, "NS")
        attributes["exif:GPSLongitude"] = _coordinate(shown.place.longitude, "EW")
    lines = "\n".join(f"    {name}={quoteattr(value)}" for name, value in attributes.items())
    caption = CAPTION.format(text=escape(shown.description)) if shown.description else ""
    return TEMPLATE.format(attributes=lines, caption=caption).encode()


def _coordinate(value: float, hemispheres: str) -> str:
    """EXIF in XMP writes degrees and decimal minutes: 48,51.50400N."""
    degrees, minutes = divmod(abs(value) * 60, 60)
    return f"{int(degrees)},{minutes:.5f}{hemispheres[value < 0]}"
