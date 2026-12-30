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
from bs4 import BeautifulSoup, NavigableString, Comment, ProcessingInstruction
import docx
import ebooklib
from ebooklib import epub
from deep_translator import GoogleTranslator, MyMemoryTranslator
from deep_translator.exceptions import TooManyRequests, RequestError
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TimedOut

from config import MAX_CHUNK_CHARS, TEMP_DIR, normalize_language_code

logger = logging.getLogger("telegram_doc_bot.translator")

# ---------------------------------------------------------------------------
# Rate Limiting & HTTP Connection Pooling
# ---------------------------------------------------------------------------

_session_lock = threading.Lock()
_last_request_time = 0.0
_rate_limit_until = 0.0
_MIN_REQUEST_INTERVAL = 0.055  # Balanced ~18 req/s cap to prevent Google 429 bans on shared cloud IPs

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

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\xad\ufeff\ud800-\udfff]")
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_STRICT_DELIM_SPLIT_RE = re.compile(r"\n*[⟦【]\s*§\s*[⟧】]\n*")
_LIGATURE_TABLE = str.maketrans({
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
})
_MAX_URLENCODED_BYTES = 14000
_MYMEMORY_ERROR_MARKERS = (
    "MYMEMORY WARNING",
    "PLEASE SELECT TWO DISTINCT",
    "QUERY LENGTH LIMIT EXCEEDED",
    "INVALID LANGUAGE PAIR",
)


def _sanitize_xml_text(text: Optional[str]) -> str:
    """Removes control characters and lone surrogates that break DOCX/EPUB XML serializers."""
    if not text:
        return ""
    return _XML_ILLEGAL_RE.sub("", text)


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
    """Strips invisible control characters, lone UTF-16 surrogates, and PDF ligatures safely."""
    if not text:
        return ""
    cleaned = _CONTROL_CHAR_RE.sub("", text).translate(_LIGATURE_TABLE)
    return cleaned.encode("utf-8", "ignore").decode("utf-8", "ignore")


def _safe_urlencode(params: Any) -> str:
    """Safely UTF-8 encodes query/form parameters without ever raising UnicodeEncodeError on surrogates."""
    if isinstance(params, dict):
        cleaned = {
            k: (_clean_control_chars(v) if isinstance(v, str) else v)
            for k, v in params.items()
        }
    else:
        cleaned = [
            (k, _clean_control_chars(v) if isinstance(v, str) else v)
            for k, v in params
        ]
    return urllib.parse.urlencode(cleaned, encoding="utf-8", errors="ignore")


def _has_translatable_letters(text: str) -> bool:
    """Returns True if text contains at least one alphabetic/letter character."""
    return any(ch.isalpha() for ch in text)


def _note_rate_limit(cooldown: float = 0.8) -> None:
    """Signals all worker threads to pause briefly after upstream HTTP 429 / throttling."""
    global _rate_limit_until
    with _session_lock:
        _rate_limit_until = max(_rate_limit_until, time.time() + max(0.2, cooldown))


def _throttle_request() -> None:
    """Enforce thread-safe rate spacing & adaptive 429 backoff without blocking other threads while sleeping."""
    global _last_request_time
    sleep_needed = 0.0
    with _session_lock:
        now = time.time()
        earliest = max(now, _last_request_time + _MIN_REQUEST_INTERVAL, _rate_limit_until)
        sleep_needed = earliest - now
        _last_request_time = earliest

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
    "ta": "ta-IN",
    "te": "te-IN",
    "gu": "gu-IN",
    "pa": "pa-IN",
    "ur": "ur-PK",
    "kn": "kn-IN",
    "ml": "ml-IN",
    "ne": "ne-NP",
    "zh-CN": "zh-CN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "pt": "pt-PT",
    "it": "it-IT",
    "tr": "tr-TR",
    "id": "id-ID",
}

_TARGET_EXPECTED_SCRIPT: Dict[str, str] = {
    "hi": "devanagari",
    "mr": "devanagari",
    "ne": "devanagari",
    "bn": "bengali",
    "ar": "arabic",
    "ur": "arabic",
    "ru": "cyrillic",
    "ta": "tamil",
    "te": "telugu",
    "gu": "gujarati",
    "pa": "gurmukhi",
    "kn": "kannada",
    "ml": "malayalam",
    "zh-cn": "cjk",
    "zh-tw": "cjk",
    "zh": "cjk",
    "ja": "japanese",
    "ko": "hangul",
    "en": "latin",
    "es": "latin",
    "fr": "latin",
    "de": "latin",
    "pt": "latin",
    "it": "latin",
    "tr": "latin",
    "id": "latin",
}


def _char_script(ch: str) -> Optional[str]:
    """Classifies an alphabetic Unicode character into a broad writing script."""
    if not ch.isalpha():
        return None
    cp = ord(ch)
    if 0x0900 <= cp <= 0x097F:
        return "devanagari"
    if 0x0980 <= cp <= 0x09FF:
        return "bengali"
    if (0x0600 <= cp <= 0x06FF) or (0x0750 <= cp <= 0x077F) or (0xFB50 <= cp <= 0xFDFF) or (0xFE70 <= cp <= 0xFEFF):
        return "arabic"
    if 0x0400 <= cp <= 0x04FF:
        return "cyrillic"
    if 0x0B80 <= cp <= 0x0BFF:
        return "tamil"
    if 0x0C00 <= cp <= 0x0C7F:
        return "telugu"
    if 0x0A80 <= cp <= 0x0AFF:
        return "gujarati"
    if 0x0A00 <= cp <= 0x0A7F:
        return "gurmukhi"
    if 0x0C80 <= cp <= 0x0CFF:
        return "kannada"
    if 0x0D00 <= cp <= 0x0D7F:
        return "malayalam"
    if (0x3040 <= cp <= 0x30FF) or (0x31F0 <= cp <= 0x31FF):
        return "japanese"
    if (0xAC00 <= cp <= 0xD7AF) or (0x1100 <= cp <= 0x11FF):
        return "hangul"
    if (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF):
        return "cjk"
    if ("A" <= ch <= "Z") or ("a" <= ch <= "z") or (0x00C0 <= cp <= 0x024F):
        return "latin"
    return "other"


def _script_matches_target(script: Optional[str], expected_script: str) -> bool:
    if script is None:
        return True
    if expected_script == "japanese":
        return script in ("japanese", "cjk")
    return script == expected_script


def _strip_inline_markers(text: str) -> str:
    return re.sub(r"<\s*/?\s*i\s*\d+\s*>", " ", text)


def _contains_foreign_script_runs(text: str, target_lang: str) -> bool:
    """
    Returns True when `text` contains substantial text written in a script incompatible
    with `target_lang` (e.g., English words >= 3 chars or multi-word phrases inside Hindi text,
    or Devanagari/Arabic/Cyrillic/CJK phrases inside English text).
    """
    expected = _TARGET_EXPECTED_SCRIPT.get(target_lang.lower())
    if not expected:
        return False

    cleaned = _strip_inline_markers(text)
    foreign_tokens: List[str] = []
    curr_token: List[str] = []
    for ch in cleaned:
        sc = _char_script(ch)
        if sc is not None and not _script_matches_target(sc, expected):
            curr_token.append(ch)
        else:
            if curr_token:
                foreign_tokens.append("".join(curr_token))
                curr_token = []
    if curr_token:
        foreign_tokens.append("".join(curr_token))

    if not foreign_tokens:
        return False
    if expected == "latin":
        return any(len(tok) >= 1 for tok in foreign_tokens)
    meaningful = [
        tok for tok in foreign_tokens
        if not (tok.isascii() and tok.isupper() and len(tok) <= 5)
    ]
    if not meaningful:
        return False
    return len(meaningful) >= 2 or any(len(tok) >= 3 for tok in meaningful)


