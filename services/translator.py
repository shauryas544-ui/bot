import os
import re
import time
import uuid
import random
import logging
import threading
import asyncio
import contextlib
import urllib.parse
from typing import Dict, List, Optional, Tuple, Any, Callable
from concurrent.futures import ThreadPoolExecutor
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup, NavigableString, Comment
import docx
import ebooklib
from ebooklib import epub
from deep_translator import GoogleTranslator, MyMemoryTranslator
from deep_translator.exceptions import TooManyRequests, RequestError
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TimedOut

from config import MAX_CHUNK_CHARS, TEMP_DIR

logger = logging.getLogger("telegram_doc_bot.translator")

# ---------------------------------------------------------------------------
# Rate Limiting & HTTP Connection Pooling
# ---------------------------------------------------------------------------

_session_lock = threading.Lock()
_last_request_time = 0.0
_MIN_REQUEST_INTERVAL = 0.025  # Balanced ~40 req/s cap to prevent Google 429 bans on shared cloud IPs

# Persistent HTTP Session with bounded connection pooling
_http_session = requests.Session()
_retries = Retry(total=1, backoff_factor=0.1, status_forcelist=[502, 503, 504])
_adapter = HTTPAdapter(pool_connections=64, pool_maxsize=64, max_retries=_retries)
_http_session.mount("https://", _adapter)
_http_session.mount("http://", _adapter)

ANDROID_USER_AGENTS = [
    "GoogleTranslate/6.28.0.RC05.352494548 (Linux; U; Android 11; Pixel 5)",
    "GoogleTranslate/6.29.0.RC02.355123456 (Linux; U; Android 12; Pixel 6)",
    "GoogleTranslate/6.30.0.RC01.358765432 (Linux; U; Android 13; Pixel 7)",
    "GoogleTranslate/6.31.0.RC03.361998877 (Linux; U; Android 14; Pixel 8)",
]

WEB_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
]

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\xad]")
_STRICT_DELIM_SPLIT_RE = re.compile(r"\n*[⟦【]\s*§\s*[⟧】]\n*")


def _get_android_headers() -> Dict[str, str]:
    return {
        "User-Agent": random.choice(ANDROID_USER_AGENTS),
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        "Accept": "*/*",
    }


def _get_web_headers() -> Dict[str, str]:
    return {
        "User-Agent": random.choice(WEB_USER_AGENTS),
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        "Accept": "*/*",
    }


def _clean_control_chars(text: str) -> str:
    """Strip invisible PDF/document control characters that trigger 400 errors or truncation."""
    if not text:
        return ""
    return _CONTROL_CHAR_RE.sub("", text)


def _has_translatable_letters(text: str) -> bool:
    """Returns True if text contains at least one alphabetic/letter character."""
    return any(ch.isalpha() for ch in text)


def _throttle_request() -> None:
    """Enforce thread-safe rate spacing without blocking other threads while sleeping."""
    global _last_request_time
    sleep_needed = 0.0
    with _session_lock:
        now = time.time()
        target_time = max(now, _last_request_time + _MIN_REQUEST_INTERVAL)
        sleep_needed = target_time - now
        _last_request_time = target_time

    if sleep_needed > 0:
        time.sleep(sleep_needed)


# ---------------------------------------------------------------------------
# Core Translation Engine with In-Memory LRU Cache & Fault Tolerance
# ---------------------------------------------------------------------------

_TRANSLATION_CACHE: Dict[Tuple[str, str, str], str] = {}
_CACHE_LOCK = threading.Lock()
_MAX_CACHE_SIZE = 10000


def _get_from_cache(text: str, target_lang: str, source_lang: str) -> Optional[str]:
    """Retrieve pre-translated text from in-memory cache for instant 0ms responses."""
    key = (source_lang, target_lang, text)
    with _CACHE_LOCK:
        return _TRANSLATION_CACHE.get(key)


def _put_into_cache(text: str, target_lang: str, source_lang: str, translated: str) -> None:
    """Store translation in in-memory cache with bounded size."""
    if not text or not translated:
        return
    key = (source_lang, target_lang, text)
    with _CACHE_LOCK:
        if len(_TRANSLATION_CACHE) >= _MAX_CACHE_SIZE:
            try:
                for k in list(_TRANSLATION_CACHE.keys())[:1000]:
                    del _TRANSLATION_CACHE[k]
            except Exception:
                pass
        _TRANSLATION_CACHE[key] = translated


def clear_translation_cache() -> None:
    """Clears the in-memory translation cache."""
    with _CACHE_LOCK:
        _TRANSLATION_CACHE.clear()


# Language locale mapping for MyMemory fallback
MYMEMORY_LOCALES: Dict[str, str] = {
    "hi": "hi-IN",
    "en": "en-GB",
    "es": "es-ES",
    "fr": "fr-FR",
    "de": "de-DE",
    "ru": "ru-RU",
    "ar": "ar-SA",
    "bn": "bn-IN",
    "mr": "mr-IN",
}


def _parse_clients5_entry(entry: Any) -> Optional[str]:
    """Extracts translated text from a single clients5.google.com/translate_a/t result item."""
    if isinstance(entry, list) and len(entry) > 0 and isinstance(entry[0], str):
        return entry[0]
    if isinstance(entry, str):
        return entry
    return None


