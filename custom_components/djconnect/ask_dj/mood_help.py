"""Read-only explanations of the four DJConnect Session moods."""

import re
import unicodedata

from ..forecast_expression import COPY as FORECAST_COPY
from ..session_mood import MOODS

# Labels match the native Session picker. English/internal aliases remain usable
# in localized questions (e.g. "Wat doet de stemming Chill?").
_LABELS = {
    "en": ("Chill", "Groove", "Energy", "Party"),
    "nl": ("Rustig", "Groove", "Energie", "Feest"),
    "de": ("Entspannt", "Groove", "Energie", "Party"),
    "fr": ("Détente", "Groove", "Énergie", "Fête"),
    "es": ("Tranquilo", "Groove", "Energía", "Fiesta"),
}
# Scope follows docs/product/ACTIVE_SESSION_MOOD_V1.md: changing Mood is
# not a playback action; it informs later independently eligible DJ Moments.
_SCOPE = {
    "en": "Mood guides future DJ contributions when they fit the session. It does not change the current track or queue.",
    "nl": "De stemming geeft richting aan volgende DJ-bijdragen wanneer die bij de sessie passen. Het huidige nummer en de wachtrij veranderen daardoor niet.",
    "de": "Die Stimmung gibt künftigen DJ-Beiträgen eine Richtung, wenn sie zur Session passen. Der laufende Titel und die Warteschlange bleiben unverändert.",
    "fr": "L’ambiance oriente les prochaines interventions du DJ quand elles s’accordent avec la session. Le morceau en cours et la file d’attente ne changent pas.",
    "es": "El ambiente orienta las próximas intervenciones del DJ cuando encajen con la sesión. No cambia la canción actual ni la cola.",
}


# Runtime's _knowledge_choices boosts album/genre for Chill and
# recommendations/artist context for Energy and Party. Other factors are still
# applied, so these are preferences, not guaranteed outputs.
_PLANNER_HINTS = {
    "en": ("When suitable, album and genre stories get more weight.",
           "When suitable, suggestions and artist stories get more weight."),
    "nl": ("Als ze passen, krijgen verhalen over albums en genres meer gewicht.",
           "Als ze passen, krijgen muzieksuggesties en artiestenverhalen meer gewicht."),
    "de": ("Wenn es passt, erhalten Geschichten zu Alben und Genres mehr Gewicht.",
           "Wenn es passt, erhalten Musikempfehlungen und Künstlergeschichten mehr Gewicht."),
    "fr": ("Quand ils s’y prêtent, les récits sur les albums et les genres sont favorisés.",
           "Quand elles s’y prêtent, les suggestions musicales et les histoires d’artistes sont favorisées."),
    "es": ("Cuando encajan, ganan peso las historias sobre álbumes y géneros.",
           "Cuando encajan, ganan peso las sugerencias musicales y las historias sobre artistas."),
}


def _normalize(value):
    stripped = "".join(
        char for char in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(char)
    )
    return " ".join(re.sub(r"""[¿?!.:’'"«»“”\-]""", " ", stripped).split())


_ALIASES = {
    _normalize(label): mood
    for labels in _LABELS.values()
    for mood, label in zip(MOODS, labels, strict=True)
}
_NAME = "(?:" + "|".join(sorted(_ALIASES)) + ")"
_MOOD = r"(?:mood|stemming|stimmung|ambiance|ambiente)"
_PRODUCT = r" (?:in|bij|bei|de|en|sur) djconnect"
_SCOPE_HINT = rf"(?:{_PRODUCT})?"
_ARTICLE = r"(?:(?:the|de|het|die|der|das|la|le|el|l) )?"
_QUALIFIED_NAME = _ARTICLE + rf"(?:{_MOOD} )?({_NAME})(?: {_MOOD})?"
_SINGLE_LEAD = (
    r"(?:what (?:does|is)|wat (?:doet|is|betekent)|was (?:macht|ist|bedeutet)|"
    r"que (?:fait|signifie|es|hace|significa)|qu est ce que|a quoi sert) "
)
_NAMED = re.compile(
    _SINGLE_LEAD + _ARTICLE + rf"(?:(?:{_MOOD}) ({_NAME})|({_NAME}) (?:{_MOOD}))"
    + r"(?: (?:do|genau))?" + _SCOPE_HINT
)
_NAMED_PRODUCT = re.compile(_SINGLE_LEAD + _ARTICLE + rf"({_NAME})(?: do)?" + _PRODUCT)
_COMPARISON = re.compile(
    r"(?:(?:what is|what s|wat is|was ist|quelle est|cual es|leg uit) )?"
    r"(?:(?:the|het|der|la) )?(?:difference|verschil|unterschied|diferencia) "
    r"(?:between|tussen|zwischen|entre) " + _QUALIFIED_NAME
    + r" (?:and|en|und|et|y) " + _QUALIFIED_NAME + _SCOPE_HINT
)
_OVERVIEW = re.compile(
    r"(?:which (?:session )?moods (?:are there|can i choose)|"
    r"what (?:are the (?:session )?moods|does (?:the )?mood setting do)|"
    r"welke (?:sessie)?stemmingen (?:zijn er|kan ik kiezen)|"
    r"wat doet (?:de |een )?(?:sessie)?stemming|"
    r"welche (?:session )?stimmungen gibt es|"
    r"quelles ambiances (?:sont disponibles|puis je choisir)|"
    r"que ambientes (?:hay|puedo elegir))" + _SCOPE_HINT
)


def answer(question, language):
    """Return authored product information only for whole explanatory questions."""
    text = _normalize(question)
    if matched := _NAMED.fullmatch(text):
        moods = (_ALIASES[matched.group(1) or matched.group(2)],)
    elif matched := _NAMED_PRODUCT.fullmatch(text):
        moods = (_ALIASES[matched.group(1)],)
    elif matched := _COMPARISON.fullmatch(text):
        moods = tuple(dict.fromkeys(_ALIASES[name] for name in matched.groups()))
        # A bare generic mood word may denote a song or ordinary music term.
        # Require a product hint for the ambiguous Groove/Energy pair.
        if len(moods) != 2 or (
            not re.search(rf"\b(?:{_MOOD}|djconnect)\b", text)
            and not any(mood in {"chill", "party"} for mood in moods)
        ):
            return None
    elif _OVERVIEW.fullmatch(text):
        moods = MOODS
    else:
        return None

    locale = str(language).lower().replace("_", "-").split("-", 1)[0]
    locale = locale if locale in _LABELS else "en"
    labels = dict(zip(MOODS, _LABELS[locale], strict=True))
    separator = " : " if locale == "fr" else ": "
    explanations = [f"{labels[mood]}{separator}{FORECAST_COPY[locale][mood]}" for mood in moods]
    if len(moods) == 1 and moods[0] != "groove":
        # Multi-mood explanations keep the contrast short and avoid repeating hints.
        explanations.append(_PLANNER_HINTS[locale][int(moods[0] != "chill")])
    return " ".join((*explanations, _SCOPE[locale]))