def _text_definitely_foreign_to_target(text: str, target_lang: str) -> bool:
    """
    Checks whether `text` as a whole has meaningful alphabetic content in a different script
    from `target_lang` (e.g., Japanese/Hindi text when target is English, or >=3-letter Latin words
    when target is Hindi/Arabic/Russian).
    """
    expected = _TARGET_EXPECTED_SCRIPT.get(target_lang.lower())
    if not expected:
        return False
    cleaned = _strip_inline_markers(text)
    foreign_letters = 0
    target_letters = 0
    for ch in cleaned:
        sc = _char_script(ch)
        if sc is None:
            continue
        if _script_matches_target(sc, expected):
            target_letters += 1
        else:
            foreign_letters += 1
    if foreign_letters == 0:
        return False
    if expected == "latin":
        return foreign_letters >= 2
    return (target_letters == 0 and foreign_letters >= 3) or _contains_foreign_script_runs(cleaned, target_lang)


def _is_valid_translation_result(res: Optional[str], source_text: str = "") -> bool:
    if not res or not isinstance(res, str) or not res.strip():
        return False
    upper = res.upper()
    if any(marker in upper for marker in _MYMEMORY_ERROR_MARKERS):
        return False
    low = res.lstrip().lower()
    src_low = (source_text or "").lower()
    if low.startswith(("<!doctype html", "<html", "<!html")) and "<html" not in src_low:
        return False
    if "our systems have detected unusual traffic" in low and "unusual traffic" not in src_low:
        return False
    return True


def _guess_mymemory_source(text: str, mm_target: str) -> Optional[str]:
    """Infers a distinct MyMemory source locale from dominant Unicode script when source_lang=='auto'."""
    counts: Dict[str, int] = {}
    for ch in text:
        sc = _char_script(ch)
        if sc:
            counts[sc] = counts.get(sc, 0) + 1
    if not counts:
        return None
    dom = max(counts, key=lambda k: counts[k])
    script_to_mm = {
        "latin": "en-GB",
        "devanagari": "hi-IN",
        "bengali": "bn-IN",
        "arabic": "ar-SA",
        "cyrillic": "ru-RU",
        "tamil": "ta-IN",
        "telugu": "te-IN",
        "gujarati": "gu-IN",
        "gurmukhi": "pa-IN",
        "kannada": "kn-IN",
        "malayalam": "ml-IN",
        "cjk": "zh-CN",
        "japanese": "ja-JP",
        "hangul": "ko-KR",
    }
    inferred = script_to_mm.get(dom)
    if not inferred or inferred == mm_target:
        return None
    return inferred


def _parse_clients5_entry(entry: Any) -> Optional[Tuple[str, Optional[str]]]:
    """
    Extracts `(translated_text, detected_source_lang)` from a single
    clients5.google.com/translate_a/t result item.
    """
    if isinstance(entry, str):
        return entry, None
    if isinstance(entry, list) and len(entry) > 0:
        if isinstance(entry[0], str):
            det_sl = entry[1] if len(entry) > 1 and isinstance(entry[1], str) else None
            return entry[0], det_sl
        if all(isinstance(sub, list) and len(sub) > 0 and isinstance(sub[0], str) for sub in entry):
            joined = "".join(sub[0] for sub in entry)
            det_sl = entry[0][1] if len(entry[0]) > 1 and isinstance(entry[0][1], str) else None
            return joined, det_sl
    if isinstance(entry, dict) and isinstance(entry.get("sentences"), list):
        parts = [s.get("trans", "") for s in entry["sentences"] if isinstance(s, dict) and isinstance(s.get("trans"), str)]
        if parts:
            src_lang = entry.get("src") if isinstance(entry.get("src"), str) else None
            return "".join(parts), src_lang
    return None


