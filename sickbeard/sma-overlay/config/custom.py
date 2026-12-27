"""SMA custom hooks (loaded by resources/custom.py as ``config.custom``).

Lapida rules for Portuguese tracks:

Subtitles (embedded) - keep at most:
  * one full Brazilian Portuguese subtitle, and
  * one forced Brazilian Portuguese subtitle.
  Dropped: SDH / CC / hearing-impaired versions (by disposition OR title) -
  unless there is no regular full pt-BR subtitle, then the SDH one is kept -
  European Portuguese (title says Portugal/European/pt-PT) and any extra
  duplicates. A track only labelled "Portuguese"/"Português" (language
  ``por`` with no Portugal marker) is treated as Brazilian, since the
  container language code (``por``) is the same for both.

Audio - Portuguese tracks marked as Portugal, audio description or
  commentary are dropped, but only when another regular Portuguese audio
  track exists (never leaves the file without Portuguese audio).

Unreadable subtitles - any language: a subtitle whose codec ffmpeg does not
  recognise (``unknown``/``none``, e.g. the "[CC]" tracks of some WEB-DL releases)
  is dropped. SMA would treat it as image-based and convert it to dvdsub, and
  ffmpeg fails the whole file ("no decoder found for: none").

Audio languages - SMA keeps the profile's languages plus the original language
  TMDB reports, and that one may not be in the file (issue #24: TMDB says French,
  the track is Spanish). Then, or when dropping would leave only Portuguese,
  no audio track is dropped because of its language.

Other non-Portuguese streams are left to the autoProcess*.ini language rules.
"""

import re

PT_LANGS = {"por", "pt", "pob", "pt-br", "pt_br", "ptbr", "pt-pt", "pt_pt"}

_PORTUGAL_RE = re.compile(r"portugal|european|europeu|\bpt[-_ ]?pt\b|\(pt\)", re.IGNORECASE)
_BRAZIL_RE = re.compile(r"brazil|brasil|\bpt[-_ ]?br\b|\bpob\b", re.IGNORECASE)
_SDH_RE = re.compile(r"\bsdh\b|\[?\bcc\b\]?|hearing|surdo|deficientes auditivos|closed caption", re.IGNORECASE)
_FORCED_RE = re.compile(r"forced|for[cç]ad[ao]", re.IGNORECASE)
_AUDIO_EXTRA_RE = re.compile(r"audio ?descri|audiodescri|\bad\b|comment|coment[aá]rio", re.IGNORECASE)


UNREADABLE_CODECS = {"unknown", "none"}


def _is_unreadable(stream):
    """Subtitle codec ffmpeg cannot decode nor convert (ffprobe codec_name unknown/none)."""
    return str(getattr(stream, "codec", "") or "").strip().lower() in UNREADABLE_CODECS


def _lang(stream):
    return str(stream.metadata.get("language", "")).strip().lower()


def _title(stream):
    return str(stream.metadata.get("title", "") or "")


def _disp(stream, name):
    return bool((getattr(stream, "disposition", None) or {}).get(name))


def _is_pt(stream):
    lang = _lang(stream)
    return lang in PT_LANGS or (lang == "und" and bool(_BRAZIL_RE.search(_title(stream))))


def _classify_subtitle(stream):
    """Return 'sdh', 'pt-pt', 'forced' or 'full' for a Portuguese subtitle."""
    title = _title(stream)
    lang = _lang(stream)
    if _disp(stream, "hearing_impaired") or _SDH_RE.search(title):
        return "sdh"
    if lang in {"pt-pt", "pt_pt"} or _PORTUGAL_RE.search(title):
        return "pt-pt"
    if _disp(stream, "forced") or _FORCED_RE.search(title):
        return "forced"
    return "full"


def _kept_subtitle_indexes(info):
    """Indexes of the Portuguese subtitles to keep: best full + best forced.

    Explicitly Brazilian titles win over generic "Portuguese"; ties keep the
    first stream in the file.
    """
    best = {}
    for s in info.subtitle:
        if not _is_pt(s) or _is_unreadable(s):
            continue
        kind = _classify_subtitle(s)
        if kind == "sdh":
            # SDH only counts as a fallback when it is not European Portuguese.
            if _lang(s) in {"pt-pt", "pt_pt"} or _PORTUGAL_RE.search(_title(s)):
                continue
        elif kind not in ("full", "forced"):
            continue
        rank = (0 if _BRAZIL_RE.search(_title(s)) or _lang(s) in {"pob", "pt-br", "pt_br", "ptbr"} else 1, s.index)
        if kind not in best or rank < best[kind]:
            best[kind] = rank
    # No regular full pt-BR subtitle: keep the SDH one instead of leaving the
    # file without subtitles.
    if "full" not in best and "sdh" in best:
        best["full"] = best["sdh"]
    best.pop("sdh", None)
    return {rank[1] for rank in best.values()}


def _is_regular_pt_audio(stream):
    title = _title(stream)
    return not (
        _lang(stream) in {"pt-pt", "pt_pt"}
        or _PORTUGAL_RE.search(title)
        or _AUDIO_EXTRA_RE.search(title)
        or _disp(stream, "visual_impaired")
        or _disp(stream, "comment")
    )


def _keep_every_audio_language(allowed, info, tagdata):
    """True when the allowed languages cannot be trusted to include the original audio."""
    present = {_lang(a) for a in info.audio}
    original = getattr(tagdata, "original_language", None)
    return original not in present or not any(lang in allowed and lang not in PT_LANGS for lang in present)


def skipStream(mp, stream, info, path, tagdata):
    stype = getattr(stream, "type", None)

    if stype == "audio":
        # The list SMA checks right after this hook; empty means every language is accepted.
        allowed = mp.settings.awl
        if allowed and _lang(stream) not in allowed and _keep_every_audio_language(allowed, info, tagdata):
            extra = sorted({_lang(a) for a in info.audio} - set(allowed))
            mp.log.info("Keeping audio in %s: it may be the original language." % ", ".join(extra))
            allowed.extend(extra)

    if stype == "subtitle" and _is_unreadable(stream):
        mp.log.info(
            "Skipping subtitle stream %s (codec %r, title=%r): ffmpeg cannot read this subtitle format."
            % (stream.index, getattr(stream, "codec", None), _title(stream))
        )
        return True

    if stype == "subtitle" and _is_pt(stream):
        if stream.index in _kept_subtitle_indexes(info):
            return False
        mp.log.info(
            "Skipping subtitle stream %s (%s, title=%r): only one full + one forced pt-BR subtitle are kept."
            % (stream.index, _classify_subtitle(stream), _title(stream))
        )
        return True

    if stype == "audio" and _is_pt(stream) and not _is_regular_pt_audio(stream):
        others = [a for a in info.audio if a.index != stream.index and _is_pt(a) and _is_regular_pt_audio(a)]
        if others:
            mp.log.info(
                "Skipping audio stream %s (title=%r): Portugal/description/commentary track, regular Portuguese audio %s kept."
                % (stream.index, _title(stream), others[0].index)
            )
            return True

    return False
