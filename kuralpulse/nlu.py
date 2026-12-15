"""Understanding short spoken answers in Indian languages, including code-mixed speech.

The speech recogniser (browser Web Speech API or Twilio <Gather>) gives us text plus a
confidence. This module turns that text into a structured value (yes/no, a rating, a choice)
and says how certain it is. Matching works on normalised text, in native scripts and in the
romanised spellings people actually type or that recognisers produce ("aama", "romba nalla").
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


def normalize(text: Any) -> str:
    """Lowercase, fold every Unicode digit to ASCII, drop punctuation, keep Indic vowel signs."""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", str(text)).lower()
    out: List[str] = []
    for ch in text:
        if ch in "‌‍":
            continue
        cat = unicodedata.category(ch)
        if cat == "Nd":
            try:
                out.append(str(unicodedata.digit(ch)))
                continue
            except ValueError:
                pass
        if ch.isalnum() or cat[0] == "M" or ch.isspace():
            out.append(ch)
        else:
            out.append(" ")
    return " ".join("".join(out).split())


@dataclass
class Parsed:
    value: Any = None
    certainty: float = 0.0
    detail: str = "no_match"  # ok | empty | ambiguous | no_match | out_of_range
    lang: Optional[str] = None  # detected language of the utterance
    mixed: bool = False  # utterance mixes languages (code-mixing)


class Lexicon:
    """Phrase -> value table with per-language tagging and longest-phrase-first matching."""

    def __init__(self) -> None:
        self._entries: List[Tuple[str, Any, str, bool]] = []
        self._sorted = True

    def add(self, lang: str, phrases: str, value: Any, weak: bool = False) -> None:
        for phrase in phrases.split("|"):
            norm = normalize(phrase)
            if norm:
                self._entries.append((norm, value, lang, weak))
        self._sorted = False

    def _ensure_sorted(self) -> None:
        if not self._sorted:
            self._entries.sort(key=lambda e: (-len(e[0]), e[0]))
            self._sorted = True

    def find(
        self, norm_text: str, langs: Optional[Set[str]] = None
    ) -> Tuple[List[Tuple[Any, str, str]], str]:
        """Return ([(value, phrase, lang)], leftover_text). Matched phrases are consumed."""
        self._ensure_sorted()
        n_tokens = len(norm_text.split())
        work = " " + norm_text + " "
        found: List[Tuple[Any, str, str]] = []
        for phrase, value, lang, weak in self._entries:
            if langs is not None and lang not in langs:
                continue
            if weak and n_tokens > 2:
                continue
            pat = " " + phrase + " "
            while pat in work:
                work = work.replace(pat, " ", 1)
                found.append((value, phrase, lang))
        return found, " ".join(work.split())


# --------------------------------------------------------------------------- yes / no
YES = Lexicon()
NO = Lexicon()

YES.add("en", "yes|yeah|yep|yup|ok|okay|sure|correct|right|confirm|confirmed|affirmative|of course", "yes")
YES.add("hi", "haan|han|haa|ha|ji|haan ji|ji haan|theek|theek hai|sahi|bilkul|हाँ|हां|हा|जी|जी हाँ|जी हां|ठीक|ठीक है|सही|बिल्कुल", "yes")
YES.add("ta", "aama|aam|ama|aamaam|seri|sari|sariyaana|ஆம்|ஆமா|ஆமாம்|ஆமாங்க|சரி|சரிதான்", "yes")
YES.add("te", "avunu|avnu|aunu|sare|sari|అవును|ఔను|సరే|సరి", "yes")
YES.add("kn", "houdu|haudu|hudu|sari|ಹೌದು|ಸರಿ", "yes")
YES.add("ml", "athe|aanu|shari|sheri|അതെ|ശരി|ആണ്", "yes")
YES.add("bn", "hyan|hya|ha|haa|thik achhe|thik ache|ji|হ্যাঁ|হ্যা|ঠিক আছে|ঠিক|জি", "yes")
YES.add("mr", "ho|hoy|barobar|theek|होय|हो|बरोबर|ठीक आहे|ठीक", "yes")

NO.add("en", "no|nope|nah|negative|wrong", "no")
NO.add("hi", "nahi|nahin|nhi|nai|नहीं|नही|नहि|ना|मत|bilkul nahi|बिल्कुल नहीं", "no")
NO.add("ta", "illai|illa|illaye|ille|vendaam|venda|இல்லை|இல்ல|வேண்டாம்", "no")
NO.add("te", "ledu|kadu|vaddu|లేదు|కాదు|వద్దు", "no")
NO.add("kn", "illa|alla|beda|ಇಲ್ಲ|ಅಲ್ಲ|ಬೇಡ", "no")
NO.add("ml", "illa|ille|alla|venda|ഇല്ല|അല്ല|വേണ്ട", "no")
NO.add("bn", "na|nei|noy|না|নেই|নয়", "no")
NO.add("mr", "nahi|nako|नाही|नको", "no")

# --------------------------------------------------------------------------- numbers
NUMBERS = Lexicon()


def _nums(lang: str, words: Sequence[str], weak: Iterable[str] = ()) -> None:
    weak_set = set(weak)
    for i, group in enumerate(words, start=1):
        for w in group.split("|"):
            NUMBERS.add(lang, w, i, weak=w in weak_set)


_nums("en", ["one|won", "two|too", "three", "four|for|fore", "five", "six", "seven", "eight|ate", "nine"],
      weak=["won", "too", "for", "fore", "ate"])
_nums("hi", ["ek|एक", "do|दो", "teen|तीन", "char|चार", "paanch|panch|पाँच|पांच", "chhe|chhah|che|छह|छः|छे",
             "saat|sat|सात", "aath|ath|आठ", "nau|नौ"], weak=["do", "sat"])
_nums("ta", ["onru|ondru|onnu|ஒன்று|ஒண்ணு|ஒன்னு", "rendu|irandu|இரண்டு|ரெண்டு", "moonru|moonu|munu|மூன்று|மூணு",
             "naalu|nangu|நான்கு|நாலு", "anju|ainthu|ஐந்து|அஞ்சு", "aaru|ஆறு", "ezhu|yezhu|ஏழு", "ettu|எட்டு",
             "onbathu|ombathu|ஒன்பது|ஒம்போது"])
_nums("te", ["okati|ఒకటి", "rendu|రెండు", "moodu|మూడు", "naalugu|నాలుగు", "aidu|ఐదు", "aaru|ఆరు", "edu|ఏడు",
             "enimidi|ఎనిమిది", "tommidi|తొమ్మిది"])
_nums("kn", ["ondu|ಒಂದು", "eradu|ಎರಡು", "mooru|ಮೂರು", "naalku|nalku|ನಾಲ್ಕು", "aidu|ಐದು", "aaru|ಆರು", "elu|ಏಳು",
             "entu|ಎಂಟು", "ombattu|ಒಂಬತ್ತು"])
_nums("ml", ["onnu|ഒന്ന്", "randu|രണ്ട്", "moonnu|മൂന്ന്", "naalu|നാല്", "anchu|അഞ്ച്", "aaru|ആറ്", "ezhu|ഏഴ്",
             "ettu|എട്ട്", "onpathu|ombathu|ഒമ്പത്|ഒൻപത്"])
_nums("bn", ["ek|এক", "dui|দুই", "tin|তিন", "char|চার", "panch|পাঁচ", "chhoy|choy|ছয়", "shat|sat|সাত", "aat|আট",
             "noy|নয়"], weak=["tin", "sat"])
_nums("mr", ["ek|एक", "don|दोन", "teen|tin|तीन", "char|चार", "paach|pach|पाच", "saha|सहा", "saat|सात", "aath|आठ",
             "nau|नऊ"], weak=["don", "tin"])

# --------------------------------------------------------------------------- sentiment words for ratings
SENTIMENT = Lexicon()


def _sent(lang: str, level: int, phrases: str) -> None:
    SENTIMENT.add(lang, phrases, level)


_sent("en", 5, "excellent|very good|great|amazing|awesome|superb|outstanding|fantastic|best|super")
_sent("en", 4, "good|nice|fine|happy|satisfied|pretty good")
_sent("en", 3, "average|okay|ok|so so|fair|moderate|normal|neutral|decent")
_sent("en", 2, "bad|poor|not good|unhappy|dissatisfied|below average")
_sent("en", 1, "very bad|worst|terrible|awful|horrible|very poor")
_sent("hi", 5, "bahut accha|bahut achha|bahut badhiya|ekdum badhiya|shandar|zabardast|बहुत अच्छा|बहुत बढ़िया|शानदार|जबरदस्त")
_sent("hi", 4, "accha|achha|badhiya|अच्छा|बढ़िया")
_sent("hi", 3, "theek|theek hai|theek thaak|chalega|ठीक|ठीक है|ठीक ठाक|चलेगा")
_sent("hi", 2, "bura|kharab|acha nahi|accha nahi|बुरा|खराब|ख़राब")
_sent("hi", 1, "bahut bura|bahut kharab|sabse kharab|बहुत बुरा|बहुत खराब|बहुत ख़राब|सबसे खराब")
_sent("ta", 5, "romba nalla|romba super|semma|super|migavum nalla|arumai|ரொம்ப நல்லா|ரொம்ப நல்லது|மிகவும் நன்று|அருமை")
_sent("ta", 4, "nalla|nalla irukku|nallaa irukku|நல்லா இருக்கு|நல்லது|நல்ல|நன்று")
_sent("ta", 3, "paravaillai|paravailla|parava illa|sumar|சுமார்|பரவாயில்லை|பரவால்ல")
_sent("ta", 2, "mosam|kevalam|மோசம்|கேவலம்")
_sent("ta", 1, "romba mosam|romba kevalam|migavum mosam|ரொம்ப மோசம்|ரொம்ப கேவலம்|மிக மோசம்")
_sent("te", 5, "chala bagundi|chaala bagundi|adbhutam|చాలా బాగుంది|అద్భుతం")
_sent("te", 4, "bagundi|బాగుంది")
_sent("te", 3, "parledu|saripothundi|పర్లేదు|సరిపోతుంది")
_sent("te", 2, "baaledu|బాలేదు")
_sent("te", 1, "chala baaledu|ghoram|చాలా బాలేదు|ఘోరం")
_sent("kn", 5, "tumba chennagide|tumba chanagide|ತುಂಬಾ ಚೆನ್ನಾಗಿದೆ")
_sent("kn", 4, "chennagide|chanagide|olleyadu|ಚೆನ್ನಾಗಿದೆ|ಒಳ್ಳೆಯದು")
_sent("kn", 3, "parvagilla|ಪರವಾಗಿಲ್ಲ")
_sent("kn", 2, "chennagilla|kettadu|ಚೆನ್ನಾಗಿಲ್ಲ|ಕೆಟ್ಟದು")
_sent("kn", 1, "tumba chennagilla|tumba kettadu|ತುಂಬಾ ಚೆನ್ನಾಗಿಲ್ಲ")
_sent("ml", 5, "valare nannayittund|valare nannayittundu|gambheeram|വളരെ നന്നായിട്ടുണ്ട്|ഗംഭീരം")
_sent("ml", 4, "nannayittund|nannayittundu|kollaam|നന്നായിട്ടുണ്ട്|നല്ലത്|കൊള്ളാം")
_sent("ml", 3, "kuzhappamilla|കുഴപ്പമില്ല")
_sent("ml", 2, "mosham|sheriyalla|മോശം|ശരിയല്ല")
_sent("ml", 1, "valare mosham|വളരെ മോശം")
_sent("bn", 5, "khub bhalo|khub valo|darun|chomotkar|অনেক ভালো|দারুণ|চমৎকার")
_sent("bn", 4, "bhalo|valo|ভালো|ভাল")
_sent("bn", 3, "mota muti|motamuti|thik thak|thikthak|মোটামুটি|ঠিকঠাক")
_sent("bn", 2, "kharap|bhalo na|valo na|খারাপ|ভালো না")
_sent("bn", 1, "khub kharap|অনেক খারাপ|ভীষণ খারাপ")
_sent("mr", 5, "khup chhan|khup chan|uttam|zakas|खूप छान|उत्तम|झकास")
_sent("mr", 4, "chhan|chan|changle|changla|छान|चांगले|चांगला")
_sent("mr", 3, "bara|madhyam|बरे|बरं|मध्यम")
_sent("mr", 2, "vait|वाईट")
_sent("mr", 1, "khup vait|sarvat vait|खूप वाईट|सर्वात वाईट")

# Intensifiers promote "good" to "very good" and "bad" to "very bad" ("romba nalla irukku", "bahut accha").
INTENSIFIERS = {normalize(w) for w in (
    "very|really|extremely|so|too|romba|migavum|mika|ரொம்ப|மிகவும்|மிக|bahut|bohot|bahot|बहुत|बड़ा|ekdum|एकदम|"
    "chala|chaala|చాలా|tumba|thumba|ತುಂಬಾ|valare|വളരെ|ഏറെ|khub|khoob|onek|অনেক|খুব|ভীষণ|khup|खूप|atishay|अतिशय"
).split("|")}


# --------------------------------------------------------------------------- language detection
_SCRIPTS = [
    (0x0900, 0x097F, "hi"),  # Devanagari (Hindi or Marathi)
    (0x0980, 0x09FF, "bn"),
    (0x0B80, 0x0BFF, "ta"),
    (0x0C00, 0x0C7F, "te"),
    (0x0C80, 0x0CFF, "kn"),
    (0x0D00, 0x0D7F, "ml"),
]
_MARATHI_MARKERS = {normalize(w) for w in "आहे|नाही|होय|आणि|मला|तुम्ही|काय|नको|खूप|छान|चांगले".split("|")}

_ROMAN_MARKERS: Dict[str, Set[str]] = {
    "ta": set("romba illai illa aama aamaam nalla irukku vanakkam seri naan enna paravaillai mosam oru onru rendu moonu naalu anju aaru ezhu ettu".split()),
    "hi": set("haan nahi nahin accha achha bahut theek hai kya mujhe namaste bura kharab aap ji bilkul paanch teen char saat aath".split()),
    "te": set("avunu ledu bagundi chala chaala nenu emi kadu vaddu okati moodu naalugu aidu edu enimidi tommidi".split()),
    "kn": set("houdu haudu illa chennagide tumba beda nanu alla ondu eradu mooru naalku ombattu".split()),
    "ml": set("athe aanu ille illa nannayittund nannayittundu valare njan entha onnu randu moonnu anchu mosham".split()),
    "bn": set("hya hyan bhalo khub ami kemon nei kharap ek dui chhoy".split()),
    "mr": set("hoy chhan khup aahe mala kay nako changle changla vait saha".split()),
}
_ENGLISH_COMMON = set(
    "yes no ok okay good bad very great poor excellent average one two three four five six seven eight nine "
    "star stars out of the is it was i am not so fine nice best worst please thank you thanks sure right "
    "correct hello hi service quality price time rating".split()
)


def detect_language(text: str, prefer: Optional[str] = None) -> Tuple[Optional[str], bool]:
    """Best-effort language of an utterance -> (code or None, is_code_mixed)."""
    if not text:
        return None, False
    script_counts: Dict[str, int] = {}
    latin_letters = 0
    for ch in unicodedata.normalize("NFC", str(text)):
        cp = ord(ch)
        placed = False
        for lo, hi, code in _SCRIPTS:
            if lo <= cp <= hi and ch.isalpha() or (lo <= cp <= hi and unicodedata.category(ch)[0] == "M"):
                script_counts[code] = script_counts.get(code, 0) + 1
                placed = True
                break
        if not placed and ch.isascii() and ch.isalpha():
            latin_letters += 1
    norm = normalize(text)
    tokens = norm.split()
    if script_counts:
        primary = max(script_counts, key=lambda k: script_counts[k])
        if primary == "hi" and any(tok in _MARATHI_MARKERS for tok in tokens):
            primary = "mr"
        latin_tokens = [t for t in tokens if t.isascii() and any(c.isalpha() for c in t)]
        return primary, bool(latin_tokens)
    if not tokens:
        return None, False
    votes: Dict[str, int] = {}
    for tok in tokens:
        for code, words in _ROMAN_MARKERS.items():
            if tok in words:
                votes[code] = votes.get(code, 0) + 1
    english_hits = sum(1 for t in tokens if t in _ENGLISH_COMMON or t.isdigit())
    if votes:
        best = max(votes.values())
        winners = [c for c, v in votes.items() if v == best]
        primary = prefer if prefer in winners else sorted(winners)[0]
        return primary, english_hits > 0
    if english_hits and english_hits * 2 >= len(tokens):
        return "en", False
    return None, False


# --------------------------------------------------------------------------- parsers
def _certainty(leftover: str) -> float:
    n = len(leftover.split()) if leftover else 0
    if n <= 2:
        return 1.0
    if n <= 5:
        return 0.9
    return 0.75


def parse_yesno(text: str, langs: Optional[Set[str]] = None, prefer: Optional[str] = None) -> Parsed:
    norm = normalize(text)
    if not norm:
        return Parsed(detail="empty")
    lang, mixed = detect_language(text, prefer)
    yes, left = YES.find(norm, langs)
    no, left2 = NO.find(left, langs)
    if yes and no:
        return Parsed(detail="ambiguous", lang=lang, mixed=mixed)
    if not yes and not no:
        return Parsed(detail="no_match", lang=lang, mixed=mixed)
    value = "yes" if yes else "no"
    return Parsed(value=value, certainty=_certainty(left2), detail="ok", lang=lang, mixed=mixed)


def _number_candidates(norm: str, langs: Optional[Set[str]]) -> Tuple[Set[int], str]:
    cleaned = re.sub(r"\bout of \S+", " ", norm)
    values: Set[int] = {int(d) for d in re.findall(r"\d+", cleaned)}
    leftover = re.sub(r"\d+", " ", cleaned)
    matches, leftover = NUMBERS.find(" ".join(leftover.split()), langs)
    values.update(int(m[0]) for m in matches)
    leftover = " ".join(w for w in leftover.split() if w not in {"star", "stars", "number", "option", "rating", "point", "points"})
    return values, leftover


def parse_rating(text: str, scale_max: int, langs: Optional[Set[str]] = None, prefer: Optional[str] = None) -> Parsed:
    norm = normalize(text)
    if not norm:
        return Parsed(detail="empty")
    lang, mixed = detect_language(text, prefer)
    values, leftover = _number_candidates(norm, langs)
    if len(values) > 1:
        return Parsed(detail="ambiguous", lang=lang, mixed=mixed)
    if len(values) == 1:
        v = next(iter(values))
        if 1 <= v <= scale_max:
            return Parsed(value=v, certainty=_certainty(leftover), detail="ok", lang=lang, mixed=mixed)
        return Parsed(detail="out_of_range", lang=lang, mixed=mixed)
    matches, left = SENTIMENT.find(norm, langs)
    levels = {m[0] for m in matches}
    if len(levels) > 1:
        return Parsed(detail="ambiguous", lang=lang, mixed=mixed)
    if len(levels) == 1:
        lvl = next(iter(levels))
        if lvl in (2, 4) and any(tok in INTENSIFIERS for tok in norm.split()):
            lvl = 5 if lvl == 4 else 1
        value = 1 + round((lvl - 1) * (scale_max - 1) / 4)
        return Parsed(value=int(value), certainty=0.9 * _certainty(left), detail="ok", lang=lang, mixed=mixed)
    return Parsed(detail="no_match", lang=lang, mixed=mixed)


def parse_choice(
    text: str,
    options: Sequence[Sequence[str]],
    langs: Optional[Set[str]] = None,
    prefer: Optional[str] = None,
) -> Parsed:
    """options: for each option, every phrase that names it (labels in all allowed languages + keywords).

    Returns the 1-based option number as value.
    """
    norm = normalize(text)
    if not norm:
        return Parsed(detail="empty")
    lang, mixed = detect_language(text, prefer)
    n = len(options)
    values, leftover = _number_candidates(norm, langs)
    in_range = {v for v in values if 1 <= v <= n}
    if len(in_range) == 1 and len(values) == 1:
        return Parsed(value=next(iter(in_range)), certainty=_certainty(leftover), detail="ok", lang=lang, mixed=mixed)
    if len(values) > 1 and len(in_range) > 1:
        return Parsed(detail="ambiguous", lang=lang, mixed=mixed)
    padded = " " + norm + " "
    tokens = norm.split()
    exact: Dict[int, float] = {}
    for idx, variants in enumerate(options, start=1):
        for variant in variants:
            v = normalize(variant)
            if v and (" " + v + " ") in padded:
                score = len(v.split()) * 10 + len(v)
                exact[idx] = max(exact.get(idx, 0), score)
    if len(exact) == 1:
        idx = next(iter(exact))
        return Parsed(value=idx, certainty=1.0, detail="ok", lang=lang, mixed=mixed)
    if len(exact) > 1:
        return Parsed(detail="ambiguous", lang=lang, mixed=mixed)
    fuzzy: Dict[int, float] = {}
    for idx, variants in enumerate(options, start=1):
        for variant in variants:
            v = normalize(variant)
            if len(v) < 4 or " " in v:
                continue
            for tok in tokens:
                if len(tok) < 4:
                    continue
                ratio = difflib.SequenceMatcher(None, tok, v).ratio()
                if ratio >= 0.8:
                    fuzzy[idx] = max(fuzzy.get(idx, 0), ratio)
    if fuzzy:
        ranked = sorted(fuzzy.items(), key=lambda kv: -kv[1])
        if len(ranked) > 1 and abs(ranked[0][1] - ranked[1][1]) < 0.02:
            return Parsed(detail="ambiguous", lang=lang, mixed=mixed)
        return Parsed(value=ranked[0][0], certainty=0.9 * ranked[0][1], detail="ok", lang=lang, mixed=mixed)
    return Parsed(detail="no_match", lang=lang, mixed=mixed)


_LANG_NAMES: Dict[str, str] = {}
for _code, _words in {
    "en": "english|angrezi|inglish|इंग्लिश|अंग्रेजी|ஆங்கிலம்",
    "hi": "hindi|हिंदी|हिन्दी|ஹிந்தி",
    "ta": "tamil|thamizh|tamizh|தமிழ்|तमिल",
    "te": "telugu|తెలుగు|तेलुगु",
    "kn": "kannada|ಕನ್ನಡ|कन्नड़",
    "ml": "malayalam|മലയാളം|मलयालम",
    "bn": "bengali|bangla|বাংলা|बंगाली",
    "mr": "marathi|मराठी",
}.items():
    for _w in _words.split("|"):
        _LANG_NAMES[normalize(_w)] = _code


def parse_language_choice(text: str, available: Sequence[str]) -> Optional[str]:
    """Pick a language from the language menu: a digit (1..n) or a spoken language name."""
    norm = normalize(text)
    if not norm:
        return None
    digits = re.findall(r"\d+", norm)
    if len(digits) == 1 and 1 <= int(digits[0]) <= len(available):
        return available[int(digits[0]) - 1]
    padded = " " + norm + " "
    hits = {code for name, code in _LANG_NAMES.items() if (" " + name + " ") in padded and code in available}
    if len(hits) == 1:
        return next(iter(hits))
    return None


def hints(lang: str, qtype: str, scale_max: int = 5, n_options: int = 0) -> List[str]:
    """Words to bias a speech recogniser toward for a question (used for Twilio <Gather hints>)."""
    out: List[str] = []
    limit = {"rating": scale_max, "choice": n_options, "yesno": 0, "open": 0}.get(qtype, 0)
    if qtype in ("yesno",):
        for lex in (YES, NO):
            out.extend(p for p, _v, lg, _w in lex._entries if lg == lang)
    if limit:
        out.extend(p for p, v, lg, w in NUMBERS._entries if lg == lang and not w and 1 <= v <= limit)
    seen: List[str] = []
    for w in out:
        if w not in seen:
            seen.append(w)
    return seen[:40]