def _translate_single_chunk_raw(
    text: str,
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 5,
    _allow_mixed_recovery: bool = True,
) -> Tuple[str, bool]:
    """
    Translates a single block of text (<= MAX_CHUNK_CHARS and <= _MAX_URLENCODED_BYTES).
    Automatically recovers mixed-language paragraphs where Google `sl=auto` matches target_lang
    and leaves non-target-language clauses untranslated.
    Returns (translated_text, succeeded_flag) so callers never cache untranslated fallbacks.
    """
    if not text or not text.strip():
        return text, True

    clean_text = _clean_control_chars(text).strip()
    if not clean_text:
        return text, True

    if not _has_translatable_letters(clean_text):
        return text, True

    target_lang = normalize_language_code(target_lang)
    source_lang = source_lang.strip() if source_lang else "auto"
    if source_lang.lower() == "auto":
        source_lang = "auto"

    # 1. Check in-memory cache for instant 0ms return
    cached = _get_from_cache(clean_text, target_lang, source_lang)
    if cached is not None:
        return cached, True

    # Guard against oversized inputs exceeding reliable single-call character or URL-encoded byte window
    post_body = _safe_urlencode({"q": clean_text})
    if len(clean_text) > MAX_CHUNK_CHARS or len(post_body) > _MAX_URLENCODED_BYTES:
        safe_chars = MAX_CHUNK_CHARS
        if len(post_body) > _MAX_URLENCODED_BYTES and len(clean_text) > 0:
            ratio = _MAX_URLENCODED_BYTES / len(post_body)
            safe_chars = max(450, min(MAX_CHUNK_CHARS, int(len(clean_text) * ratio * 0.9)))
        sub_chunks, sub_seps = split_text_with_separators(clean_text, max_chars=safe_chars)
        if len(sub_chunks) > 1:
            translated_subs: List[str] = []
            all_ok = True
            for sc in sub_chunks:
                t_sc, ok_sc = _translate_single_chunk_raw(
                    sc,
                    target_lang=target_lang,
                    source_lang=source_lang,
                    retries=retries,
                    _allow_mixed_recovery=_allow_mixed_recovery,
                )
                translated_subs.append(t_sc)
                if not ok_sc:
                    all_ok = False
            joined = translated_subs[0] + "".join(s + p for s, p in zip(sub_seps, translated_subs[1:]))
            if all_ok:
                _put_into_cache(clean_text, target_lang, source_lang, joined)
            return joined, all_ok

    last_exception: Optional[Exception] = None
    result_text: Optional[str] = None
    detected_sl: Optional[str] = None

    for attempt in range(retries):
        # Engine 1: clients5 dict-chrome-ex (fast, accurate, handles long text cleanly)
        try:
            _throttle_request()
            c5_chrome_url = f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={source_lang}&tl={target_lang}"
            resp = _http_session.post(c5_chrome_url, data=post_body, headers=_get_web_headers(), timeout=15)
            if resp.status_code in (429, 503):
                _note_rate_limit(0.8 + 0.4 * attempt)
            elif resp.status_code == 200:
                c5_data = resp.json()
                if isinstance(c5_data, list) and len(c5_data) > 0:
                    parsed = _parse_clients5_entry(c5_data[0])
                    if parsed is not None and _is_valid_translation_result(parsed[0], clean_text):
                        result_text, detected_sl = parsed
                        break
        except Exception as exc:
            last_exception = exc
            logger.debug(f"clients5 dict-chrome-ex attempt {attempt + 1} failed: {exc}")

        # Engine 2: translate.googleapis.com Android client=at (note: client=it returns 400 and is avoided)
        try:
            _throttle_request()
            at_url = f"https://translate.googleapis.com/translate_a/single?client=at&sl={source_lang}&tl={target_lang}&dt=t"
            resp = _http_session.post(at_url, data=post_body, headers=_get_android_headers(), timeout=15)
            if resp.status_code in (429, 503):
                _note_rate_limit(0.8 + 0.4 * attempt)
            elif resp.status_code == 200:
                data = resp.json()
                if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                    parts = [p[0] for p in data[0] if p and len(p) > 0 and p[0]]
                    if parts:
                        cand = "".join(parts)
                        if _is_valid_translation_result(cand, clean_text):
                            det = data[2] if len(data) > 2 and isinstance(data[2], str) else None
                            result_text, detected_sl = cand, det
                            break
        except Exception as exc:
            last_exception = exc
            logger.debug(f"translate.googleapis.com client=at attempt {attempt + 1} failed: {exc}")

        # Engine 3: clients5 client=at
        try:
            _throttle_request()
            c5_at_url = f"https://clients5.google.com/translate_a/t?client=at&sl={source_lang}&tl={target_lang}"
            resp = _http_session.post(c5_at_url, data=post_body, headers=_get_android_headers(), timeout=15)
            if resp.status_code in (429, 503):
                _note_rate_limit(0.8 + 0.4 * attempt)
            elif resp.status_code == 200:
                c5_data = resp.json()
                if isinstance(c5_data, list) and len(c5_data) > 0:
                    parsed = _parse_clients5_entry(c5_data[0])
                    if parsed is not None and _is_valid_translation_result(parsed[0], clean_text):
                        result_text, detected_sl = parsed
                        break
        except Exception as exc:
            last_exception = exc
            logger.debug(f"clients5 client=at attempt {attempt + 1} failed: {exc}")

        # Engine 4: translate.googleapis.com client=gtx (only try on retry attempts if primary endpoints failed)
        if attempt >= 1:
            try:
                _throttle_request()
                gtx_url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={source_lang}&tl={target_lang}&dt=t"
                resp = _http_session.post(gtx_url, data=post_body, headers=_get_web_headers(), timeout=12)
                if resp.status_code in (429, 503):
                    _note_rate_limit(1.0 + 0.5 * attempt)
                elif resp.status_code == 200:
                    data = resp.json()
                    if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                        parts = [p[0] for p in data[0] if p and len(p) > 0 and p[0]]
                        if parts:
                            cand = "".join(parts)
                            if _is_valid_translation_result(cand, clean_text):
                                det = data[2] if len(data) > 2 and isinstance(data[2], str) else None
                                result_text, detected_sl = cand, det
                                break
            except Exception as exc:
                last_exception = exc
                logger.debug(f"translate.googleapis.com client=gtx attempt {attempt + 1} failed: {exc}")

        # Engine 5: deep-translator GoogleTranslator (4900 char hard limit)
        if len(clean_text) <= 4900 and attempt >= 1:
            try:
                _throttle_request()
                translator = GoogleTranslator(source=source_lang, target=target_lang)
                translated = translator.translate(clean_text)
                if _is_valid_translation_result(translated, clean_text):
                    result_text, detected_sl = translated, None
                    break
            except TooManyRequests as tmr:
                _note_rate_limit(1.5)
                last_exception = tmr
            except Exception as exc:
                last_exception = exc
                logger.debug(f"GoogleTranslator fallback failed on attempt {attempt + 1}: {exc}")

        # Engine 6: MyMemoryTranslator (500 char hard limit, requires distinct source & target locales)
        if target_lang in MYMEMORY_LOCALES and len(clean_text) <= 490 and attempt >= 2:
            try:
                mm_target = MYMEMORY_LOCALES[target_lang]
                mm_source = (
                    MYMEMORY_LOCALES.get(source_lang)
                    if source_lang != "auto"
                    else _guess_mymemory_source(clean_text, mm_target)
                )
                if mm_source and mm_source != mm_target:
                    _throttle_request()
                    mm = MyMemoryTranslator(source=mm_source, target=mm_target)
                    mm_res = mm.translate(clean_text)
                    if _is_valid_translation_result(mm_res, clean_text):
                        result_text, detected_sl = mm_res, None
                        break
            except Exception as mm_err:
                logger.debug(f"MyMemory fallback failed on attempt {attempt + 1}: {mm_err}")

        # Exponential backoff with jitter before next retry (up to ~3.5s)
        if attempt < retries - 1:
            backoff_sleep = min(0.35 * (2 ** attempt) + random.uniform(0.05, 0.25), 3.5)
            time.sleep(backoff_sleep)

    # Sub-chunk sentence rescue when a large block failed all engines or came back truncated
    def _should_subchunk_rescue(src_s: str, res_s: Optional[str]) -> bool:
        if len(src_s) <= 450 or ("⟦§⟧" in src_s or "【§】" in src_s):
            return False
        if res_s is None:
            return True
        src_alpha = sum(1 for c in src_s if c.isalpha())
        res_alpha = sum(1 for c in res_s if c.isalpha())
        tgt_base = target_lang.lower().split("-")[0]
        if src_alpha >= 220 and tgt_base not in ("zh", "ja", "ko") and res_alpha < max(15, int(src_alpha * 0.12)):
            return True
        return False

    if _should_subchunk_rescue(clean_text, result_text):
        sub_chunks, sub_seps = split_text_with_separators(clean_text, max_chars=450)
        if len(sub_chunks) > 1:
            rescued_parts: List[str] = []
            any_ok = False
            all_ok = True
            for sc in sub_chunks:
                t_sc, ok_sc = _translate_single_chunk_raw(
                    sc,
                    target_lang=target_lang,
                    source_lang=source_lang,
                    retries=max(2, retries - 1),
                    _allow_mixed_recovery=_allow_mixed_recovery,
                )
                rescued_parts.append(t_sc)
                if ok_sc:
                    any_ok = True
                else:
                    all_ok = False
            if any_ok:
                joined_rescue = rescued_parts[0] + "".join(s + p for s, p in zip(sub_seps, rescued_parts[1:]))
                if all_ok and not (not _allow_mixed_recovery and _output_needs_individual_retry(clean_text, joined_rescue, target_lang)):
                    _put_into_cache(clean_text, target_lang, source_lang, joined_rescue)
                return joined_rescue, all_ok

    if result_text is None:
        logger.warning(f"Translation engines exhausted after {retries} attempts, preserving source text. Error: {last_exception}")
        return text, False

    if _allow_mixed_recovery and source_lang == "auto":
        recovered = _maybe_recover_mixed_language(clean_text, result_text, detected_sl, target_lang)
        if recovered is not None:
            result_text = recovered

    # Avoid caching unrecovered/untranslated raw results when _allow_mixed_recovery=False
    if _allow_mixed_recovery or not _output_needs_individual_retry(clean_text, result_text, target_lang):
        _put_into_cache(clean_text, target_lang, source_lang, result_text)
    return result_text, True


def _translate_foreign_script_spans(sentence: str, target_lang: str) -> str:
    """
    Translates contiguous foreign-script clauses embedded inside a single mixed-script sentence
    (e.g., 'Introduction: यह पुस्तक बहुत उपयोगी है।' -> 'परिचय: यह पुस्तक बहुत उपयोगी है।').
    """
    expected = _TARGET_EXPECTED_SCRIPT.get(target_lang.lower())
    if not expected:
        return sentence

    # Preserve inline <iN> markers intact while scanning script spans
    marker_parts = re.split(r"(<\s*/?\s*i\s*\d+\s*>)", sentence)
    spans_to_translate: List[str] = []
    rebuilt_tokens: List[Tuple[bool, str]] = []  # (is_span_placeholder, text_or_original)

    for seg in marker_parts:
        if not seg:
            continue
        if re.fullmatch(r"<\s*/?\s*i\s*\d+\s*>", seg):
            rebuilt_tokens.append((False, seg))
            continue

        # Tokenize into alternating foreign-script runs (including internal spaces/apostrophes) and target/neutral text
        pos = 0
        n = len(seg)
        while pos < n:
            sc = _char_script(seg[pos])
            if sc is not None and not _script_matches_target(sc, expected):
                start = pos
                letter_count = 0
                while pos < n:
                    ch = seg[pos]
                    ch_sc = _char_script(ch)
                    if ch_sc is not None and not _script_matches_target(ch_sc, expected):
                        letter_count += 1
                        pos += 1
                    elif ch in (" ", "'", "’", "-") and pos + 1 < n:
                        nxt_sc = _char_script(seg[pos + 1])
                        if nxt_sc is not None and not _script_matches_target(nxt_sc, expected):
                            pos += 1
                        else:
                            break
                    else:
                        break
                span_txt = seg[start:pos]
                min_len = 1 if expected == "latin" else 3
                if letter_count >= min_len or " " in span_txt.strip():
                    rebuilt_tokens.append((True, str(len(spans_to_translate))))
                    spans_to_translate.append(span_txt.strip())
                else:
                    rebuilt_tokens.append((False, span_txt))
            else:
                start = pos
                while pos < n:
                    ch_sc = _char_script(seg[pos])
                    if ch_sc is not None and not _script_matches_target(ch_sc, expected):
                        break
                    pos += 1
                rebuilt_tokens.append((False, seg[start:pos]))

    if not spans_to_translate:
        return sentence

    translated_spans: Optional[List[str]] = None
    if len(spans_to_translate) > 1:
        translated_spans = _translate_batch_native_api(spans_to_translate, target_lang=target_lang, source_lang="auto", retries=2)
    if not translated_spans or len(translated_spans) != len(spans_to_translate):
        translated_spans = [
            _translate_single_chunk_raw(sp, target_lang=target_lang, source_lang="auto", retries=2, _allow_mixed_recovery=False)[0]
            for sp in spans_to_translate
        ]

    out_buf: List[str] = []
    for is_ph, val in rebuilt_tokens:
        if is_ph:
            out_buf.append(translated_spans[int(val)])
        else:
            out_buf.append(val)
    return "".join(out_buf)


