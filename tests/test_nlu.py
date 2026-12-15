import unittest

from helpers import ROOT  # noqa: F401  (adds project root to sys.path)
from kuralpulse import nlu

TA = {"ta", "en"}
HI = {"hi", "en"}
ALL = {"en", "hi", "ta", "te", "kn", "ml", "bn", "mr"}


class YesNo(unittest.TestCase):
    def check(self, text, expect, langs=ALL):
        p = nlu.parse_yesno(text, langs)
        self.assertEqual(p.value, expect, f"{text!r} -> {p}")

    def test_many_languages(self):
        for t in ("yes", "yeah sure", "haan ji", "हाँ", "aama", "ஆம்", "avunu", "అవును", "houdu", "ಹೌದು", "athe", "അതെ", "hyan", "হ্যাঁ", "hoy", "होय"):
            self.check(t, "yes")
        for t in ("no", "nahi", "नहीं", "illai", "இல்லை", "ledu", "లేదు", "illa", "ಇಲ್ಲ", "ഇല്ല", "na", "না", "nahi", "नाही"):
            self.check(t, "no")

    def test_code_mixed_and_noisy(self):
        self.check("aama yes yes", "yes")
        self.check("haan haan bilkul", "yes")
        self.check("seri aama", "yes")

    def test_conflict_and_garbage(self):
        self.assertEqual(nlu.parse_yesno("yes no", ALL).detail, "ambiguous")
        self.assertEqual(nlu.parse_yesno("weather is nice", ALL).detail, "no_match")
        self.assertEqual(nlu.parse_yesno("", ALL).detail, "empty")


class Ratings(unittest.TestCase):
    def val(self, text, langs=ALL, smax=5):
        return nlu.parse_rating(text, smax, langs).value

    def test_digits_words_and_scripts(self):
        self.assertEqual(self.val("4"), 4)
        self.assertEqual(self.val("four star"), 4)
        self.assertEqual(self.val("4 out of 5"), 4)
        self.assertEqual(self.val("naalu"), 4)
        self.assertEqual(self.val("நான்கு"), 4)
        self.assertEqual(self.val("पाँच"), 5)
        self.assertEqual(self.val("४"), 4)           # Devanagari digit
        self.assertEqual(self.val("௩"), 3)           # Tamil digit
        self.assertEqual(self.val("teen"), 3)

    def test_sentiment_words_and_intensifiers(self):
        self.assertEqual(self.val("romba nalla irukku"), 5)
        self.assertEqual(self.val("nalla irukku"), 4)
        self.assertEqual(self.val("ரொம்ப மோசம்"), 1)
        self.assertEqual(self.val("mosam"), 2)
        self.assertEqual(self.val("bahut accha"), 5)
        self.assertEqual(self.val("accha"), 4)
        self.assertEqual(self.val("very good"), 5)
        self.assertEqual(self.val("good"), 4)
        self.assertEqual(self.val("worst"), 1)
        self.assertEqual(self.val("paravaillai"), 3)

    def test_scale_mapping(self):
        self.assertEqual(self.val("excellent", smax=9), 9)
        self.assertEqual(self.val("terrible", smax=9), 1)
        self.assertEqual(self.val("average", smax=9), 5)

    def test_rejects(self):
        self.assertEqual(nlu.parse_rating("seven", 5, ALL).detail, "out_of_range")
        self.assertEqual(nlu.parse_rating("two or three", 5, ALL).detail, "ambiguous")
        self.assertEqual(nlu.parse_rating("blah blah", 5, ALL).detail, "no_match")

    def test_homophones_only_count_in_short_utterances(self):
        self.assertEqual(self.val("for"), 4)
        self.assertIsNone(self.val("I want it for my friend and for the family today"))


class Choices(unittest.TestCase):
    OPTS = [["price", "விலை", "vilai", "cost"], ["quality", "தரம்", "tharam"], ["fast delivery", "delivery"]]

    def test_by_keyword_number_and_script(self):
        self.assertEqual(nlu.parse_choice("the cost is the issue", self.OPTS, ALL).value, 1)
        self.assertEqual(nlu.parse_choice("தரம்", self.OPTS, ALL).value, 2)
        self.assertEqual(nlu.parse_choice("moonu", self.OPTS, ALL).value, 3)
        self.assertEqual(nlu.parse_choice("2", self.OPTS, ALL).value, 2)

    def test_fuzzy_misrecognition(self):
        self.assertEqual(nlu.parse_choice("qualitty", self.OPTS, ALL).value, 2)

    def test_ambiguous_and_none(self):
        self.assertEqual(nlu.parse_choice("price and quality", self.OPTS, ALL).detail, "ambiguous")
        self.assertEqual(nlu.parse_choice("nothing here", self.OPTS, ALL).detail, "no_match")


class Language(unittest.TestCase):
    def test_script_detection(self):
        self.assertEqual(nlu.detect_language("வணக்கம்")[0], "ta")
        self.assertEqual(nlu.detect_language("నమస్కారం")[0], "te")
        self.assertEqual(nlu.detect_language("नमस्ते")[0], "hi")
        self.assertEqual(nlu.detect_language("नमस्कार, खूप छान आहे")[0], "mr")
        self.assertEqual(nlu.detect_language("hello thanks")[0], "en")

    def test_mixed_flag(self):
        lang, mixed = nlu.detect_language("romba nalla irukku very good")
        self.assertEqual((lang, mixed), ("ta", True))
        lang, mixed = nlu.detect_language("நல்லா இருக்கு four star")
        self.assertEqual((lang, mixed), ("ta", True))

    def test_language_menu_choice(self):
        langs = ["en", "ta", "hi"]
        self.assertEqual(nlu.parse_language_choice("2", langs), "ta")
        self.assertEqual(nlu.parse_language_choice("tamil", langs), "ta")
        self.assertEqual(nlu.parse_language_choice("हिंदी", langs), "hi")
        self.assertIsNone(nlu.parse_language_choice("9", langs))


class Normalize(unittest.TestCase):
    def test_keeps_indic_combining_marks(self):
        self.assertEqual(nlu.normalize("நல்லா  இருக்கு!"), "நல்லா இருக்கு")
        self.assertEqual(nlu.normalize("Four, STAR."), "four star")


if __name__ == "__main__":
    unittest.main()
