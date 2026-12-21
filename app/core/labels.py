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


def language_label(code: str) -> str:
    return LANGUAGE_LABELS.get(code, code)


def languages_text(codes) -> str:
    return ", ".join(language_label(str(code)) for code in codes) or "–"