def _maybe_recover_mixed_language(
    source_text: str,
    translated_text: str,
    detected_sl: Optional[str],
    target_lang: str,
) -> Optional[str]:
    """
    Detects when Google Translate treated a mixed-language block as already in `target_lang`
    (leaving foreign sentences or clauses untranslated) and recovers line/sentence/span translations.
    """
    norm_det = normalize_language_code(detected_sl).split("-")[0] if detected_sl else ""
    norm_tgt_base = target_lang.lower().split("-")[0]
    same_text = translated_text.strip() == source_text.strip()
    det_same_as_target = bool(norm_det and norm_det == norm_tgt_base)

    # Trigger mixed-language recovery whenever meaningful foreign script remains in the output
    # OR when a same-script Latin block came back completely unchanged with multiple clauses/lines.
    has_foreign = _contains_foreign_script_runs(translated_text, target_lang)
    expected = _TARGET_EXPECTED_SCRIPT.get(target_lang.lower())

    needs_check = False
    if has_foreign:
        needs_check = True
    elif expected == "latin" and same_text and len(source_text) > 12:
        # e.g., "Bonjour! This is mixed English and French. Merci beaucoup!" -> sl=en == tl=en
        if "\n" in source_text or len(re.findall(r"[.!?]+", source_text)) >= 2:
            needs_check = True

    if not needs_check:
        return None

    # Preserve ⟦§⟧ batched chunks safely — never break batch delimiters during recovery
    if "⟦§⟧" in source_text or "【§】" in source_text:
        return None

    # Split into fine units preserving exact separators: newlines first, then sentence punctuation
    tokens = re.split(r"(\r?\n+|(?<=[.!?])\s+|(?<=[।！？])\s*)", source_text)
    unit_indices: List[int] = []
    unit_texts: List[str] = []
    for idx, tok in enumerate(tokens):
        if not tok or idx % 2 == 1:
            continue
        if tok.strip() and _has_translatable_letters(tok):
            unit_indices.append(idx)
            unit_texts.append(tok)

    if len(unit_texts) > 1:
        # Translate all units in bounded multi-q batches (Google auto-detects per q cleanly)
        batch_res: List[str] = []
        sub_grp: List[str] = []
        sub_bytes = 0
        for ut in unit_texts:
            u_b = len(_safe_urlencode({"q": ut}))
            if sub_grp and (len(sub_grp) >= 25 or sub_bytes + u_b > 8000):
                part_res = _translate_batch_native_api(sub_grp, target_lang=target_lang, source_lang="auto", retries=2)
                if not part_res or len(part_res) != len(sub_grp):
                    part_res = [
                        _translate_single_chunk_raw(x, target_lang=target_lang, source_lang="auto", retries=2, _allow_mixed_recovery=False)[0]
                        for x in sub_grp
                    ]
                batch_res.extend(part_res)
                sub_grp = []
                sub_bytes = 0
            sub_grp.append(ut)
            sub_bytes += u_b
        if sub_grp:
            part_res = _translate_batch_native_api(sub_grp, target_lang=target_lang, source_lang="auto", retries=2)
            if not part_res or len(part_res) != len(sub_grp):
                part_res = [
                    _translate_single_chunk_raw(x, target_lang=target_lang, source_lang="auto", retries=2, _allow_mixed_recovery=False)[0]
                    for x in sub_grp
                ]
            batch_res.extend(part_res)
        # Second pass for any single sentence that still mixes scripts internally
        final_units: List[str] = []
        for u_src, u_tr in zip(unit_texts, batch_res):
            if u_tr.strip() == u_src.strip() and _contains_foreign_script_runs(u_src, target_lang):
                u_tr = _translate_foreign_script_spans(u_src, target_lang)
            elif _contains_foreign_script_runs(u_tr, target_lang):
                u_tr = _translate_foreign_script_spans(u_tr, target_lang)
            final_units.append(u_tr)

        rebuilt = list(tokens)
        for uidx, val in zip(unit_indices, final_units):
            rebuilt[uidx] = val
        return "".join(rebuilt)

    # Single sentence with mixed scripts inside (e.g., "Introduction: यह पुस्तक बहुत उपयोगी है।")
    if _contains_foreign_script_runs(source_text, target_lang):
        return _translate_foreign_script_spans(source_text, target_lang)

    return None


def _translate_single_chunk(text: str, target_lang: str, source_lang: str = "auto", retries: int = 5) -> str:
    """
    Translates a single block of text, returning source text gracefully if all engines fail.
    """
    res, _ = _translate_single_chunk_raw(text, target_lang=target_lang, source_lang=source_lang, retries=retries)
    return res


_REAL_TRANSLATE_SINGLE_CHUNK = _translate_single_chunk


def _output_needs_individual_retry(
    orig: str,
    trans: str,
    target_lang: str,
    detected_sl: Optional[str] = None,
) -> bool:
    """
    Detects when a batched segment came back broken, untranslated in a foreign script,
    or kept foreign clauses due to mixed scripts / DELIM corruption.
    """
    if not _is_valid_translation_result(trans, orig):
        return True
    norm_tgt = normalize_language_code(target_lang)
    base_tgt = norm_tgt.lower().split("-")[0]

    # If translation is identical to source despite clearly foreign content -> retry/recover
    if trans.strip() == orig.strip():
        if detected_sl:
            det_base = normalize_language_code(detected_sl).lower().split("-")[0]
            if det_base and det_base != "auto" and det_base != base_tgt:
                return True
        if _text_definitely_foreign_to_target(orig, norm_tgt):
            return True
        if base_tgt == "en" and re.search(r"[À-ÿ¿¡ß]", orig):
            return True
        return False

    # Check when output retained an incompatible non-target script (e.g. mixed clauses or DELIM leak)
    expected = _TARGET_EXPECTED_SCRIPT.get(norm_tgt.lower())
    if expected and _contains_foreign_script_runs(trans, norm_tgt):
        return True
    return False


