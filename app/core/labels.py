"""Display labels shared by the web API and docs."""

LANGUAGE_LABELS = {
    "de": "Deutsch",
    "en": "Englisch",
    "zh": "Chinesisch",
    "ja": "Japanisch",
    "ko": "Koreanisch",
    "fr": "Französisch",
    "es": "Spanisch",
    "it": "Italienisch",
    "ru": "Russisch",
    "pt": "Portugiesisch",
    "nl": "Niederländisch",
    "pl": "Polnisch",
    "cs": "Tschechisch",
    "da": "Dänisch",
    "sv": "Schwedisch",
    "no": "Norwegisch",
    "fi": "Finnisch",
    "hu": "Ungarisch",
    "el": "Griechisch",
    "ar": "Arabisch",
}


LANGUAGE_LABELS_EN = {
    "de": "German",
    "en": "English",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "ru": "Russian",
    "pt": "Portuguese",
    "nl": "Dutch",
    "pl": "Polish",
    "cs": "Czech",
    "da": "Danish",
    "sv": "Swedish",
    "no": "Norwegian",
    "fi": "Finnish",
    "hu": "Hungarian",
    "el": "Greek",
    "ar": "Arabic",
}


def language_label(code: str) -> str:
    return LANGUAGE_LABELS.get(code, code)


def language_label_en(code: str) -> str:
    return LANGUAGE_LABELS_EN.get(code, code)