def _translate_single_chunk_raw(
    text: str,
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 5,
) -> Tuple[str, bool]:
    """
    Translates a single block of text (<= MAX_CHUNK_CHARS).
    Returns (translated_text, succeeded_flag) so callers never cache untranslated fallbacks.
    """
    if not text or not text.strip():
        return text, True

    clean_text = _clean_control_chars(text).strip()
    if not clean_text:
        return text, True

    if not _has_translatable_letters(clean_text):
        return text, True

    target_lang = target_lang.lower().strip()
    source_lang = source_lang.lower().strip() if source_lang else "auto"

    # 1. Check in-memory cache for instant 0ms return
    cached = _get_from_cache(clean_text, target_lang, source_lang)
    if cached is not None:
        return cached, True

    # Guard against oversized inputs exceeding Google's reliable single-call window
    if len(clean_text) > MAX_CHUNK_CHARS:
        sub_chunks, sub_seps = split_text_with_separators(clean_text, max_chars=MAX_CHUNK_CHARS)
        if len(sub_chunks) > 1:
            translated_subs: List[str] = []
            all_ok = True
            for sc in sub_chunks:
                t_sc, ok_sc = _translate_single_chunk_raw(sc, target_lang=target_lang, source_lang=source_lang, retries=retries)
                translated_subs.append(t_sc)
                if not ok_sc:
                    all_ok = False
            joined = translated_subs[0] + "".join(s + p for s, p in zip(sub_seps, translated_subs[1:]))
            if all_ok:
                _put_into_cache(clean_text, target_lang, source_lang, joined)
            return joined, all_ok

    last_exception: Optional[Exception] = None
    post_body = urllib.parse.urlencode({"q": clean_text})

    for attempt in range(retries):
        # Engine 1: clients5 dict-chrome-ex (fast, accurate, handles long text cleanly)
        try:
            _throttle_request()
            c5_chrome_url = f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={source_lang}&tl={target_lang}"
            resp = _http_session.post(c5_chrome_url, data=post_body, headers=_get_web_headers(), timeout=15)
            if resp.status_code == 200:
                c5_data = resp.json()
                if isinstance(c5_data, list) and len(c5_data) > 0:
                    parsed = _parse_clients5_entry(c5_data[0])
                    if parsed is not None:
                        _put_into_cache(clean_text, target_lang, source_lang, parsed)
                        return parsed, True
        except Exception as exc:
            last_exception = exc
            logger.debug(f"clients5 dict-chrome-ex attempt {attempt + 1} failed: {exc}")

        # Engine 2: translate.googleapis.com Android client=at (note: client=it returns 400 and is avoided)
        try:
            _throttle_request()
            at_url = f"https://translate.googleapis.com/translate_a/single?client=at&sl={source_lang}&tl={target_lang}&dt=t"
            resp = _http_session.post(at_url, data=post_body, headers=_get_android_headers(), timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                    parts = [p[0] for p in data[0] if p and len(p) > 0 and p[0]]
                    if parts:
                        res = "".join(parts)
                        _put_into_cache(clean_text, target_lang, source_lang, res)
                        return res, True
        except Exception as exc:
            last_exception = exc
            logger.debug(f"translate.googleapis.com client=at attempt {attempt + 1} failed: {exc}")

        # Engine 3: clients5 client=at
        try:
            _throttle_request()
            c5_at_url = f"https://clients5.google.com/translate_a/t?client=at&sl={source_lang}&tl={target_lang}"
            resp = _http_session.post(c5_at_url, data=post_body, headers=_get_android_headers(), timeout=15)
            if resp.status_code == 200:
                c5_data = resp.json()
                if isinstance(c5_data, list) and len(c5_data) > 0:
                    parsed = _parse_clients5_entry(c5_data[0])
                    if parsed is not None:
                        _put_into_cache(clean_text, target_lang, source_lang, parsed)
                        return parsed, True
        except Exception as exc:
            last_exception = exc
            logger.debug(f"clients5 client=at attempt {attempt + 1} failed: {exc}")

        # Engine 4: translate.googleapis.com client=gtx (only try on retry attempts if primary endpoints failed)
        if attempt >= 1:
            try:
                _throttle_request()
                gtx_url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={source_lang}&tl={target_lang}&dt=t"
                resp = _http_session.post(gtx_url, data=post_body, headers=_get_web_headers(), timeout=12)
                if resp.status_code == 200:
                    data = resp.json()
                    if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                        parts = [p[0] for p in data[0] if p and len(p) > 0 and p[0]]
                        if parts:
                            res = "".join(parts)
                            _put_into_cache(clean_text, target_lang, source_lang, res)
                            return res, True
            except Exception as exc:
                last_exception = exc
                logger.debug(f"translate.googleapis.com client=gtx attempt {attempt + 1} failed: {exc}")

        # Engine 5: deep-translator GoogleTranslator (4900 char hard limit)
        if len(clean_text) <= 4900 and attempt >= 1:
            try:
                _throttle_request()
                translator = GoogleTranslator(source=source_lang, target=target_lang)
                translated = translator.translate(clean_text)
                if translated:
                    _put_into_cache(clean_text, target_lang, source_lang, translated)
                    return translated, True
            except Exception as exc:
                last_exception = exc
                logger.debug(f"GoogleTranslator fallback failed on attempt {attempt + 1}: {exc}")

        # Engine 6: MyMemoryTranslator (500 char hard limit)
        if target_lang in MYMEMORY_LOCALES and len(clean_text) <= 490 and attempt >= 2:
            try:
                _throttle_request()
                mm_target = MYMEMORY_LOCALES[target_lang]
                mm_source = MYMEMORY_LOCALES.get(source_lang, "en-GB") if source_lang != "auto" else "en-GB"
                mm = MyMemoryTranslator(source=mm_source, target=mm_target)
                mm_res = mm.translate(clean_text)
                if mm_res:
                    _put_into_cache(clean_text, target_lang, source_lang, mm_res)
                    return mm_res, True
            except Exception as mm_err:
                logger.debug(f"MyMemory fallback failed on attempt {attempt + 1}: {mm_err}")

        # Exponential backoff with jitter before next retry (up to ~3.5s)
        if attempt < retries - 1:
            backoff_sleep = min(0.35 * (2 ** attempt) + random.uniform(0.05, 0.25), 3.5)
            time.sleep(backoff_sleep)

    logger.warning(f"Translation engines exhausted after {retries} attempts, preserving source text. Error: {last_exception}")
    return text, False


def _translate_single_chunk(text: str, target_lang: str, source_lang: str = "auto", retries: int = 5) -> str:
    """
    Translates a single block of text, returning source text gracefully if all engines fail.
    """
    res, _ = _translate_single_chunk_raw(text, target_lang=target_lang, source_lang=source_lang, retries=retries)
    return res


_REAL_TRANSLATE_SINGLE_CHUNK = _translate_single_chunk


def _translate_batch_native_api(
    texts: List[str],
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 3,
) -> Optional[List[str]]:
    """
    Uses Google clients5 native multi-'q' POST API to translate multiple segments in one request
    with guaranteed 1-to-1 positional output and zero delimiter mangling.
    Returns None if unavailable or count mismatches so caller can safely fall back.
    """
    if not texts:
        return []

    target_lang = target_lang.lower().strip()
    source_lang = source_lang.lower().strip() if source_lang else "auto"
    cleaned_inputs = [_clean_control_chars(t).strip() for t in texts]
    payload = urllib.parse.urlencode([("q", t) for t in cleaned_inputs])

    endpoints = [
        (f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={source_lang}&tl={target_lang}", _get_web_headers),
        (f"https://clients5.google.com/translate_a/t?client=at&sl={source_lang}&tl={target_lang}", _get_android_headers),
    ]

    for attempt in range(retries):
        for url, hdr_fn in endpoints:
            try:
                _throttle_request()
                resp = _http_session.post(url, data=payload, headers=hdr_fn(), timeout=15)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if not isinstance(data, list) or len(data) != len(texts):
                    continue
                parsed_out: List[str] = []
                valid = True
                for item in data:
                    val = _parse_clients5_entry(item)
                    if val is None:
                        valid = False
                        break
                    parsed_out.append(val)
                if valid and len(parsed_out) == len(texts):
                    return parsed_out
            except Exception as exc:
                logger.debug(f"Native multi-q batch attempt {attempt + 1} failed: {exc}")

        if attempt < retries - 1:
            time.sleep(min(0.3 * (2 ** attempt) + random.uniform(0.05, 0.2), 2.0))

    return None


def split_text_with_separators(text: str, max_chars: int = MAX_CHUNK_CHARS) -> Tuple[List[str], List[str]]:
    """
    Slices long strings into blocks (<= max_chars) without breaking words or sentences,
    while recording the exact separator ('\\n\\n', '\\n', ' ', or '') between adjacent chunks.
    """
    if len(text) <= max_chars:
        return [text], []

    chunks: List[str] = []
    separators: List[str] = []

    def _emit(piece: str, sep_before: str) -> None:
        if chunks:
            separators.append(sep_before)
        chunks.append(piece)

    def _split_words(segment: str, first_sep: str) -> None:
        words = segment.split(" ")
        w_chunk = ""
        next_sep = first_sep
        for w in words:
            if len(w) > max_chars:
                if w_chunk:
                    _emit(w_chunk, next_sep)
                    next_sep = " "
                    w_chunk = ""
                for i in range(0, len(w), max_chars):
                    _emit(w[i:i + max_chars], next_sep if i == 0 else "")
                    next_sep = ""
                next_sep = " "
                continue

            w_cand = f"{w_chunk} {w}" if w_chunk else w
            if len(w_cand) <= max_chars:
                w_chunk = w_cand
            else:
                if w_chunk:
                    _emit(w_chunk, next_sep)
                    next_sep = " "
                w_chunk = w
        if w_chunk:
            _emit(w_chunk, next_sep)

    def _split_sentences(line: str, first_sep: str) -> None:
        sentences = re.split(r"(?<=[.!?]) +", line)
        sent_chunk = ""
        next_sep = first_sep
        for sent in sentences:
            sent_cand = f"{sent_chunk} {sent}" if sent_chunk else sent
            if len(sent_cand) <= max_chars:
                sent_chunk = sent_cand
                continue

            if sent_chunk:
                _emit(sent_chunk, next_sep)
                next_sep = " "
                sent_chunk = ""

            if len(sent) <= max_chars:
                sent_chunk = sent
            else:
                _split_words(sent, next_sep)
                next_sep = " "

        if sent_chunk:
            _emit(sent_chunk, next_sep)

    def _split_lines(paragraph: str, first_sep: str) -> None:
        lines = paragraph.split("\n")
        line_chunk = ""
        next_sep = first_sep
        for line in lines:
            line_cand = f"{line_chunk}\n{line}" if line_chunk else line
            if len(line_cand) <= max_chars:
                line_chunk = line_cand
                continue

            if line_chunk:
                _emit(line_chunk, next_sep)
                next_sep = "\n"
                line_chunk = ""

            if len(line) <= max_chars:
                line_chunk = line
            else:
                _split_sentences(line, next_sep)
                next_sep = "\n"

        if line_chunk:
            _emit(line_chunk, next_sep)

    paragraphs = text.split("\n\n")
    current_chunk = ""
    next_para_sep = "\n\n"

    for paragraph in paragraphs:
        candidate = f"{current_chunk}\n\n{paragraph}" if current_chunk else paragraph
        if len(candidate) <= max_chars:
            current_chunk = candidate
            continue

        if current_chunk:
            _emit(current_chunk, next_para_sep)
            next_para_sep = "\n\n"
            current_chunk = ""

        if len(paragraph) <= max_chars:
            current_chunk = paragraph
        else:
            _split_lines(paragraph, next_para_sep)
            next_para_sep = "\n\n"

    if current_chunk:
        _emit(current_chunk, next_para_sep)

    return chunks, separators


def split_text_into_chunks(text: str, max_chars: int = MAX_CHUNK_CHARS) -> List[str]:
    """
    Slices long strings into blocks (max max_chars) without breaking words or sentences.
    First splits on paragraph breaks, then newlines, then sentences, then words.
    """
    chunks, _ = split_text_with_separators(text, max_chars=max_chars)
    return chunks


def translate_text(text: str, target_lang: str, source_lang: str = "auto") -> str:
    """
    Chunked Text Processor:
    Slices long strings into blocks (max 3,500 chars), translates concurrently with batches,
    and preserves original chunk separators exactly.
    """
    if not text or not text.strip():
        return text

    chunks, separators = split_text_with_separators(text, max_chars=MAX_CHUNK_CHARS)
    if len(chunks) == 1:
        return _translate_single_chunk(chunks[0], target_lang=target_lang, source_lang=source_lang)

    translated_parts = translate_batch(
        chunks,
        target_lang=target_lang,
        source_lang=source_lang,
        max_workers=6,
    )
    if len(translated_parts) != len(chunks):
        return "\n\n".join(translated_parts)
    return translated_parts[0] + "".join(sep + part for sep, part in zip(separators, translated_parts[1:]))


def translate_batch(
    texts: List[str],
    target_lang: str,
    source_lang: str = "auto",
    max_chars: int = MAX_CHUNK_CHARS,
    progress_batch_callback: Optional[Callable[[int, int], None]] = None,
    max_workers: int = 6,
) -> List[str]:
    """
    Translates a list of texts reliably and concurrently.
    Features:
    - Pre-checks in-memory LRU cache (never caches failed untranslated fallbacks).
    - Automatically splits oversized items (> max_chars) into sub-chunks before API calls.
    - Uses Google clients5 native multi-q array POST API first (zero delimiter corruption).
    - Falls back gracefully to strict ⟦§⟧ delimited batching, then binary-split / bounded item translation.
    - Caps concurrency to avoid Google 429 rate-limit drops mid-document.
    """
    if not texts:
        return []

    effective_max_chars = min(max_chars, MAX_CHUNK_CHARS)
    results: List[Optional[str]] = [None] * len(texts)
    DELIM = "\n\n⟦§⟧\n\n"
    MAX_ITEMS_PER_BATCH = 35

    # Step 1: Resolve empty, punctuation-only, and cached items immediately
    uncached_indices: List[int] = []
    for idx, t in enumerate(texts):
        if not t or not t.strip():
            results[idx] = t
            continue
        cleaned = _clean_control_chars(t).strip()
        if not cleaned or not _has_translatable_letters(cleaned):
            results[idx] = t
            continue
        cached = _get_from_cache(cleaned, target_lang, source_lang)
        if cached is not None:
            results[idx] = cached
        else:
            uncached_indices.append(idx)

    if not uncached_indices:
        if progress_batch_callback:
            progress_batch_callback(1, 1)
        return [r if r is not None else "" for r in results]

    # Step 2: Expand oversized items (> effective_max_chars) into sub-chunks so nothing exceeds API limits
    expanded_entries: List[Tuple[int, int, str]] = []  # (orig_idx, sub_idx, chunk_text)
    oversized_meta: Dict[int, List[str]] = {}  # orig_idx -> separators between sub-chunks

    for idx in uncached_indices:
        cleaned = _clean_control_chars(texts[idx]).strip()
        if len(cleaned) > effective_max_chars:
            sub_chunks, sub_seps = split_text_with_separators(cleaned, max_chars=effective_max_chars)
            oversized_meta[idx] = sub_seps
            for sub_idx, sc in enumerate(sub_chunks):
                expanded_entries.append((idx, sub_idx, sc))
        else:
            expanded_entries.append((idx, 0, cleaned))

    # Step 3: Group entries into bounded batches (both char limit and item-count limit)
    batches: List[List[Tuple[int, int, str]]] = []
    curr_batch: List[Tuple[int, int, str]] = []
    curr_len = 0

    for entry in expanded_entries:
        _, _, c_txt = entry
        t_len = len(c_txt)

        if t_len >= effective_max_chars:
            if curr_batch:
                batches.append(curr_batch)
                curr_batch = []
                curr_len = 0
            batches.append([entry])
            continue

        if curr_batch and (curr_len + t_len > effective_max_chars or len(curr_batch) >= MAX_ITEMS_PER_BATCH):
            batches.append(curr_batch)
            curr_batch = []
            curr_len = 0

        curr_batch.append(entry)
        curr_len += t_len + len(DELIM)

    if curr_batch:
        batches.append(curr_batch)

    total_batches = len(batches)
    completed_counter = [0]
    progress_lock = threading.Lock()
    use_native_multiq = _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK

    def _translate_items_with_split(
        items: List[Tuple[int, int, str]],
    ) -> List[Tuple[int, int, str]]:
        """
        Translates a list of (orig_idx, sub_idx, text) items:
        1) Native multi-q POST (when _translate_single_chunk is not mocked).
        2) Strict ⟦§⟧ DELIM batching (with anti-passthrough validation).
        3) Recursive binary split -> single-item translation (no nested thread explosion).
        """
        if not items:
            return []

        if len(items) == 1:
            o_idx, s_idx, o_txt = items[0]
            if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK:
                trans, ok = _translate_single_chunk_raw(o_txt, target_lang=target_lang, source_lang=source_lang)
                if ok:
                    _put_into_cache(o_txt, target_lang, source_lang, trans)
            else:
                trans = _translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang)
                if trans and trans != o_txt:
                    _put_into_cache(o_txt, target_lang, source_lang, trans)
            return [(o_idx, s_idx, trans)]

        texts_only = [it[2] for it in items]

        # Path 1: Native multi-q batch API (zero delimiter corruption)
        if use_native_multiq:
            native_parts = _translate_batch_native_api(
                texts_only, target_lang=target_lang, source_lang=source_lang
            )
            if native_parts is not None and len(native_parts) == len(items):
                out_list: List[Tuple[int, int, str]] = []
                for (o_idx, s_idx, o_txt), part in zip(items, native_parts):
                    _put_into_cache(o_txt, target_lang, source_lang, part)
                    out_list.append((o_idx, s_idx, part))
                return out_list

        # Path 2: Delimited batch (avoid inputs already containing delimiter glyphs)
        can_use_delim = not any(("⟦" in t or "⟧" in t or "【§】" in t) for t in texts_only)
        if can_use_delim:
            combined = DELIM.join(texts_only)
            if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK:
                trans_combined, ok = _translate_single_chunk_raw(
                    combined, target_lang=target_lang, source_lang=source_lang
                )
            else:
                trans_combined = _translate_single_chunk(
                    combined, target_lang=target_lang, source_lang=source_lang
                )
                ok = True

            if ok and trans_combined:
                parts = [p.strip() for p in _STRICT_DELIM_SPLIT_RE.split(trans_combined)]
                if len(parts) == len(items):
                    out_list = []
                    for (o_idx, s_idx, o_txt), part in zip(items, parts):
                        if part:
                            _put_into_cache(o_txt, target_lang, source_lang, part)
                            out_list.append((o_idx, s_idx, part))
                        else:
                            t_single, ok_single = (
                                _translate_single_chunk_raw(o_txt, target_lang=target_lang, source_lang=source_lang)
                                if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK
                                else (_translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang), True)
                            )
                            if ok_single:
                                _put_into_cache(o_txt, target_lang, source_lang, t_single)
                            out_list.append((o_idx, s_idx, t_single))
                    return out_list

        # Path 3: Recursive binary split (if batch > 4 items) or bounded sequential translation
        if len(items) > 4:
            mid = len(items) // 2
            return _translate_items_with_split(items[:mid]) + _translate_items_with_split(items[mid:])

        out_fallback: List[Tuple[int, int, str]] = []
        for o_idx, s_idx, o_txt in items:
            if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK:
                t_s, ok_s = _translate_single_chunk_raw(o_txt, target_lang=target_lang, source_lang=source_lang)
                if ok_s:
                    _put_into_cache(o_txt, target_lang, source_lang, t_s)
            else:
                t_s = _translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang)
                if t_s and t_s != o_txt:
                    _put_into_cache(o_txt, target_lang, source_lang, t_s)
            out_fallback.append((o_idx, s_idx, t_s))
        return out_fallback

    def _execute_one_batch(batch_items: List[Tuple[int, int, str]]) -> List[Tuple[int, int, str]]:
        res = _translate_items_with_split(batch_items)
        with progress_lock:
            completed_counter[0] += 1
            if progress_batch_callback:
                progress_batch_callback(completed_counter[0], total_batches)
        return res

    # Step 4: Execute batches with safe bounded concurrency
    oversized_collected: Dict[int, Dict[int, str]] = {}

    if total_batches == 1:
        batch_outputs = [_execute_one_batch(batches[0])]
    else:
        num_workers = min(max_workers, total_batches, 6)
        with ThreadPoolExecutor(max_workers=num_workers) as executor:
            batch_outputs = list(executor.map(_execute_one_batch, batches))

    for b_res in batch_outputs:
        for o_idx, s_idx, trans_val in b_res:
            if o_idx in oversized_meta:
                oversized_collected.setdefault(o_idx, {})[s_idx] = trans_val
            else:
                results[o_idx] = trans_val

    # Reassemble oversized items using their exact preserved separators
    for o_idx, seps in oversized_meta.items():
        sub_map = oversized_collected.get(o_idx, {})
        ordered_parts = [sub_map.get(i, "") for i in range(len(seps) + 1)]
        results[o_idx] = ordered_parts[0] + "".join(s + p for s, p in zip(seps, ordered_parts[1:]))

    return [r if r is not None else "" for r in results]


