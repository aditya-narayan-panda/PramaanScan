import json
import threading
import requests as _requests
import deep_translator
from functools import lru_cache
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter
from pydantic import BaseModel, Field
from deep_translator import GoogleTranslator, MyMemoryTranslator

router = APIRouter(prefix="/language", tags=["language"])

# ---------------------------------------------------------------------------
# deep_translator issues bare `requests.get(...)` calls with no timeout at
# all. If Google's free/unofficial translate endpoint is throttled or
# blocked from this server's IP (common for cloud/datacenter IPs, which is
# exactly what Render is), a single request can hang far longer than any
# user will wait - which is what "switching languages is very slow" usually
# turns out to be in practice. This gives deep_translator's own calls a hard
# timeout without touching the shared `requests` module used elsewhere in
# the app (we only replace the `requests` name inside deep_translator's
# module namespace, not the module itself).
# ---------------------------------------------------------------------------
class _TimeoutBoundRequests:
    def __getattr__(self, name):
        return getattr(_requests, name)

    def get(self, *args, **kwargs):
        kwargs.setdefault("timeout", 6)
        return _requests.get(*args, **kwargs)


deep_translator.requests = _TimeoutBoundRequests()

# Google Translate language codes for the Indian-language selector. These
# must match the codes the frontend's language switcher actually sends.
GOOGLE_CODES = {
    "hi", "or", "bn", "te", "ta", "mr", "gu", "kn", "ml", "pa", "as",
    "ur", "sa", "kok", "ne", "doi", "mai", "ks", "mni", "sat", "brx",
}

# deep_translator/Google Translate doesn't always use the same code the
# frontend does - e.g. Google only recognizes Konkani as "gom", not the
# "kok" code the language switcher sends. Translate requests were silently
# being skipped for Konkani because of this mismatch. Map here so the
# frontend's code stays the source of truth for cache keys everywhere else.
PROVIDER_CODE_ALIASES = {"kok": "gom"}


def _provider_code(target: str) -> str:
    return PROVIDER_CODE_ALIASES.get(target, target)

class TranslateRequest(BaseModel):
    texts: list[str] = Field(default_factory=list, max_length=100)
    target_language: str = Field(min_length=2, max_length=8)

class TranslateResponse(BaseModel):
    translations: list[str]

# ---------------------------------------------------------------------------
# Persistent disk cache.
#
# The frontend already caches translations for the lifetime of a browser tab,
# but every fresh page load / new visitor previously had to re-translate every
# UI string from scratch, one Google Translate HTTP call per string. That's
# what made switching languages feel slow. This cache persists translated
# strings to disk so they only ever need to be fetched from Google once per
# (text, language) pair, no matter how many users or deplo...restarts happen
# in between (as long as the underlying disk survives - it resets on a fresh
# Render deploy unless you attach a persistent disk; see note below).
# ---------------------------------------------------------------------------
_CACHE_PATH = Path(__file__).resolve().parents[3] / "data" / "translation_cache.json"
_cache_lock = threading.Lock()
_disk_cache: dict[str, str] = {}


def _load_disk_cache() -> None:
    global _disk_cache
    try:
        if _CACHE_PATH.exists():
            _disk_cache = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[language] failed to load translation cache: {exc}")
        _disk_cache = {}


def _save_disk_cache() -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(_disk_cache, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        print(f"[language] failed to save translation cache: {exc}")


_load_disk_cache()


def _cache_key(text: str, target: str) -> str:
    return f"{target}:{text}"


@lru_cache(maxsize=4096)
def _translate_one(text: str, target: str) -> str:
    if not text or target == "en":
        return text
    if target not in GOOGLE_CODES:
        return text

    try:
        result = GoogleTranslator(source="en", target=_provider_code(target)).translate(text)
        if result:
            return result
    except Exception as exc:
        print(f"[language] google translate failed for target={target!r}: {exc}")

    # Google's endpoint is an unofficial scraping target and can be
    # throttled or blocked outright from some server IPs. Fall back to a
    # different provider rather than silently showing untranslated English.
    try:
        result = MyMemoryTranslator(source="en", target=_provider_code(target)).translate(text)
        return result or text
    except Exception as exc:
        print(f"[language] mymemory translate failed for target={target!r}: {exc}")
        return text


# ---------------------------------------------------------------------------
# Batched translation.
#
# deep_translator makes one real HTTP request per call. Translating a page
# with, say, 120 unique strings previously meant 120 individual round trips
# to Google (only 8 running at once). Instead we join several short strings
# into a single request separated by newlines - which Google Translate
# reliably preserves - and split the result back apart. That turns ~120
# requests into a handful. Any string that already contains a newline, or
# whose translated line count doesn't match, safely falls back to being
# translated on its own.
# ---------------------------------------------------------------------------
_MAX_CHUNK_CHARS = 1800  # comfortably under Google Translate's request size limit


def _chunk_texts(texts: list[str]) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for text in texts:
        added_len = len(text) + 1
        if current and current_len + added_len > _MAX_CHUNK_CHARS:
            chunks.append(current)
            current, current_len = [], 0
        current.append(text)
        current_len += added_len
    if current:
        chunks.append(current)
    return chunks


def _translate_chunk(chunk: list[str], target: str) -> list[str] | None:
    """Translate several short strings in a single Google Translate call.

    Returns the translations in order, or None if the joined-and-split
    round trip didn't line up (caller should fall back per-string).
    """
    if not chunk:
        return []
    joined = "\n".join(chunk)
    try:
        result = GoogleTranslator(source="en", target=_provider_code(target)).translate(joined)
    except Exception as exc:
        print(f"[language] batch translate failed for target={target!r}: {exc}")
        return None
    parts = (result or "").split("\n")
    return parts if len(parts) == len(chunk) else None


@router.post("/translate", response_model=TranslateResponse)
def translate(request: TranslateRequest):
    target = request.target_language.lower()
    if target == "en" or not request.texts or target not in GOOGLE_CODES:
        return TranslateResponse(translations=request.texts)

    results: dict[str, str] = {}
    to_fetch: list[str] = []
    with _cache_lock:
        for text in request.texts:
            cached = _disk_cache.get(_cache_key(text, target))
            if cached is not None:
                results[text] = cached
            else:
                to_fetch.append(text)

    if to_fetch:
        batchable = [t for t in to_fetch if "\n" not in t]
        singles = [t for t in to_fetch if "\n" in t]
        chunks = _chunk_texts(batchable)
        newly_cached: dict[str, str] = {}

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(chunks) + len(singles)))) as pool:
            chunk_futures = [pool.submit(_translate_chunk, chunk, target) for chunk in chunks]
            single_futures = [pool.submit(_translate_one, t, target) for t in singles]
            chunk_results = [f.result() for f in chunk_futures]
            single_results = [f.result() for f in single_futures]

        for chunk, translated in zip(chunks, chunk_results):
            if translated is not None:
                for original, value in zip(chunk, translated):
                    newly_cached[original] = value or original
            else:
                # Joined call failed or lines didn't line up - retry one at a time.
                for original in chunk:
                    newly_cached[original] = _translate_one(original, target)

        for original, value in zip(singles, single_results):
            newly_cached[original] = value

        results.update(newly_cached)
        with _cache_lock:
            for original, value in newly_cached.items():
                _disk_cache[_cache_key(original, target)] = value
            _save_disk_cache()

    return TranslateResponse(translations=[results.get(t, t) for t in request.texts])
