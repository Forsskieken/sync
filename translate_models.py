"""translate_models - which model translates which pair of languages. Only this table and
translate-models.sha256 change when another model is taken.

A step is a model directory (under <models>/translate/) and, for a model that knows several
target languages, the token that says which one, such as ">>nld<<". One directory may serve
several pairs. Two steps: by way of English. The directories and tokens are part of the key of
kept results, so a new model gets a new directory name: under the old name, lines of the old
model would be taken over.
"""

from typing import NamedTuple, Optional, Tuple


class Step(NamedTuple):
    dir: str                # [a-z0-9][a-z0-9_-]*, install-align.sh refuses anything else
    token: str = ""         # one token put before the source pieces; "" for a one-language model


_EN_NL = Step("opus-en-nl")

PAIRS = {
    ("eng", "nld"): (_EN_NL,),
    ("deu", "nld"): (Step("opus-de-nl"),),
    ("swe", "nld"): (Step("opus-sv-nl"),),
    ("spa", "nld"): (Step("opus-es-nl"),),
    ("fin", "nld"): (Step("opus-fi-nl"),),
    # no good direct model to Dutch (Norwegian has one, but it measured far worse than this way)
    ("nor", "nld"): (Step("opus-gmq-en"), _EN_NL),
    ("dan", "nld"): (Step("opus-da-en"), _EN_NL),
    ("fra", "nld"): (Step("opus-fr-en"), _EN_NL),
    ("swe", "eng"): (Step("opus-sv-en"),),
    ("nor", "eng"): (Step("opus-gmq-en"),),     # the model for the Germanic languages of the north
    ("dan", "eng"): (Step("opus-da-en"),),
    ("deu", "eng"): (Step("opus-de-en"),),
    ("fra", "eng"): (Step("opus-fr-en"),),
    ("spa", "eng"): (Step("opus-es-en"),),
    ("fin", "eng"): (Step("opus-fi-en"),),
}

ALL_DIRS = tuple(sorted({step.dir for steps in PAIRS.values() for step in steps}))


def steps(source: str, target: str) -> Optional[Tuple[Step, ...]]:
    """The models to run one after the other, or None for a pair that is not offered."""
    return PAIRS.get((source, target))


def model_dirs(source: str, target: str) -> Optional[Tuple[str, ...]]:
    found = steps(source, target)
    return tuple(step.dir for step in found) if found else None