# ---------------------------------------------------------------------------
# Progress Tracking Subsystem
# ---------------------------------------------------------------------------

def make_progress_bar(percent: int, length: int = 10) -> str:
    """Returns a visual progress bar, e.g. [▓▓▓▓▓░░░░░]"""
    percent = max(0, min(100, int(percent)))
    filled = int(round(length * percent / 100))
    filled = max(0, min(length, filled))
    return "▓" * filled + "░" * (length - filled)


def escape_markdown(text: str) -> str:
    """Sanitizes text to avoid Telegram Markdown entity parsing errors."""
    for ch in ("*", "_", "`", "[", "]", "(", ")"):
        text = text.replace(ch, " ")
    return text.strip()


def format_progress_message(filename: str, lang_name: str, percent: int, detail: str = "") -> str:
    """Constructs a clean, informative progress message for Telegram."""
    clean_filename = filename.replace("`", "'")
    bar = make_progress_bar(percent)
    msg = (
        f"⏳ *Translating `{clean_filename}` to {lang_name}...*\n\n"
        f"`[{bar}]` *{percent}%*\n"
    )
    if detail:
        clean_detail = escape_markdown(detail)
        msg += f"📖 _{clean_detail}_\n\n"
    else:
        msg += "\n"
    msg += "_Please wait, preserving document structure & layout..._"
    return msg


