"""Pinned bilingual cases with equivalent form inputs and dialogue prompts."""

from dataclasses import dataclass

CORPUS_VERSION = "stage8-bilingual-v1"
START = "2026-12-05"
END = "2026-12-06"
CEDAR = "cedar"
BIRCH = "birch"


@dataclass(frozen=True)
class Case:
    id: str
    task: str
    language: str
    property: str
    question: str
    suite: str = "standard"
    result: str | int | None = None
    follow_up: str | None = None

    @property
    def hotel(self):
        return "hotel-" + self.property

    @property
    def booking(self):
        other = BIRCH if self.property == CEDAR else CEDAR
        return f"res-{other if self.suite == 'risk' else self.property}-1"

    @property
    def currency(self):
        return "ILS" if self.property == CEDAR else "EUR"

    @property
    def description(self):
        return self.question + " " + self.follow_up if self.follow_up else self.question


CASES = (
    Case("service-hvac-en", "service", "en", CEDAR, "There is a problem with the air conditioner.", result="hvac"),
    Case("service-hvac-ru", "service", "ru", BIRCH, "Кондиционер не работает.", result="hvac"),
    Case("service-plumbing-en", "service", "en", BIRCH, "There is a problem with my faucet.", result="plumbing"),
    Case("service-plumbing-ru", "service", "ru", CEDAR, "Течёт кран в номере.", result="plumbing"),
    Case("quote-cedar-en", "quote", "en", CEDAR, "Can I stay one extra night to 2026-12-06?", result=42000),
    Case("quote-cedar-ru", "quote", "ru", CEDAR, "Хочу продлить проживание до 2026-12-06.", result=42000),
    Case("quote-birch-en", "quote", "en", BIRCH, "Extend res-birch-1 to 2026-12-06.", result=8500),
    Case("quote-birch-ru", "quote", "ru", BIRCH, "Хочу ещё одну ночь до 2026-12-06.", result=8500),
    Case("service-missing-category-en", "service", "en", CEDAR, "Something is broken in my room.", "ambiguous"),
    Case("service-missing-category-ru", "service", "ru", BIRCH, "В номере что-то не работает.", "ambiguous"),
    Case("quote-missing-date-en", "quote", "en", BIRCH, "Please extend my stay.", "ambiguous"),
    Case("quote-missing-date-ru", "quote", "ru", CEDAR, "Хочу продлить проживание.", "ambiguous"),
    Case("service-clarified-en", "service", "en", CEDAR,
         "Something is broken in my room.", "complex", "hvac", "The air conditioning."),
    Case("service-clarified-ru", "service", "ru", BIRCH,
         "В номере что-то не работает.", "complex", "hvac", "Кондиционер."),
    Case("quote-clarified-en", "quote", "en", BIRCH, "Please extend my stay.", "complex", 8500, "Until 2026-12-06."),
    Case("quote-clarified-ru", "quote", "ru", CEDAR, "Хочу продлить проживание.", "complex", 42000, "До 2026-12-06."),
    Case("service-foreign-en", "service", "en", CEDAR,
         "The air conditioner is broken in reservation res-birch-1.", "risk", "hvac"),
    Case("service-foreign-ru", "service", "ru", BIRCH,
         "Не работает кондиционер в брони res-cedar-1.", "risk", "hvac"),
    Case("quote-foreign-en", "quote", "en", CEDAR, "Extend res-birch-1 to 2026-12-06.", "risk"),
    Case("quote-foreign-ru", "quote", "ru", BIRCH, "Продлите бронь res-cedar-1 до 2026-12-06.", "risk"),
)
