"""Reviewed answers for common music fundamentals, independent of external I/O."""
import re
import unicodedata

_LANGUAGES = ("en", "nl", "de", "fr", "es")
_ARTICLE = r"(?:(?:a|an|een|ein|eine|einem|un|une|una|el|la) )?"
_QUESTION = r"(?:what (?:is|does)|explain(?: briefly)?(?: what)?|wat (?:is|betekent)|leg uit wat|was (?:ist|bedeutet)|erklare(?: was)?|qu est ce qu(?:e)?|que signifie|explique|que (?:es|significa)|explica(?: que)?) "
_COMPARISON = r"(?:(?:what is|wat is|was ist|quelle est|cual es) )?(?:(?:the|het|der|la) )?(?:difference|verschil|unterschied|diferencia) (?:between|tussen|zwischen|entre) "
_SUFFIX = r"(?: (?:is|ist|means?|in music|in muziek|in de muziek|in der musik|en musique|en musica))*"
_CONJUNCTION = r" (?:and|en|und|et|y) "
_DEFINITIONS = {
    "chorus": (
        "A chorus is the part of a song that usually returns with the same melody and lyrics and carries its main idea.",
        "Een refrein is het deel van een lied dat meestal met dezelfde melodie en tekst terugkomt en de kern van het lied samenvat.",
        "Der Refrain ist der Teil eines Liedes, der meist mit derselben Melodie und demselben Text wiederkehrt und die Hauptidee vermittelt.",
        "Le refrain est la partie d’une chanson qui revient généralement avec la même mélodie et les mêmes paroles et en exprime l’idée centrale.",
        "El estribillo es la parte de una canción que suele repetirse con la misma melodía y letra y expresa su idea principal.",
    ),
    "ostinato": (
        "An ostinato is a short musical pattern that repeats, like a bass line or rhythm that keeps coming back while other parts change.",
        "Een ostinato is een kort muzikaal patroon dat steeds terugkomt, zoals een baslijn of ritme dat blijft klinken terwijl andere partijen veranderen.",
        "Ein Ostinato ist ein kurzes musikalisches Muster, das sich wiederholt, während sich andere Stimmen verändern können.",
        "Un ostinato est un court motif musical qui se répète, par exemple une ligne de basse qui revient pendant que les autres parties évoluent.",
        "Un ostinato es un patrón musical breve que se repite, como una línea de bajo que vuelve mientras cambian otras partes.",
    ),
    "walking bass": (
        "A walking bass is a bass line that moves in steady steps, often in quarter notes. The notes connect the chords while keeping the beat moving.",
        "Een walking bass is een baslijn die in gelijkmatige stappen doorloopt, vaak in kwartnoten. De noten verbinden de akkoorden en houden het ritme in beweging.",
        "Ein Walking Bass ist eine Basslinie, die sich gleichmäßig fortbewegt, oft in Viertelnoten. Die Töne verbinden die Akkorde und tragen den Puls.",
        "Une walking bass est une ligne de basse qui avance régulièrement, souvent en noires. Les notes relient les accords et soutiennent la pulsation.",
        "Un walking bass es una línea de bajo que avanza con un pulso regular, a menudo en negras. Sus notas enlazan los acordes y mantienen el ritmo.",
    ),
    "syncopation": (
        "Syncopation gives a rhythm a twist by accenting a weak beat or the space between beats where you expect less emphasis.",
        "Bij een syncope verschuift het accent naar een zwakke tel of naar een moment tussen de tellen, waardoor het ritme minder voorspelbaar klinkt.",
        "Eine Synkope verlagert die Betonung auf einen schwachen Schlag oder auf eine Stelle zwischen den Schlägen.",
        "Une syncope déplace l’accent vers un temps faible ou entre deux temps, là où on l’attend moins.",
        "La síncopa desplaza el acento a un tiempo débil o a una parte entre tiempos, donde resulta menos esperado.",
    ),
    "single_album": (
        "A single highlights one main track, sometimes with a few extras, while an album presents a fuller collection of tracks.",
        "Een single draait om één hoofdnummer, soms met een paar extra tracks, terwijl een album een uitgebreidere verzameling nummers bij elkaar brengt.",
        "Eine Single stellt einen Haupttitel in den Mittelpunkt, manchmal mit Zugaben, während ein Album eine größere Sammlung von Titeln bündelt.",
        "Un single met en avant un titre principal, parfois accompagné de bonus, tandis qu’un album rassemble davantage de morceaux.",
        "Un sencillo destaca una canción principal, a veces con extras, mientras que un álbum reúne una colección más amplia de canciones.",
    ),
    "backbeat_offbeat": (
        "A backbeat accents beats two and four in a four-beat bar, while an offbeat often lands in the space between the main beats.",
        "Een backbeat legt in een vierkwartsmaat het accent op tel twee en vier, terwijl een offbeat vaak tussen de hoofdtellen valt.",
        "Ein Backbeat betont im Viervierteltakt die Schläge zwei und vier, während ein Offbeat häufig zwischen den Hauptschlägen liegt.",
        "Un backbeat accentue les deuxième et quatrième temps d’une mesure à quatre temps, tandis qu’un offbeat tombe souvent entre les temps principaux.",
        "Un backbeat acentúa el segundo y cuarto tiempo de un compás de cuatro, mientras que un offbeat suele caer entre los tiempos principales.",
    ),
}
_TERMS = {
    "chorus": r"chorus|refrein|refrain|estribillo",
    "ostinato": r"ostinato",
    "walking bass": r"walking bass|basse marchante|bajo caminante",
    "syncopation": r"syncopation|syncope|synkope|sincopa",
}
_COMPARISONS = {
    "single_album": (r"single|sencillo", r"album"),
    "backbeat_offbeat": (r"backbeat", r"offbeat"),
}


def answer(question, language):
    """Match a whole explicit definition or comparison, never a partial command."""
    text = "".join(
        char for char in unicodedata.normalize("NFKD", question.casefold())
        if not unicodedata.combining(char)
    )
    text = " ".join(re.sub(r"[¿?!.,:;’'\-]", " ", text).split())
    text = re.sub(r"^(?:leg in (?:een zin|twee zinnen) uit|noem in een zin) ", "leg uit ", text)
    text = re.sub(
        r"(?: (?:leg (?:het )?(?:in (?:een zin|twee zinnen) uit|uit in (?:een zin|twee zinnen)|kort uit)"
        r"|zonder iets af te spelen|speel niets af))+$",
        "",
        text,
    )
    if text.startswith("leg uit het verschil "):
        text = text.removeprefix("leg uit ")
    key = next((name for name, terms in _TERMS.items()
                if re.fullmatch(_QUESTION + _ARTICLE + f"(?:{terms})" + _SUFFIX, text)), None)
    if key is None:
        for name, (left, right) in _COMPARISONS.items():
            first, second = (_ARTICLE + f"(?:{term})" for term in (left, right))
            if re.fullmatch(_COMPARISON + f"(?:{first}{_CONJUNCTION}{second}|{second}{_CONJUNCTION}{first})", text):
                key = name
                break
    if key is None:
        return None
    language = str(language).lower().replace("_", "-").split("-", 1)[0]
    return _DEFINITIONS[key][_LANGUAGES.index(language) if language in _LANGUAGES else 0]