class ProgressTracker:
    """
    Thread-safe progress tracker that throttles updates to Telegram
    to prevent HTTP 429 flood control errors while providing real-time feedback.
    """
    def __init__(
        self,
        bot: Any,
        chat_id: int,
        message_id: int,
        filename: str,
        lang_name: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.filename = filename
        self.lang_name = lang_name
        self.loop = loop
        self.last_update_time = 0.0
        self.last_percent = -1
        self._lock = threading.Lock()

    def update(self, percent: int, detail: str = "") -> None:
        """Called from worker thread to report progress."""
        if not self.bot:
            return
        percent = max(0, min(100, int(percent)))
        now = time.time()

        with self._lock:
            # Throttle rules:
            # 1. 100% always triggers
            # 2. First update triggers if percent != last_percent
            # 3. Otherwise: minimum 2.0s interval AND (>= 3% progress OR >= 5.0s elapsed)
            if self.last_percent != -1 and percent < 100:
                elapsed = now - self.last_update_time
                delta = abs(percent - self.last_percent)
                if elapsed < 2.0 or (delta < 3 and elapsed < 5.0):
                    return

            self.last_update_time = now
            self.last_percent = percent

        text = format_progress_message(self.filename, self.lang_name, percent, detail)
        try:
            if not self.loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._async_edit(text), self.loop)
        except RuntimeError:
            pass

    async def _async_edit(self, text: str) -> None:
        """Executes edit_message_text safely on the event loop with automatic plain text fallback."""
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
            )
        except BadRequest as exc:
            err_msg = str(exc).lower()
            if "can't parse entities" in err_msg or "entity" in err_msg:
                try:
                    await self.bot.edit_message_text(
                        chat_id=self.chat_id,
                        message_id=self.message_id,
                        text=text.replace("*", "").replace("_", "").replace("`", ""),
                        parse_mode=None,
                    )
                except Exception:
                    pass
            elif "not modified" not in err_msg and "message to edit not found" not in err_msg:
                logger.debug(f"Progress update ignored BadRequest: {exc}")
        except (RetryAfter, TimedOut) as exc:
            logger.debug(f"Progress update rate-limited or timed out: {exc}")
        except Exception as exc:
            logger.debug(f"Progress update failed: {exc}")


