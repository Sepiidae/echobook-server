"""Read-along (ARCHITECTURE.md §2.9, ADR 0005): the per-book sync map that ties audio time to
text, built in a queue job from the best source the book has.

Sources, best first, as `build.SOURCES` lists them:
1. `media_overlay`: the EPUB's own EPUB 3 Media Overlays (SMIL), one anchor per `<par>`.
2. `generated`: the `alignment.json` EchoBook's audiobook generator writes (tts/engine.py).

Forced alignment (speech-to-text fuzzy-matched to the ebook) and chapter alignment are not built
yet. They plug in as further sources: a function with the signature of `build.SourceBuilder`
appended to `build.SOURCES`; the job, the storage and the API stay as they are.
"""

SIDECAR = "sync.json"
ALIGNMENT = "alignment.json"