def _translate_batch_native_with_sl(
    texts: List[str],
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 3,
) -> Optional[List[Tuple[str, Optional[str]]]]:
    """
    Uses Google clients5 native multi-'q' POST API returning `[(translated_text, detected_sl), ...]`.
    """
    if not texts:
        return []

    target_lang = normalize_language_code(target_lang)
    source_lang = source_lang.strip() if source_lang else "auto"
    if source_lang.lower() == "auto":
        source_lang = "auto"
    cleaned_inputs = [_clean_control_chars(t).strip() for t in texts]
    payload = _safe_urlencode([("q", t) for t in cleaned_inputs])

    endpoints = [
        (f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={source_lang}&tl={target_lang}", _get_web_headers),
        (f"https://clients5.google.com/translate_a/t?client=at&sl={source_lang}&tl={target_lang}", _get_android_headers),
    ]

    for attempt in range(retries):
        for url, hdr_fn in endpoints:
            try:
                _throttle_request()
                resp = _http_session.post(url, data=payload, headers=hdr_fn(), timeout=15)
                if resp.status_code in (429, 503):
                    _note_rate_limit(0.8 + 0.4 * attempt)
                    continue
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if not isinstance(data, list) or len(data) != len(texts):
                    continue
                parsed_out: List[Tuple[str, Optional[str]]] = []
                valid = True
                for src_in, item in zip(cleaned_inputs, data):
                    parsed_item = _parse_clients5_entry(item)
                    if parsed_item is None or not _is_valid_translation_result(parsed_item[0], src_in):
                        valid = False
                        break
                    parsed_out.append(parsed_item)
                if valid and len(parsed_out) == len(texts):
                    return parsed_out
            except Exception as exc:
                logger.debug(f"Native multi-q batch attempt {attempt + 1} failed: {exc}")

        if attempt < retries - 1:
            time.sleep(min(0.35 * (2 ** attempt) + random.uniform(0.05, 0.2), 2.5))

    return None


def _translate_batch_native_api(
    texts: List[str],
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 3,
) -> Optional[List[str]]:
    """
    Uses Google clients5 native multi-'q' POST API to translate multiple segments in one request
    with guaranteed 1-to-1 positional output and zero delimiter mangling.
    """
    res = _translate_batch_native_with_sl(texts, target_lang=target_lang, source_lang=source_lang, retries=retries)
    if res is None:
        return None
    return [item[0] for item in res]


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
        sentences = re.split(r"(?<=[.!?।！？])\s+", line)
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

    target_lang = normalize_language_code(target_lang)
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
    - Automatically splits oversized items (> max_chars or > URL-encoded payload budget) into sub-chunks.
    - Uses Google clients5 native multi-q array POST API first (zero delimiter corruption).
    - Falls back gracefully to strict ⟦§⟧ delimited batching, then binary-split / bounded item translation.
    - Automatically recovers mixed-language or untranslated segments individually when real engine is active.
    - Caps concurrency to avoid Google 429 rate-limit drops mid-document.
    """
    if not texts:
        return []

    target_lang = normalize_language_code(target_lang)
    source_lang = source_lang.strip() if source_lang else "auto"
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

    # Step 2: Expand oversized items (> effective_max_chars or URL-encoded payload limit) into sub-chunks
    expanded_entries: List[Tuple[int, int, str]] = []  # (orig_idx, sub_idx, chunk_text)
    oversized_meta: Dict[int, List[str]] = {}  # orig_idx -> separators between sub-chunks

    for idx in uncached_indices:
        cleaned = _clean_control_chars(texts[idx]).strip()
        enc_bytes = len(_safe_urlencode({"q": cleaned}))
        if len(cleaned) > effective_max_chars or enc_bytes > _MAX_URLENCODED_BYTES:
            safe_limit = effective_max_chars
            if enc_bytes > _MAX_URLENCODED_BYTES and len(cleaned) > 0:
                ratio = _MAX_URLENCODED_BYTES / enc_bytes
                safe_limit = max(450, min(effective_max_chars, int(len(cleaned) * ratio * 0.9)))
            sub_chunks, sub_seps = split_text_with_separators(cleaned, max_chars=safe_limit)
            oversized_meta[idx] = sub_seps
            for sub_idx, sc in enumerate(sub_chunks):
                expanded_entries.append((idx, sub_idx, sc))
        else:
            expanded_entries.append((idx, 0, cleaned))

    # Step 3: Group entries into bounded batches (char limit, encoded byte limit, and item-count limit)
    batches: List[List[Tuple[int, int, str]]] = []
    curr_batch: List[Tuple[int, int, str]] = []
    curr_len = 0
    curr_bytes = 0

    for entry in expanded_entries:
        _, _, c_txt = entry
        t_len = len(c_txt)
        t_bytes = len(_safe_urlencode({"q": c_txt}))

        if t_len >= effective_max_chars or t_bytes >= _MAX_URLENCODED_BYTES:
            if curr_batch:
                batches.append(curr_batch)
                curr_batch = []
                curr_len = 0
                curr_bytes = 0
            batches.append([entry])
            continue

        if curr_batch and (
            curr_len + t_len > effective_max_chars
            or curr_bytes + t_bytes > _MAX_URLENCODED_BYTES
            or len(curr_batch) >= MAX_ITEMS_PER_BATCH
        ):
            batches.append(curr_batch)
            curr_batch = []
            curr_len = 0
            curr_bytes = 0

        curr_batch.append(entry)
        curr_len += t_len + len(DELIM)
        curr_bytes += t_bytes + 40

    if curr_batch:
        batches.append(curr_batch)

    total_batches = len(batches)
    completed_counter = [0]
    progress_lock = threading.Lock()
    is_real_engine = _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK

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
            if is_real_engine:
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
        if is_real_engine:
            native_pairs = _translate_batch_native_with_sl(
                texts_only, target_lang=target_lang, source_lang=source_lang
            )
            if native_pairs is not None and len(native_pairs) == len(items):
                out_list: List[Tuple[int, int, str]] = []
                for (o_idx, s_idx, o_txt), (part, det_sl) in zip(items, native_pairs):
                    if _output_needs_individual_retry(o_txt, part, target_lang, detected_sl=det_sl):
                        t_single, ok_single = _translate_single_chunk_raw(
                            o_txt, target_lang=target_lang, source_lang=source_lang
                        )
                        if ok_single:
                            _put_into_cache(o_txt, target_lang, source_lang, t_single)
                        out_list.append((o_idx, s_idx, t_single))
                    else:
                        if part.strip() != o_txt.strip() or not _output_needs_individual_retry(o_txt, part, target_lang, detected_sl=det_sl):
                            _put_into_cache(o_txt, target_lang, source_lang, part)
                        out_list.append((o_idx, s_idx, part))
                return out_list

        # Path 2: Delimited batch (avoid inputs already containing delimiter glyphs)
        can_use_delim = not any(("⟦" in t or "⟧" in t or "【§】" in t) for t in texts_only)
        if can_use_delim:
            combined = DELIM.join(texts_only)
            if is_real_engine:
                trans_combined, ok = _translate_single_chunk_raw(
                    combined, target_lang=target_lang, source_lang=source_lang, _allow_mixed_recovery=False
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
                        needs_single = (not part) or (is_real_engine and _output_needs_individual_retry(o_txt, part, target_lang))
                        if not needs_single:
                            _put_into_cache(o_txt, target_lang, source_lang, part)
                            out_list.append((o_idx, s_idx, part))
                        else:
                            if is_real_engine:
                                t_single, ok_single = _translate_single_chunk_raw(
                                    o_txt, target_lang=target_lang, source_lang=source_lang
                                )
                            else:
                                t_single, ok_single = (
                                    _translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang),
                                    True,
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
            if is_real_engine:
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

def _read_text_file_smart(input_path: str) -> str:
    """Reads text files reliably across UTF-8 BOM, UTF-16 LE/BE BOM, CP1252, CP1251, and Latin-1."""
    with open(input_path, "rb") as fb:
        raw_bytes = fb.read()

    if not raw_bytes:
        return ""

    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw_bytes.decode("utf-16").lstrip("\ufeff")
        except UnicodeDecodeError:
            pass
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        try:
            return raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass

    # Heuristic for BOM-less UTF-16 files
    if len(raw_bytes) >= 4 and raw_bytes.count(b"\x00") > len(raw_bytes) // 4:
        for u16_enc in ("utf-16-le", "utf-16-be"):
            try:
                return raw_bytes.decode(u16_enc).lstrip("\ufeff")
            except UnicodeDecodeError:
                continue

    for enc in ("utf-8", "cp1252", "cp1251", "latin-1"):
        try:
            return raw_bytes.decode(enc, errors="replace" if enc == "latin-1" else "strict").lstrip("\ufeff")
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")


def translate_txt(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    TXT Translation: Reads text reliably regardless of encoding, translates in parallel batches,
    and preserves exact chunk separators ('\\n\\n', '\\n', ' ') so paragraphs and words never glue together.
    """
    target_lang = normalize_language_code(target_lang)
    content = _read_text_file_smart(input_path)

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


def _iter_docx_special_container_paragraphs(root_xml: Any, parent_obj: Any) -> List[Any]:
    """
    Extracts paragraphs nested inside Word textboxes (w:txbxContent) or content controls (w:sdtContent),
    skipping duplicate mc:Fallback shapes so callouts/shapes translate cleanly once.
    """
    if root_xml is None:
        return []
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    mc_fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
    found: List[Any] = []

    def _is_inside_fallback(el: Any) -> bool:
        curr = el.getparent()
        while curr is not None:
            if curr.tag == mc_fallback:
                return True
            curr = curr.getparent()
        return False

    for tag_name in (f".//{w_ns}txbxContent//{w_ns}p", f".//{w_ns}sdtContent//{w_ns}p"):
        for p_el in root_xml.findall(tag_name):
            if _is_inside_fallback(p_el):
                continue
            para = docx.text.paragraph.Paragraph(p_el, parent_obj)
            if para.text and para.text.strip():
                found.append(para)
    return found


def translate_docx(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    DOCX Translation:
    Iterates through body paragraphs, nested table cells, headers/footers, textboxes, and content controls,
    translates reliably in batches, preserves styling & hyperlinks, and outputs an XML-safe translated docx file.
    """
    target_lang = normalize_language_code(target_lang)
    try:
        doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    raw_paras: List[Any] = [p for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        raw_paras.extend(_iter_docx_table_paragraphs(table))
    raw_paras.extend(_iter_docx_special_container_paragraphs(getattr(doc.element, "body", None), doc))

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
                raw_paras.extend(_iter_docx_special_container_paragraphs(getattr(hf, "_element", None), hf))

    # Deduplicate by underlying XML element (handles merged table cells & SDTs accurately)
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

    def _set_run_text_safe(run: Any, val: str) -> None:
        r_xml = getattr(run, "_r", None)
        if r_xml is not None:
            w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            direct_ts = [ch for ch in r_xml if ch.tag == f"{w_ns}t"]
            if direct_ts:
                direct_ts[0].text = val
                for extra_t in direct_ts[1:]:
                    extra_t.text = ""
                return
            # Run has no direct <w:t> (e.g., empty/image-only run): avoid clear_content() wiping shapes/drawings
            from docx.oxml import OxmlElement
            new_t = OxmlElement("w:t")
            new_t.text = val
            r_xml.append(new_t)
            return
        run.text = val

    def _apply_translation_to_para(p: docx.text.paragraph.Paragraph, translated: str) -> None:
        safe_trans = _sanitize_xml_text(translated)
        if not safe_trans:
            return
        # Clear any text inside w:hyperlink elements so untranslated link fragments do not linger
        p_xml = getattr(p, "_p", None)
        if p_xml is not None:
            w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            hyperlinks = p_xml.findall(f".//{w_ns}hyperlink")
            if hyperlinks and not p.runs:
                t_elems = p_xml.findall(f".//{w_ns}t")
                if t_elems:
                    t_elems[0].text = safe_trans
                    for extra_t in t_elems[1:]:
                        extra_t.text = ""
                    return
            for hl in hyperlinks:
                for extra_t in hl.findall(f".//{w_ns}t"):
                    extra_t.text = ""

        if len(p.runs) == 1:
            _set_run_text_safe(p.runs[0], safe_trans)
        elif len(p.runs) > 1:
            # Prefer the first non-empty text run to inherit actual text formatting
            target_idx = 0
            for idx, r in enumerate(p.runs):
                if r.text and r.text.strip():
                    target_idx = idx
                    break
            _set_run_text_safe(p.runs[target_idx], safe_trans)
            for idx, extra_run in enumerate(p.runs):
                if idx != target_idx:
                    _set_run_text_safe(extra_run, "")
        elif p_xml is not None:
            w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            t_elems = [ch for ch in p_xml.iter() if ch.tag == f"{w_ns}t"]
            if t_elems:
                t_elems[0].text = safe_trans
                for extra_t in t_elems[1:]:
                    extra_t.text = ""
            else:
                p.text = safe_trans
        else:
            p.text = safe_trans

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
    target_lang = normalize_language_code(str(target_lang or "en"))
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
        book.title = _sanitize_xml_text(str(book.title))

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
                            clean_val = _sanitize_xml_text(str(val)) if val is not None else ""
                            clean_extra = {}
                            if isinstance(extra, dict):
                                for ek, ev in extra.items():
                                    if ek is not None:
                                        clean_extra[str(ek)] = _sanitize_xml_text(str(ev)) if ev is not None else ""
                            cleaned_list.append((clean_val, clean_extra))
                        elif isinstance(entry, (tuple, list)) and len(entry) == 1:
                            clean_val = _sanitize_xml_text(str(entry[0])) if entry[0] is not None else ""
                            cleaned_list.append((clean_val, {}))
                cleaned_metadata[cleaned_ns][cleaned_tag] = cleaned_list
    book.metadata = cleaned_metadata

    # Ensure DC:language and DC:title match translated book
    dc_ns = "http://purl.org/dc/elements/1.1/"
    if dc_ns not in book.metadata:
        book.metadata[dc_ns] = {}
    book.metadata[dc_ns]["language"] = [(target_lang, {})]
    if book.title:
        book.metadata[dc_ns]["title"] = [(book.title, {})]

    # 4. Clean items and enforce unique item IDs & target language on HTML docs
    seen_item_ids = set()
    for idx, item in enumerate(book.get_items(), start=1):
        raw_id = getattr(item, "id", None)
        cand_id = str(raw_id) if raw_id else f"item_{idx}"
        if cand_id in seen_item_ids:
            cand_id = f"{cand_id}_{idx}_{uuid.uuid4().hex[:4]}"
        item.id = cand_id
        seen_item_ids.add(cand_id)

        if not getattr(item, "file_name", None):
            item.file_name = f"item_{idx}.xhtml"
        else:
            item.file_name = str(item.file_name)

        if not getattr(item, "media_type", None):
            item.media_type = "application/xhtml+xml"
        else:
            item.media_type = str(item.media_type)

        if hasattr(item, "lang"):
            if item.media_type == "application/xhtml+xml" or item.file_name.lower().endswith((".xhtml", ".html", ".htm")):
                item.lang = target_lang
            elif not getattr(item, "lang", None):
                item.lang = target_lang
            else:
                item.lang = str(item.lang)

        if hasattr(item, "title"):
            if not getattr(item, "title", None):
                item.title = ""
            else:
                item.title = _sanitize_xml_text(str(item.title))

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


def _collect_toc_title_nodes(node: Any, out: List[Any]) -> None:
    """Collects TOC Link/Section objects carrying translatable `.title` attributes."""
    if isinstance(node, (tuple, list)):
        if len(node) >= 2 and isinstance(node[1], (tuple, list)):
            _collect_toc_title_nodes(node[0], out)
            _collect_toc_title_nodes(node[1], out)
        else:
            for sub in node:
                _collect_toc_title_nodes(sub, out)
    elif hasattr(node, "title") and isinstance(getattr(node, "title", None), str) and node.title.strip():
        out.append(node)


def _set_leaf_inline_text(el: Any, text: str) -> None:
    """Updates an inline wrapper element's text while preserving single-child nested tags like <span><b>X</b></span>."""
    curr = el
    visited = set()
    while id(curr) not in visited:
        visited.add(id(curr))
        sub_tags = [c for c in curr.children if getattr(c, "name", None) is not None]
        if len(sub_tags) == 1 and not any(type(c) is NavigableString and str(c).strip() for c in curr.children):
            curr = sub_tags[0]
        else:
            break
    curr.clear()
    curr.append(NavigableString(text))


def translate_epub(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    EPUB Translation:
    - Iterates over ITEM_DOCUMENT items and updates TOC, titles, and navigation labels.
    - Uses BeautifulSoup on raw bytes to respect XML/HTML encodings automatically and enforces UTF-8 metadata.
    - Translates inline-formatted paragraphs holistically (handling drop-caps & nested wrappers cleanly).
    - Covers extended phrasing, direct body text, & structural tags without leaking comments/scripts/CDATA.
    - Sanitizes EPUB structures and wraps writer with safe_lxml_scope to avoid NoneType/XML errors.
    """
    target_lang = normalize_language_code(target_lang)
    try:
        book = epub.read_epub(input_path)
    except Exception as first_err:
        try:
            book = epub.read_epub(input_path, options={"ignore_ncx": True})
        except Exception:
            raise ValueError(f"Corrupted or invalid EPUB document: {first_err}")

    seen_doc_ids = set()
    doc_items = []
    for item in list(book.get_items_of_type(ebooklib.ITEM_DOCUMENT)) + list(book.get_items()):
        fname = str(getattr(item, "file_name", "") or "").lower()
        is_doc = (
            item.get_type() == ebooklib.ITEM_DOCUMENT
            or fname.endswith((".xhtml", ".html", ".htm"))
        )
        if is_doc and id(item) not in seen_doc_ids:
            seen_doc_ids.add(id(item))
            doc_items.append(item)

    chapter_items = [
        item for item in doc_items
        if not (str(getattr(item, "file_name", "")).endswith("nav.xhtml") and not item.is_chapter())
    ]
    nav_only_items = [item for item in doc_items if item not in chapter_items]
    if not chapter_items:
        chapter_items = doc_items
        nav_only_items = []
    valid_items = chapter_items + nav_only_items

    total_items = len(chapter_items) if chapter_items else len(valid_items)
    if len(valid_items) == 0:
        _sanitize_epub_book(book, target_lang)
        with safe_lxml_scope():
            try:
                epub.write_epub(output_path, book)
            except Exception:
                epub.write_epub(output_path, book, options={"epub3_landmark": False, "epub3_pages": False})
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Discovered {total_items} section(s)...")

    block_tags_for_inline_merge = {
        "p", "h1", "h2", "h3", "h4", "h5", "h6",
        "li", "blockquote", "td", "th", "dt", "dd", "figcaption", "caption", "summary",
    }
    inline_phrasing_tags = {
        "span", "em", "strong", "b", "i", "a", "u", "small", "big",
        "font", "cite", "q", "mark", "s", "del", "ins", "sub", "sup",
    }
    inline_void_tags = {"br", "wbr"}
    target_tag_names = block_tags_for_inline_merge | inline_phrasing_tags | {
        "body", "div", "section", "article", "aside", "header", "footer", "main", "nav", "title", "pre",
    }

    for item_idx, item in enumerate(valid_items, start=1):
        raw_content = item.get_content()
        if not raw_content:
            continue
        soup = BeautifulSoup(raw_content, "html.parser")

        # Update XML processing instruction encoding -> UTF-8 so non-Latin scripts never mojibake
        for pi in soup.find_all(string=lambda s: isinstance(s, ProcessingInstruction)):
            pi_str = str(pi)
            if "encoding" in pi_str.lower():
                updated_pi = re.sub(
                    r"""encoding\s*=\s*(['"])[^'"]*\1""",
                    'encoding="utf-8"',
                    pi_str,
                    flags=re.IGNORECASE,
                )
                pi.replace_with(ProcessingInstruction(updated_pi))

        # Update html language attributes so e-readers render correct font & typography
        html_tag = soup.find("html")
        if html_tag:
            html_tag["lang"] = target_lang
            html_tag["xml:lang"] = target_lang

        # Ensure head has explicit utf-8 charset inside <html> (remove conflicting charset declarations)
        head_tag = soup.find("head")
        if head_tag:
            for m in head_tag.find_all("meta", charset=True):
                m.decompose()
            for m in head_tag.find_all("meta", attrs={"http-equiv": re.compile(r"content-type", re.I)}):
                m.decompose()
            meta_tag = soup.new_tag("meta", charset="utf-8")
            head_tag.insert(0, meta_tag)
        else:
            head_tag = soup.new_tag("head")
            meta_tag = soup.new_tag("meta", charset="utf-8")
            head_tag.append(meta_tag)
            if html_tag:
                html_tag.insert(0, head_tag)
            else:
                soup.insert(0, head_tag)

        candidate_tags = soup.find_all(lambda tag: tag.name in target_tag_names)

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

            # If this is a block element containing ONLY inline phrasing tags and/or <br>/<wbr>,
            # serialize markers cleanly so sentences translate holistically instead of fragmenting.
            if tag.name in block_tags_for_inline_merge:
                all_desc_tags = tag.find_all(True)
                only_inline = all(d.name in (inline_phrasing_tags | inline_void_tags) for d in all_desc_tags)
                direct_children = list(tag.children)
                no_nested_void = not any(
                    getattr(ch, "name", None) in inline_phrasing_tags and ch.find(list(inline_void_tags))
                    for ch in direct_children
                )
                if only_inline and all_desc_tags and no_nested_void:
                    inline_map: Dict[int, Any] = {}
                    br_map: Dict[int, Any] = {}
                    empty_anchors: List[Any] = []
                    parts_buf: List[str] = []
                    idx_counter = 0
                    br_counter = 0

                    for c_pos, ch in enumerate(direct_children):
                        ch_name = getattr(ch, "name", None)
                        if type(ch) is NavigableString:
                            parts_buf.append(str(ch))
                        elif ch_name in inline_void_tags:
                            parts_buf.append(f" <b{br_counter}/> ")
                            br_map[br_counter] = ch
                            br_counter += 1
                        elif ch_name in inline_phrasing_tags:
                            inner_txt = ch.get_text()
                            if inner_txt and inner_txt.strip():
                                stripped_in = inner_txt.strip()
                                # Avoid splitting short drop-caps (e.g. <span class="drop"><b>H</b></span>ello) mid-word
                                prev_s = str(direct_children[c_pos - 1]) if c_pos > 0 and type(direct_children[c_pos - 1]) is NavigableString else ""
                                next_s = str(direct_children[c_pos + 1]) if c_pos + 1 < len(direct_children) and type(direct_children[c_pos + 1]) is NavigableString else ""
                                glued_left = bool(prev_s and prev_s[-1].isalpha())
                                glued_right = bool(next_s and next_s[0].isalpha())
                                if len(stripped_in) <= 2 and (glued_left or glued_right):
                                    parts_buf.append(inner_txt)
                                else:
                                    parts_buf.append(f"<i{idx_counter}>{inner_txt}</i{idx_counter}>")
                                    inline_map[idx_counter] = ch
                                    idx_counter += 1
                            else:
                                empty_anchors.append(ch)

                    serialized = " ".join("".join(parts_buf).split()).strip()
                    if serialized and (idx_counter > 0 or br_counter > 0):
                        for d in all_desc_tags:
                            claimed_descendant_ids.add(id(d))
                        units.append(("inline_block", tag, serialized, (inline_map, br_map, empty_anchors)))
                        continue
                    elif serialized and not inline_map and not br_map and not empty_anchors:
                        for d in all_desc_tags:
                            claimed_descendant_ids.add(id(d))
                        units.append(("tag", tag, serialized, None))
                        continue

            for child in list(tag.children):
                if type(child) is NavigableString:
                    s = str(child).strip()
                    if s:
                        units.append(("child", child, s, None))

        total_units = len(units)
        if total_units > 0:
            texts = [u[2] for u in units]
            is_chapter = item in chapter_items

            def on_chapter_batch(b_cur: int, b_tot: int) -> None:
                if progress_callback and is_chapter and total_items > 0:
                    ch_num = min(item_idx, total_items)
                    ratio = ((ch_num - 1) + (b_cur / b_tot)) / total_items
                    pct = 5 + int(ratio * 88)
                    pct = max(5, min(93, pct))
                    progress_callback(pct, f"Chapter {ch_num}/{total_items} • Batch {b_cur}/{b_tot}")

            translated_texts = translate_batch(
                texts,
                target_lang=target_lang,
                progress_batch_callback=on_chapter_batch,
            )

            token_re = re.compile(
                r"<\s*i\s*(\d+)\s*>(.*?)<\s*/\s*i\s*\1\s*>|<\s*b\s*(\d+)\s*/?\s*>",
                re.DOTALL | re.IGNORECASE,
            )
            stray_marker_re = re.compile(r"<\s*(?:/?\s*i|b)\s*\d+\s*/?\s*>", re.IGNORECASE)

            for (u_type, elem, _, meta), trans in zip(units, translated_texts):
                safe_trans = _sanitize_xml_text(trans)
                if not safe_trans:
                    continue
                if u_type == "tag":
                    elem.string = safe_trans
                elif u_type == "inline_block":
                    inline_map, br_map, empty_anchors = meta
                    matches = list(token_re.finditer(safe_trans))
                    expected_inline = set(inline_map.keys())
                    expected_br = set(br_map.keys())
                    matched_inline_list = [int(m.group(1)) for m in matches if m.group(1) is not None]
                    matched_br_list = [int(m.group(3)) for m in matches if m.group(3) is not None]

                    if (
                        expected_inline == set(matched_inline_list)
                        and len(matched_inline_list) == len(expected_inline)
                        and expected_br == set(matched_br_list)
                        and len(matched_br_list) == len(expected_br)
                    ):
                        elem.clear()
                        for anc in empty_anchors:
                            elem.append(anc)
                        cursor = 0
                        for m in matches:
                            if m.start() > cursor:
                                plain_seg = stray_marker_re.sub("", safe_trans[cursor:m.start()])
                                if plain_seg:
                                    elem.append(NavigableString(plain_seg))
                            if m.group(1) is not None:
                                k_idx = int(m.group(1))
                                inline_el = inline_map[k_idx]
                                _set_leaf_inline_text(inline_el, m.group(2))
                                elem.append(inline_el)
                            else:
                                br_idx = int(m.group(3))
                                elem.append(br_map[br_idx])
                            cursor = m.end()
                        if cursor < len(safe_trans):
                            tail_seg = stray_marker_re.sub("", safe_trans[cursor:])
                            if tail_seg:
                                elem.append(NavigableString(tail_seg))
                    else:
                        clean_sentence = stray_marker_re.sub("", safe_trans).strip()
                        elem.clear()
                        for anc in empty_anchors:
                            elem.append(anc)
                        elem.append(NavigableString(clean_sentence))
                else:
                    if getattr(elem, "parent", None) is not None:
                        elem.replace_with(NavigableString(f" {safe_trans} "))

        item.set_content(str(soup).encode("utf-8"))

        if progress_callback and item in chapter_items and total_items > 0:
            pct = 5 + int((min(item_idx, total_items) / total_items) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Finished Chapter {min(item_idx, total_items)} of {total_items}")

    # Translate book title, chapter titles, and TOC link titles so e-reader menus match target_lang
    title_targets: List[Tuple[str, Any, str]] = []
    if getattr(book, "title", None) and isinstance(book.title, str) and book.title.strip():
        title_targets.append(("book", book, book.title.strip()))
    for it in valid_items:
        if getattr(it, "title", None) and isinstance(it.title, str) and it.title.strip():
            title_targets.append(("item", it, it.title.strip()))
    toc_nodes: List[Any] = []
    if getattr(book, "toc", None):
        _collect_toc_title_nodes(book.toc, toc_nodes)
    for tn in toc_nodes:
        title_targets.append(("toc", tn, tn.title.strip()))

    if title_targets:
        raw_titles = [t[2] for t in title_targets]
        translated_titles = translate_batch(raw_titles, target_lang=target_lang)
        for (_, obj, _), tr_title in zip(title_targets, translated_titles):
            clean_tr = _sanitize_xml_text(tr_title)
            if clean_tr:
                obj.title = clean_tr

    if progress_callback:
        progress_callback(95, "Sanitizing & packaging EPUB document...")

    _sanitize_epub_book(book, target_lang)

    # Ensure no empty-body XHTML doc crashes ebooklib/lxml during epub.write_epub
    for doc_it in doc_items:
        try:
            body_bytes = doc_it.get_body_content() if hasattr(doc_it, "get_body_content") else b""
            if not body_bytes or not body_bytes.strip():
                raw_doc = doc_it.get_content() or b""
                s_doc = BeautifulSoup(raw_doc, "html.parser")
                body_tag = s_doc.find("body")
                if body_tag is not None:
                    body_tag.append(s_doc.new_tag("p"))
                    doc_it.set_content(str(s_doc).encode("utf-8"))
        except Exception:
            pass

    with safe_lxml_scope():
        try:
            epub.write_epub(output_path, book)
        except Exception as write_err:
            logger.warning(f"Standard write_epub failed ({write_err}), trying safe compatibility options...")
            try:
                epub.write_epub(output_path, book, options={"epub3_landmark": False, "epub3_pages": False})
            except Exception as write_err2:
                logger.warning(f"EPUB compat write_epub fallback retrying without NCX ({write_err2})...")
                epub.write_epub(
                    output_path,
                    book,
                    options={"epub3_landmark": False, "epub3_pages": False, "ignore_ncx": True},
                )

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def _clean_pdf_page_text(raw_txt: str) -> str:
    """
    Cleans pypdf extracted page text before translation:
    - Strips control characters & soft hyphens.
    - Heals end-of-line hyphenated words (including accented/Cyrillic/Unicode letters).
    - Unwraps visual hard line breaks within paragraphs while keeping paragraph breaks and bullet lists intact.
    """
    if not raw_txt:
        return ""
    txt = _clean_control_chars(raw_txt)
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    # Heal hyphenated line breaks across Unicode letters like "inter-\nnational" -> "international"
    txt = re.sub(r"([^\W\d_])-\s*\n\s*([^\W\d_])", r"\1\2", txt)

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
    target_lang = normalize_language_code(target_lang)
    try:
        reader = pypdf.PdfReader(input_path, strict=False)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    if getattr(reader, "is_encrypted", False):
        try:
            decrypt_res = reader.decrypt("")
            if decrypt_res == 0:
                raise ValueError("This PDF is password-protected and cannot be translated without removing the password.")
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Unable to unlock encrypted PDF: {exc}")

    try:
        total_pages = len(reader.pages)
    except Exception as exc:
        raise ValueError(f"Unable to read PDF page tree: {exc}")
    if total_pages == 0:
        raise ValueError("The provided PDF has no pages.")

    if progress_callback:
        progress_callback(5, f"Reading {total_pages} page(s)...")

    # Extract and normalize all page texts gracefully per page
    page_texts: List[Tuple[int, str]] = []
    for i in range(total_pages):
        try:
            page = reader.pages[i]
            raw_page_txt = page.extract_text() or ""
        except Exception as page_err:
            logger.warning(f"Skipping unreadable PDF page {i + 1}: {page_err}")
            continue
        cleaned = _clean_pdf_page_text(raw_page_txt)
        if cleaned:
            page_texts.append((i + 1, cleaned))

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
            for para in _sanitize_xml_text(translated).split("\n\n"):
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
    target_lang = normalize_language_code(target_lang)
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