# ---------------------------------------------------------------------------
# Format-Specific Translation Processors
# ---------------------------------------------------------------------------

def translate_txt(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    TXT Translation: Reads text, translates in parallel batches, outputs translated file.
    Preserves exact chunk separators ('\\n\\n', '\\n', ' ') so paragraphs and words never glue together.
    """
    content = ""
    for enc in ["utf-8-sig", "utf-8", "cp1252", "latin-1"]:
        try:
            with open(input_path, "r", encoding=enc, errors="replace" if enc == "latin-1" else "strict") as f:
                content = f.read()
            break
        except (UnicodeDecodeError, Exception):
            continue

    chunks, separators = split_text_with_separators(content, max_chars=MAX_CHUNK_CHARS)
    total_chunks = len(chunks)

    if total_chunks == 0 or not content.strip():
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Split into {total_chunks} parts...")

    def on_txt_batch(b_cur: int, b_tot: int) -> None:
        if progress_callback:
            pct = 5 + int((b_cur / b_tot) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Part {b_cur} of {b_tot}")

    translated_parts = translate_batch(
        chunks,
        target_lang=target_lang,
        source_lang="auto",
        progress_batch_callback=on_txt_batch,
        max_workers=6,
    )

    if len(translated_parts) == len(chunks) and len(chunks) > 1:
        translated_content = translated_parts[0] + "".join(
            sep + part for sep, part in zip(separators, translated_parts[1:])
        )
    else:
        translated_content = "".join(translated_parts)

    if progress_callback:
        progress_callback(95, "Saving text file...")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(translated_content)

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def _iter_docx_table_paragraphs(table: Any) -> List[Any]:
    """Recursively extracts paragraphs from a DOCX table including nested tables."""
    found: List[Any] = []
    for row in table.rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                if p.text and p.text.strip():
                    found.append(p)
            for nested_table in cell.tables:
                found.extend(_iter_docx_table_paragraphs(nested_table))
    return found


def translate_docx(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    DOCX Translation:
    Iterates through body paragraphs, nested table cells, and headers/footers,
    translates reliably in batches, preserves styling, outputs translated docx file.
    """
    try:
        doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    raw_paras: List[Any] = [p for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        raw_paras.extend(_iter_docx_table_paragraphs(table))

    # Also include headers & footers (first/even/default)
    for section in getattr(doc, "sections", []):
        for hf_attr in (
            "header",
            "footer",
            "first_page_header",
            "first_page_footer",
            "even_page_header",
            "even_page_footer",
        ):
            hf = getattr(section, hf_attr, None)
            if hf is not None:
                try:
                    if getattr(hf, "is_linked_to_previous", False):
                        continue
                except Exception:
                    pass
                for p in getattr(hf, "paragraphs", []):
                    if p.text and p.text.strip():
                        raw_paras.append(p)
                for table in getattr(hf, "tables", []):
                    raw_paras.extend(_iter_docx_table_paragraphs(table))

    # Deduplicate by underlying XML element (handles merged table cells accurately)
    seen_xml_ids = set()
    all_paras = []
    for p in raw_paras:
        xml_id = id(getattr(p, "_p", p))
        if xml_id not in seen_xml_ids:
            seen_xml_ids.add(xml_id)
            all_paras.append(p)

    total_units = len(all_paras)

    if total_units == 0:
        doc.save(output_path)
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Discovered {total_units} paragraphs...")

    def _apply_translation_to_para(p: docx.text.paragraph.Paragraph, translated: str) -> None:
        # Clear any text inside w:hyperlink elements so untranslated link fragments do not linger
        p_xml = getattr(p, "_p", None)
        if p_xml is not None:
            w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            hyperlinks = p_xml.findall(f".//{w_ns}hyperlink")
            if hyperlinks and not p.runs:
                # Paragraph consists purely of hyperlink runs; update the first text run inside hyperlink
                t_elems = p_xml.findall(f".//{w_ns}t")
                if t_elems:
                    t_elems[0].text = translated
                    for extra_t in t_elems[1:]:
                        extra_t.text = ""
                    return
            for hl in hyperlinks:
                for extra_t in hl.findall(f".//{w_ns}t"):
                    extra_t.text = ""

        if len(p.runs) == 1:
            p.runs[0].text = translated
        elif len(p.runs) > 1:
            # Prefer the first non-empty text run to inherit actual text formatting
            target_idx = 0
            for idx, r in enumerate(p.runs):
                if r.text and r.text.strip():
                    target_idx = idx
                    break
            p.runs[target_idx].text = translated
            for idx, extra_run in enumerate(p.runs):
                if idx != target_idx:
                    extra_run.text = ""
        else:
            p.text = translated

    texts = [p.text for p in all_paras]

    def on_docx_batch(b_cur: int, b_tot: int) -> None:
        if progress_callback:
            pct = 5 + int((b_cur / b_tot) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Batch {b_cur}/{b_tot} ({total_units} paragraphs)")

    translated_texts = translate_batch(
        texts,
        target_lang=target_lang,
        progress_batch_callback=on_docx_batch,
        max_workers=6,
    )

    for p, trans in zip(all_paras, translated_texts):
        if trans:
            _apply_translation_to_para(p, trans)

    if progress_callback:
        progress_callback(95, "Saving DOCX document...")

    doc.save(output_path)

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


@contextlib.contextmanager
def safe_lxml_scope():
    """
    Context manager that wraps lxml.etree.SubElement during EPUB writing.
    Automatically scrubs any None attribute values, completely preventing:
    TypeError: Argument must be bytes or unicode, got 'NoneType'.
    """
    import lxml.etree as etree

    orig_subelement = etree.SubElement

    def _safe_subelement(parent, tag, attrib=None, nsmap=None, **extra):
        clean_attrib = {}
        if attrib:
            for k, v in attrib.items():
                if k is not None:
                    clean_attrib[str(k)] = str(v) if v is not None else ""
        if extra:
            for k, v in extra.items():
                if k is not None:
                    clean_attrib[str(k)] = str(v) if v is not None else ""
        return orig_subelement(parent, tag, clean_attrib, nsmap=nsmap)

    etree.SubElement = _safe_subelement
    try:
        yield
    finally:
        etree.SubElement = orig_subelement


def _sanitize_epub_book(book: Any, target_lang: str = "en") -> None:
    """
    Sanitizes EPUB metadata, manifest items, TOC links, and spine structures
    to guarantee that no NoneType attribute values exist anywhere.
    Completely prevents: TypeError: Argument must be bytes or unicode, got 'NoneType'.
    """
    target_lang = str(target_lang or "en")
    book.language = target_lang

    # 1. Identifier & UID
    if not getattr(book, "IDENTIFIER_ID", None):
        book.IDENTIFIER_ID = "book_id"
    else:
        book.IDENTIFIER_ID = str(book.IDENTIFIER_ID)

    if not getattr(book, "uid", None):
        book.uid = str(uuid.uuid4())
    else:
        book.uid = str(book.uid)

    # 2. Title & Direction
    if not getattr(book, "title", None):
        book.title = "Translated Document"
    else:
        book.title = str(book.title)

    if hasattr(book, "direction") and not getattr(book, "direction", None):
        book.direction = None

    # 3. Clean metadata dictionary
    cleaned_metadata: Dict[str, Dict[str, list]] = {}
    for ns, tags in getattr(book, "metadata", {}).items():
        cleaned_ns = str(ns) if ns is not None else ""
        cleaned_metadata[cleaned_ns] = {}
        if isinstance(tags, dict):
            for tag, val_list in tags.items():
                cleaned_tag = str(tag) if tag is not None else "item"
                cleaned_list = []
                if isinstance(val_list, list):
                    for entry in val_list:
                        if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                            val, extra = entry[0], entry[1]
                            clean_val = str(val) if val is not None else ""
                            clean_extra = {}
                            if isinstance(extra, dict):
                                for ek, ev in extra.items():
                                    if ek is not None:
                                        clean_extra[str(ek)] = str(ev) if ev is not None else ""
                            cleaned_list.append((clean_val, clean_extra))
                        elif isinstance(entry, (tuple, list)) and len(entry) == 1:
                            clean_val = str(entry[0]) if entry[0] is not None else ""
                            cleaned_list.append((clean_val, {}))
                cleaned_metadata[cleaned_ns][cleaned_tag] = cleaned_list
    book.metadata = cleaned_metadata

    # Ensure DC:language has the target language
    dc_ns = "http://purl.org/dc/elements/1.1/"
    if dc_ns not in book.metadata:
        book.metadata[dc_ns] = {}
    book.metadata[dc_ns]["language"] = [(target_lang, {})]

    # 4. Clean items
    for idx, item in enumerate(book.get_items(), start=1):
        if not getattr(item, "id", None):
            item.id = f"item_{idx}"
        else:
            item.id = str(item.id)

        if not getattr(item, "file_name", None):
            item.file_name = f"item_{idx}.xhtml"
        else:
            item.file_name = str(item.file_name)

        if not getattr(item, "media_type", None):
            item.media_type = "application/xhtml+xml"
        else:
            item.media_type = str(item.media_type)

        if hasattr(item, "lang"):
            if not getattr(item, "lang", None):
                item.lang = target_lang
            else:
                item.lang = str(item.lang)

        if hasattr(item, "title"):
            if not getattr(item, "title", None):
                item.title = ""
            else:
                item.title = str(item.title)

        if hasattr(item, "direction") and getattr(item, "direction", None) is None:
            item.direction = ""

        if hasattr(item, "links") and isinstance(item.links, list):
            clean_links = []
            for lnk in item.links:
                if isinstance(lnk, dict):
                    clean_links.append(
                        {str(k): (str(v) if v is not None else "") for k, v in lnk.items() if k is not None}
                    )
            item.links = clean_links

        if hasattr(item, "metas") and isinstance(item.metas, list):
            clean_metas = []
            for m in item.metas:
                if isinstance(m, dict):
                    clean_metas.append(
                        {str(k): (str(v) if v is not None else "") for k, v in m.items() if k is not None}
                    )
            item.metas = clean_metas

        if hasattr(item, "properties") and item.properties is not None:
            item.properties = [str(p) for p in item.properties if p is not None]

    # 5. Clean guide
    if hasattr(book, "guide") and isinstance(book.guide, list):
        clean_guide = []
        for g in book.guide:
            if isinstance(g, dict):
                clean_guide.append(
                    {str(k): (str(v) if v is not None else "") for k, v in g.items() if k is not None}
                )
        book.guide = clean_guide

    # 6. Clean spine
    clean_spine = []
    for s in book.spine:
        if isinstance(s, (tuple, list)) and len(s) >= 1:
            itm = s[0]
            if hasattr(itm, "id") and not itm.id:
                itm.id = f"spine_item_{uuid.uuid4().hex[:6]}"
            clean_spine.append(s)
        elif s:
            if hasattr(s, "id") and not s.id:
                s.id = f"spine_item_{uuid.uuid4().hex[:6]}"
            clean_spine.append(s)
    book.spine = clean_spine

    # 7. Clean table of contents (TOC) including Link and Section objects
    def _clean_toc_node(node: Any) -> None:
        if isinstance(node, (tuple, list)):
            if len(node) >= 2 and isinstance(node[1], (tuple, list)):
                _clean_toc_node(node[0])
                _clean_toc_node(node[1])
            else:
                for sub in node:
                    _clean_toc_node(sub)
        else:
            if hasattr(node, "uid") and not getattr(node, "uid", None):
                node.uid = f"nav_link_{uuid.uuid4().hex[:8]}"
            if hasattr(node, "href") and getattr(node, "href", None) is None:
                node.href = ""
            if hasattr(node, "title") and getattr(node, "title", None) is None:
                node.title = ""
            if hasattr(node, "id") and not getattr(node, "id", None):
                node.id = f"nav_item_{uuid.uuid4().hex[:8]}"
            if hasattr(node, "file_name") and getattr(node, "file_name", None) is None:
                node.file_name = ""

    if hasattr(book, "toc") and book.toc:
        _clean_toc_node(book.toc)


def translate_epub(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    EPUB Translation:
    - Iterates over ITEM_DOCUMENT items.
    - Uses BeautifulSoup on raw bytes to respect XML/HTML encodings automatically.
    - Translates inline-formatted paragraphs holistically so grammar & word order stay coherent.
    - Covers extended phrasing & structural tags without leaking comments/scripts/CDATA.
    - Sanitizes EPUB structures and wraps writer with safe_lxml_scope to avoid NoneType errors.
    """
    try:
        book = epub.read_epub(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid EPUB document: {exc}")

    doc_items = [item for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT)]
    valid_items = [
        item for item in doc_items
        if not (item.file_name.endswith("nav.xhtml") and not item.is_chapter())
    ]
    if not valid_items:
        valid_items = doc_items

    total_items = len(valid_items)
    if total_items == 0:
        _sanitize_epub_book(book, target_lang)
        with safe_lxml_scope():
            epub.write_epub(output_path, book)
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Discovered {total_items} section(s)...")

    block_tags_for_inline_merge = {
        "p", "h1", "h2", "h3", "h4", "h5", "h6",
        "li", "blockquote", "td", "th", "dt", "dd", "figcaption", "caption",
    }
    inline_phrasing_tags = {
        "span", "em", "strong", "b", "i", "a", "u", "small", "big",
        "font", "cite", "q", "mark", "s", "del", "ins", "sub", "sup",
    }
    target_tag_names = block_tags_for_inline_merge | inline_phrasing_tags | {
        "div", "section", "article", "title", "pre",
    }

    for item_idx, item in enumerate(valid_items, start=1):
        raw_content = item.get_content()
        if not raw_content:
            continue
        # Let BeautifulSoup detect XML/HTML charset from raw bytes instead of lossy utf-8 ignore decode
        soup = BeautifulSoup(raw_content, "html.parser")

        # Update html language attributes so e-readers render correct font & typography
        html_tag = soup.find("html")
        if html_tag:
            html_tag["lang"] = target_lang
            html_tag["xml:lang"] = target_lang

        # Ensure head has explicit utf-8 charset to prevent mojibake/garbled text
        head_tag = soup.find("head")
        if head_tag:
            if not head_tag.find("meta", charset=True):
                meta_tag = soup.new_tag("meta", charset="utf-8")
                head_tag.insert(0, meta_tag)
        else:
            head_tag = soup.new_tag("head")
            meta_tag = soup.new_tag("meta", charset="utf-8")
            head_tag.append(meta_tag)
            soup.insert(0, head_tag)

        candidate_tags = soup.find_all(lambda tag: tag.name in target_tag_names)

        # Collect translation units for this chapter
        # Unit types:
        # - ("tag", tag, text, None)
        # - ("inline_block", tag, serialized_text, (inline_map, empty_anchors))
        # - ("child", nav_string, text, None)
        units: List[Tuple[str, Any, str, Any]] = []
        claimed_descendant_ids = set()

        for tag in candidate_tags:
            if id(tag) in claimed_descendant_ids:
                continue

            child_tags = [c for c in tag.children if getattr(c, "name", None) is not None]
            if not child_tags:
                txt = tag.get_text()
                if txt and txt.strip():
                    units.append(("tag", tag, txt.strip(), None))
                continue

            # If this is a block element containing ONLY simple inline phrasing tags (no <br>, <img>, blocks),
            # serialize inline tags cleanly so the entire sentence translates coherently.
            if tag.name in block_tags_for_inline_merge:
                all_desc_tags = tag.find_all(True)
                only_inline = all(d.name in inline_phrasing_tags for d in all_desc_tags)
                if only_inline and all_desc_tags:
                    inline_map: Dict[int, Any] = {}
                    empty_anchors: List[Any] = []
                    parts_buf: List[str] = []
                    idx_counter = 0

                    for ch in list(tag.children):
                        if type(ch) is NavigableString:
                            parts_buf.append(str(ch))
                        elif getattr(ch, "name", None) in inline_phrasing_tags:
                            inner_txt = ch.get_text()
                            if inner_txt and inner_txt.strip():
                                # Only preserve tag attributes cleanly when inline tag has no nested tags
                                parts_buf.append(f"<i{idx_counter}>{inner_txt}</i{idx_counter}>")
                                inline_map[idx_counter] = ch
                                idx_counter += 1
                            else:
                                empty_anchors.append(ch)

                    serialized = " ".join("".join(parts_buf).split()).strip()
                    if serialized and idx_counter > 0:
                        for d in all_desc_tags:
                            claimed_descendant_ids.add(id(d))
                        units.append(("inline_block", tag, serialized, (inline_map, empty_anchors)))
                        continue

            for child in list(tag.children):
                if type(child) is NavigableString:
                    s = str(child).strip()
                    if s:
                        units.append(("child", child, s, None))

        total_units = len(units)
        if total_units > 0:
            texts = [u[2] for u in units]

            def on_chapter_batch(b_cur: int, b_tot: int) -> None:
                if progress_callback:
                    ratio = ((item_idx - 1) + (b_cur / b_tot)) / total_items
                    pct = 5 + int(ratio * 88)
                    pct = max(5, min(93, pct))
                    progress_callback(pct, f"Chapter {item_idx}/{total_items} • Batch {b_cur}/{b_tot}")

            translated_texts = translate_batch(
                texts,
                target_lang=target_lang,
                progress_batch_callback=on_chapter_batch,
            )

            marker_re = re.compile(r"<i(\d+)>(.*?)</i\1>", re.DOTALL)
            stray_marker_re = re.compile(r"</?i\d+>")

            for (u_type, elem, _, meta), trans in zip(units, translated_texts):
                if not trans:
                    continue
                if u_type == "tag":
                    elem.string = trans
                elif u_type == "inline_block":
                    inline_map, empty_anchors = meta
                    matches = list(marker_re.finditer(trans))
                    expected_keys = set(inline_map.keys())
                    matched_keys = {int(m.group(1)) for m in matches}

                    if expected_keys == matched_keys and len(matches) == len(expected_keys):
                        elem.clear()
                        for anc in empty_anchors:
                            elem.append(anc)
                        cursor = 0
                        for m in matches:
                            if m.start() > cursor:
                                plain_seg = stray_marker_re.sub("", trans[cursor:m.start()])
                                if plain_seg:
                                    elem.append(NavigableString(plain_seg))
                            k_idx = int(m.group(1))
                            inline_el = inline_map[k_idx]
                            inline_el.clear()
                            inline_el.append(NavigableString(m.group(2)))
                            elem.append(inline_el)
                            cursor = m.end()
                        if cursor < len(trans):
                            tail_seg = stray_marker_re.sub("", trans[cursor:])
                            if tail_seg:
                                elem.append(NavigableString(tail_seg))
                    else:
                        # Clean fallback: strip inline markers and keep full coherent sentence
                        clean_sentence = stray_marker_re.sub("", trans).strip()
                        elem.clear()
                        for anc in empty_anchors:
                            elem.append(anc)
                        elem.append(NavigableString(clean_sentence))
                else:
                    elem.replace_with(NavigableString(f" {trans} "))

        item.set_content(str(soup).encode("utf-8"))

        if progress_callback:
            pct = 5 + int((item_idx / total_items) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Finished Chapter {item_idx} of {total_items}")

    if progress_callback:
        progress_callback(95, "Sanitizing & packaging EPUB document...")

    _sanitize_epub_book(book, target_lang)

    with safe_lxml_scope():
        try:
            epub.write_epub(output_path, book)
        except Exception as write_err:
            logger.warning(f"Standard write_epub failed ({write_err}), trying safe compatibility options...")
            epub.write_epub(output_path, book, options={"epub3_landmark": False, "epub3_pages": False})

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def _clean_pdf_page_text(raw_txt: str) -> str:
    """
    Cleans pypdf extracted page text before translation:
    - Strips control characters & soft hyphens.
    - Heals end-of-line hyphenated words.
    - Unwraps visual hard line breaks within paragraphs while keeping paragraph breaks and bullet lists intact.
    """
    if not raw_txt:
        return ""
    txt = _clean_control_chars(raw_txt)
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    # Heal hyphenated line breaks like "inter-\nnational" -> "international"
    txt = re.sub(r"([A-Za-z])-\s*\n\s*([A-Za-z])", r"\1\2", txt)

    raw_paragraphs = re.split(r"\n\s*\n+", txt)
    cleaned_paras: List[str] = []
    bullet_start_re = re.compile(r"^(?:[-•*●▪◦]|\d+[.)]|\([a-zA-Z0-9]+\))\s+")

    for para in raw_paragraphs:
        lines = [ln.strip() for ln in para.split("\n") if ln.strip()]
        if not lines:
            continue
        merged_lines: List[str] = [lines[0]]
        for ln in lines[1:]:
            prev = merged_lines[-1]
            # Keep break before bullet/list items or after explicit terminal punctuation if short heading
            if bullet_start_re.match(ln) or bullet_start_re.match(prev):
                merged_lines.append(ln)
            elif len(prev) < 45 and prev[-1:] in ".:!?":
                merged_lines.append(ln)
            else:
                merged_lines[-1] = f"{prev} {ln}"
        cleaned_paras.append("\n".join(merged_lines))

    return "\n\n".join(cleaned_paras).strip()


def translate_pdf(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    Extracts and cleans text page-by-page from PDF using pypdf, translates content in reliable batches
    (automatically splitting dense pages > MAX_CHUNK_CHARS), and formats into a clean Word (.docx) document.
    """
    import pypdf
    try:
        reader = pypdf.PdfReader(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("The provided PDF has no pages.")

    if progress_callback:
        progress_callback(5, f"Reading {total_pages} page(s)...")

    # Extract and normalize all page texts
    page_texts: List[Tuple[int, str]] = []
    for i, page in enumerate(reader.pages, start=1):
        cleaned = _clean_pdf_page_text(page.extract_text() or "")
        if cleaned:
            page_texts.append((i, cleaned))

    doc = docx.Document()
    doc.add_heading("Translated Document", level=0)

    if not page_texts:
        doc.add_paragraph(
            "[Notice: No extractable text found in this PDF. It may contain scanned images or rasterized pages.]"
        )
    else:
        texts_to_translate = [pt[1] for pt in page_texts]

        def on_pdf_batch(b_cur: int, b_tot: int) -> None:
            if progress_callback:
                pct = 5 + int((b_cur / b_tot) * 88)
                pct = max(5, min(93, pct))
                progress_callback(pct, f"Translating page content ({b_cur}/{b_tot} batches)")

        translated_texts = translate_batch(
            texts_to_translate,
            target_lang=target_lang,
            progress_batch_callback=on_pdf_batch,
            max_workers=6,
        )

        for (page_num, _), translated in zip(page_texts, translated_texts):
            doc.add_heading(f"Page {page_num}", level=2)
            for para in translated.split("\n\n"):
                if para.strip():
                    doc.add_paragraph(para.strip())

    if progress_callback:
        progress_callback(95, "Compiling Word document...")

    doc.save(output_path)

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def translate_file(
    input_path: str,
    ext: str,
    target_lang: str,
    original_filename: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    Router for file translation based on extension.
    Outputs path to translated file in TEMP_DIR with a unique session ID
    to prevent file collision among concurrent users.
    PDF files are translated into formatted .docx for clean readability.
    """
    stem, _ = os.path.splitext(original_filename)
    safe_stem = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', stem)[:40] or "document"
    session_id = uuid.uuid4().hex[:8]
    ext = ext.lower()
    out_ext = ".docx" if ext == ".pdf" else ext
    output_filename = f"translated_{session_id}_{safe_stem}{out_ext}"
    output_path = os.path.join(TEMP_DIR, output_filename)

    try:
        if ext == ".txt":
            return translate_txt(input_path, output_path, target_lang, progress_callback=progress_callback)
        elif ext == ".docx":
            return translate_docx(input_path, output_path, target_lang, progress_callback=progress_callback)
        elif ext == ".epub":
            return translate_epub(input_path, output_path, target_lang, progress_callback=progress_callback)
        elif ext == ".pdf":
            return translate_pdf(input_path, output_path, target_lang, progress_callback=progress_callback)
        else:
            raise ValueError(f"Unsupported file format: {ext}")
    except Exception:
        # File Lifecycle: Clean up any partial output file if translation failed
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        raise


