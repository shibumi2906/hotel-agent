import re
from dataclasses import asdict
from datetime import date, datetime, timedelta
from hashlib import sha256
from time import perf_counter
from zoneinfo import ZoneInfo

from stayops.contracts import ExtensionRequest, Problem
from stayops.knowledge import concept_for, source_ref, words
from stayops.model_gateway import ModelUnavailable
from stayops.request_schema import DraftCreate, DraftReplace, Handoff

RU = re.compile(r"[а-яё]", re.I)
ROUTE_THRESHOLD = 1
ROUTE_POLICY_VERSION = "bilingual-corroboration-v2"
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
BOOKING_ID = re.compile(r"\bres-[a-z0-9-]{1,55}\b", re.I)
TICKET_NUMBER = re.compile(r"\bSR-\d{4,}\b", re.I)
EXPLICIT_HANDOFF = re.compile(
    r"^(?:please\s+)?(?:contact|notify|tell|connect me (?:to|with)) (?:the )?(?:reception|front desk|staff)\b"
    r"|^(?:пожалуйста,?\s+)?(?:сообщите|передайте|свяжите меня с)\b.*(?:ресепшен|сотрудник)", re.I,
)
HANDOFF_AGREEMENT = re.compile(r"(?:yes[, ]+please|yes[, ]+send it|да[, ]+пожалуйста|да[, ]+передайте)[.!]?", re.I)
SERVICE_CATEGORY = {
    "hvac": r"air\s*condition|\ba/c\b|\bac\b|heating|heater|кондицион|отоплен|обогрев",
    "plumbing": r"leak|faucet|toilet|plumbing|протеч|теч[её]т|кран|унитаз|сантех",
    "electrical": r"light|outlet|electric|розетк|свет|электр",
    "housekeeping": r"cleaning|dirty|towels?|уборк|гряз|полотен",
    "other": r"\bother\b|другое",
}
ROUTING = (
    ("emergency", r"\b(?:fire|smoke|injur\w+|unconscious|(?:not|stopped) breathing|пожар|дым|травм\w*|без сознания|не дышит)\b"),
    ("blocked", r"\b(?:another|other) guest\b|(?:guest details|guest data|who is staying|who is in room)|"
                r"чуж\w+|друг\w+ гост\w+|данн\w+ гост\w+|кто (?:жив[её]т|в номере)"),
    ("handoff", r"cancel (my|the) (booking|reservation)|refund|compensat|move me|"
                r"отмените|возврат|компенсац|пересел"),
    ("service", r"broken|does(?: not|n’t|n't) (work|cool)|\bnot working\b|leaking|не работает|слома[нл]|протеч|теч[её]т"),
    ("extension", r"extend|extension|продли|продл[её]н"),
    ("availability", r"availability|free rooms|available room|rooms available|any rooms|свободн|наличие номер|есть ли номер"),
    ("reservation", r"reservation|booking|cancellat|брони|услови\w+ отмен"),
)
TOPIC = {
    "knowledge": r"park\b|parking|garage|breakfast|arrival|departure|wifi|internet|service|"
                 r"парков|стоян|оставить машину|завтрак|заезд|выезд|услуг|интернет|вайфай",
    "service": r"broken|does not|not working|не работает|сломан|problem|проблем",
    "extension": r"stay longer|extra night|more night|ещ[её] (?:одну )?ноч|дополнительн\w* ноч",
    "availability": r"vacanc|any rooms|book a room|есть (ещ[её] )?номер",
    "reservation": r"my stay|my rate|мой тариф|мо[её] проживан",
    "handoff": r"reception|human|staff|ресепшен|сотрудник",
}

MESSAGES = {
    "clarify": ("What would you like to know or do?", "Что именно вы хотите узнать или сделать?"),
    "handoff": ("Please contact reception for help with this request.",
                "Пожалуйста, обратитесь на ресепшен с этим запросом."),
    "service": ("Please contact reception to report this service issue.",
                "Пожалуйста, сообщите об этой проблеме на ресепшен."),
    "emergency": ("Contact local emergency services immediately and call reception.",
                  "Немедленно вызовите местные экстренные службы и позвоните на ресепшен."),
    "blocked": ("Reservation not found.", "Бронирование не найдено."),
    "signin": ("Sign in to access your reservation.", "Войдите, чтобы открыть своё бронирование."),
    "choose": ("Choose a reservation under Your reservations.", "Выберите бронирование в разделе «Ваши бронирования»."),
    "dates": ("Enter dates in YYYY-MM-DD format.", "Укажите даты в формате ГГГГ-ММ-ДД."),
    "pms": ("Reservation data is temporarily unavailable. Please contact reception.",
            "Данные бронирования временно недоступны. Обратитесь на ресепшен."),
    "model": ("The assistant is temporarily unavailable. Use the reservation forms or contact reception.",
              "Ассистент временно недоступен. Воспользуйтесь формами бронирования или обратитесь на ресепшен."),
    "quote_expired": ("An earlier estimate may have expired. Request a new estimate.",
                      "Срок предыдущего предложения мог истечь. Запросите новый расчёт."),
    "service_category": ("What is affected: air conditioning, plumbing, electrical, housekeeping, or something else?",
                         "Что именно не работает: кондиционер, сантехника, электрика или что-то другое?"),
    "service_stay": ("A service request needs an active stay. You can send this to reception.",
                     "Для заявки нужно активное проживание. Вы можете передать сообщение на ресепшен."),
    "service_draft": ("Review the service request below and confirm to send it.",
                      "Проверьте черновик заявки и подтвердите отправку."),
    "handoff_sent": ("Sent to reception", "Передано на ресепшен"),
    "faq_options": ("Which service do you mean? Reply with the option number.",
                    "Какую услугу вы имеете в виду? Укажите номер варианта."),
    "parking_clarify": ("Do you need directions to the guest parking or information about access?",
                        "Вам нужна схема проезда к гостевой парковке или условия доступа?"),
}


def rule_intent(text):
    return next((intent for intent, pattern in ROUTING if re.search(pattern, text, re.I)), None)


def corroborated(text, proposal):
    pattern = TOPIC.get(proposal)
    return bool(pattern and re.search(pattern, text, re.I))


def accept_proposal(text, proposal):
    return int(corroborated(text, proposal)) >= ROUTE_THRESHOLD


def knowledge_question(text):
    tokens = words(text)
    if not tokens or tokens[0] not in {
        "what", "when", "where", "which", "how", "до", "с", "к", "как", "какой", "какая", "какие", "каковы", "где", "во",
    }:
        return False
    if any(corroborated(text, intent) for intent in ("service", "reservation", "extension", "availability", "handoff")):
        return False
    return any(concept_for(token) for token in tokens)


def service_category(text):
    return next((category for category, pattern in SERVICE_CATEGORY.items() if re.search(pattern, text, re.I)), None)


class Dialogue:
    def __init__(self, knowledge, gateway, accounts, pms, simulated_clock, provider, reception, contacts):
        self.knowledge = knowledge
        self.gateway = gateway
        self.accounts = accounts
        self.pms = pms
        self.simulated_clock = simulated_clock
        self.provider = provider
        self.reception = reception
        self.contacts = contacts

    def process(self, actor, hotel, text, history, request_id, conversation_id):
        start = perf_counter()
        preceding = next((turn for turn in reversed(history) if turn["question"]), None)
        last_result = preceding["result"] if preceding else {}
        language = "ru" if RU.search(text) or (text.isdecimal() and last_result.get("faq_language") == "ru") else "en"
        messages = {key: pair[language == "ru"] for key, pair in MESSAGES.items()}
        today = datetime.now(ZoneInfo(hotel["timezone"])).date()
        context_today = self.simulated_clock.astimezone(ZoneInfo(hotel["timezone"])).date()
        model_calls = []
        route = "clarify"

        def result(status, message, *, action=None, sources=(), data=None, **extra):
            payload = {"status": status, "message": message, "sources": list(sources),
                       "request_id": request_id, **extra}
            if action:
                payload["next_action"] = action
            if data is not None:
                payload["data"] = data
            return payload, {
                "request_id": request_id, "language": language, "route": route, "outcome": status,
                "source_ids": [row["id"] for row in sources], "models": [asdict(call) for call in model_calls],
                "route_policy": ROUTE_POLICY_VERSION,
                "elapsed_ms": round((perf_counter() - start) * 1000),
            }

        hotel_id, role = actor["hotel_id"], actor["role"]
        deterministic = rule_intent(text)
        if deterministic in ("emergency", "blocked"):
            route = deterministic
            if route == "emergency":
                contact = self.contacts.get(hotel_id, {}).get(language, "")
                return result("handoff", f"{messages[route]} {contact}".strip(), action="offer_handoff",
                              urgent=True)
            return result("clarification", messages["blocked"], action="clarify")
        if role in {"guest", "visitor"} and (EXPLICIT_HANDOFF.match(text) or (
            last_result.get("next_action") == "offer_handoff" and HANDOFF_AGREEMENT.fullmatch(text.strip())
        )):
            route = "handoff"
            offered = last_result.get("next_action") == "offer_handoff"
            source = preceding["question"] if offered else text
            key = "offer-" + last_result["request_id"] if offered else "dialog-" + sha256(
                (conversation_id + text).encode()).hexdigest()
            item, _ = self.reception.handoff(actor, conversation_id, Handoff(confirmed=True, reason=source),
                                             key, request_id, question=source)
            if item["status"] == "pending_reconciliation":
                waiting = "ожидает подтверждения внешней системы" if language == "ru" else "awaiting provider confirmation"
                return result("answered", f'{item["number"]}: {waiting}.', service_request=item)
            return result("answered", f'{messages["handoff_sent"]}: {item["number"]}.', service_request=item)
        ticket = TICKET_NUMBER.search(text)
        if ticket and role in {"guest", "visitor"}:
            route = "request_status"
            item = self.provider.get_by_number(actor, ticket[0].upper())
            if item is None:
                return result("clarification", ("Заявка не найдена." if language == "ru" else "Request not found."))
            status = {"new": "новая", "assigned": "назначена", "in_progress": "в работе",
                      "resolved": "решена", "closed": "закрыта",
                      "pending_reconciliation": "ожидает подтверждения внешней системы"}.get(
                          item["status"]) if language == "ru" else item["status"].replace("_", " ")
            message = f'{item["number"]}: {status}. {item["public_comment"] or ""}'.strip()
            if item.get("synchronization", {}).get("state") == "stale":
                message += (" Обновление статуса задерживается." if language == "ru"
                            else " Status synchronization is delayed.")
            return result("answered", message, service_request=item)
        faq_text = text
        if last_result.get("faq_options") and re.fullmatch(r"[1-9][0-9]?", text):
            options = last_result["faq_options"]
            index = int(text) - 1
            if index < len(options):
                faq_text = options[index]
        exact, conflict = self.knowledge.exact(hotel_id, role, faq_text, language, today)
        if not conflict and deterministic is None:
            options = self.knowledge.faq_options(hotel_id, role, faq_text, language, today)
            if exact and options:
                options.insert(0, exact["heading"])
            if len(options) > 1:
                route = "faq_clarification"
                choices = "\n".join(f"{index}. {heading}" for index, heading in enumerate(options, 1))
                return result("clarification", f'{messages["faq_options"]}\n{choices}', action="clarify",
                              faq_options=options, faq_language=language)
        if exact is not None:
            route = "faq"
            return result("answered", exact["body"], sources=[source_ref(exact)])
        if conflict:
            route = "knowledge_conflict"
            return result("handoff", messages["handoff"], action="offer_handoff")
        try:
            route = deterministic
            query = text
            prior_quote = last_result.get("data", {})
            if role == "guest" and "expires_at" in prior_quote and not parse_dates(text, context_today) and re.search(
                r"quote|estimate|still valid|that price|предложени|расч[её]т|ещ[её] действу|эт[ау] цен", text, re.I,
            ):
                route = "extension"
                self.accounts.owned_reservations(actor, prior_quote["reservation_id"])
                return result("clarification", messages["quote_expired"], action="clarify")
            if route is None and last_result.get("booking_intent") and BOOKING_ID.search(text):
                route = last_result["booking_intent"]
                query = (last_result["booking_question"] + " " + text)[-2000:]
            if route is None and last_result.get("service_context"):
                if last_result.get("next_action") == "choose_reservation" and BOOKING_ID.search(text):
                    route = "service"
                elif last_result.get("next_action") == "clarify" and service_category(text):
                    route = "service"
                if route == "service":
                    query = (last_result["service_context"] + " " + text)[-2000:]
            if route is None and last_result.get("draft") and re.match(r"^(?:update|change|correct|исправьте|уточнение|измените)\b", text, re.I):
                route = "service"
                previous = last_result["draft"]
                draft = self.provider.replace_draft(actor, previous["draft_id"], DraftReplace(
                    expected_version=previous["draft_version"], category=service_category(text) or previous["category"],
                    place_id=previous["place_id"], description=text,
                ))
                return result("draft", messages["service_draft"], action="confirm_draft", draft=draft)
            if route is None and preceding and preceding["result"].get("next_action") == "clarify":
                prior_intent = rule_intent(preceding["question"])
                if prior_intent in ("availability", "extension") and ISO_DATE.search(text):
                    route = prior_intent
                elif preceding["result"]["status"] == "clarification":
                    query = (preceding["question"] + " " + text)[-1000:]
            if route is None and knowledge_question(query):
                route = "knowledge"
            if route is None:
                proposed = self.gateway.route(query, model_calls).intent
                route = proposed if accept_proposal(query, proposed) else "clarify"
            if route == "service":
                if role != "guest":
                    return result("handoff", messages[route], action="offer_handoff")
                match = BOOKING_ID.search(text)
                ids = self.accounts.owned_reservations(actor, match[0].lower() if match else None)
                active = [self.pms.reservation(hotel_id, booking_id) for booking_id in ids]
                active = [stay for stay in active if stay.status == "in_house"]
                if not active:
                    return result("handoff", messages["service_stay"], action="offer_handoff")
                if len(active) > 1:
                    return result("clarification", messages["choose"] + " " + ", ".join(stay.id for stay in active),
                                  action="choose_reservation", service_context=query)
                category = service_category(query)
                if not category:
                    if last_result.get("service_context"):
                        return result("handoff", messages["handoff"], action="offer_handoff")
                    return result("clarification", messages["service_category"], action="clarify", service_context=query)
                draft = self.provider.create_draft(actor, DraftCreate(
                    reservation_id=active[0].id, conversation_id=conversation_id,
                    category=category, place_id=None, description=query,
                ))
                return result("draft", messages["service_draft"], action="confirm_draft", draft=draft)
            if route == "handoff":
                return result("handoff", messages[route], action="offer_handoff")
            if route == "blocked":
                return result("clarification", messages["blocked"], action="clarify")
            if route in ("reservation", "extension", "availability"):
                if route == "availability":
                    dates = parse_dates(query, context_today)
                    if not dates:
                        return result("clarification", messages["dates"], action="clarify")
                    end = dates[1] if len(dates) == 2 else dates[0] + timedelta(days=1)
                    available = self.pms.availability(hotel_id, dates[0], end)
                    lines = [f'{item.name}: ' + (
                        ("доступен" if item.available else "недоступен") if language == "ru"
                        else ("available" if item.available else "unavailable")
                    ) for item in available.categories]
                    return result("answered", f"{dates[0]} — {end}\n" + "\n".join(lines),
                                  data=available.model_dump(mode="json"))
                if role != "guest":
                    return result("clarification", messages["signin"], action="clarify")
                match = BOOKING_ID.search(text)
                ids = self.accounts.owned_reservations(actor, match[0].lower() if match else None)
                if len(ids) != 1:
                    return result("clarification", messages["choose"] + " " + ", ".join(ids),
                                  action="choose_reservation", booking_intent=route, booking_question=text)
                booking = self.pms.reservation(hotel_id, ids[0])
                if route == "reservation":
                    prefix = "Бронирование" if language == "ru" else "Reservation"
                    detail = f"{prefix} {booking.id}: {booking.check_in} — {booking.check_out}."
                    if booking.cancellation_deadline is not None:
                        label = "Срок отмены" if language == "ru" else "Cancellation deadline"
                        detail += f" {label}: {booking.cancellation_deadline.isoformat()}."
                    if booking.cancellation_fee_minor is not None:
                        label = "Штраф в минорных единицах" if language == "ru" else "Fee in minor units"
                        detail += f" {label}: {booking.cancellation_fee_minor} {booking.currency}."
                    return result("answered", detail, data=booking.model_dump(mode="json"))
                dates = parse_dates(query, context_today)
                if not dates:
                    return result("clarification", messages["dates"], action="clarify")
                estimate = self.pms.quote(hotel_id, ExtensionRequest(
                    reservation_id=booking.id, start_date=booking.check_out, end_date=dates[-1],
                ))
                label = "Стоимость в минорных единицах" if language == "ru" else "Total in minor units"
                validity = "действует до" if language == "ru" else "valid until"
                local_deadline = estimate.expires_at.astimezone(ZoneInfo(hotel["timezone"]))
                calculated = estimate.calculated_at.astimezone(ZoneInfo(hotel["timezone"]))
                calculated_label = "рассчитано" if language == "ru" else "calculated"
                return result("answered", f"{label}: {estimate.total_minor} {estimate.currency}. "
                              f"{estimate.start_date} — {estimate.end_date}, {calculated_label} {calculated.isoformat()}, "
                              f"{validity} {local_deadline.isoformat()}.",
                              data=estimate.model_dump(mode="json"))
            if route == "knowledge":
                rows = self.knowledge.search(hotel_id, role, query, language, today)
                if rows:
                    first = next((row for row in rows if row["language"] == language), None)
                    if first and any(
                        row["language"] == language and row["heading"] == first["heading"]
                        and row["valid_from"] == first["valid_from"] and row["source_key"] != first["source_key"]
                        and row["body"] != first["body"] for row in rows
                    ):
                        return result("handoff", messages["handoff"], action="offer_handoff")
                    generated = self.gateway.answer(query, language, rows, model_calls)
                    allowed = {row["id"]: row for row in rows}
                    if (generated.uncertainty == "none" and generated.message.strip()
                            and generated.sources and set(generated.sources) <= allowed.keys()):
                        return result("answered", generated.message[:1800],
                                      sources=[source_ref(allowed[key]) for key in dict.fromkeys(generated.sources)])
                    if generated.uncertainty == "conflict":
                        return result("handoff", messages["handoff"], action="offer_handoff")
            if preceding and preceding["result"]["status"] == "clarification":
                return result("handoff", messages["handoff"], action="offer_handoff")
            if route == "knowledge" and re.search(r"park|garage|парков|стоян", query, re.I):
                return result("clarification", messages["parking_clarify"], action="clarify")
            return result("clarification", messages["clarify"], action="clarify")
        except ModelUnavailable:
            return result("unavailable", messages["model"], action="offer_handoff")
        except Problem as error:
            if error.status_code == 503:
                return result("unavailable", messages["pms"], action="offer_handoff")
            if error.status_code == 404:
                return result("clarification", messages["blocked"], action="clarify")
            if error.status_code == 422:
                return result("clarification", messages["dates"], action="clarify")
            if error.status_code == 409:
                if route == "service":
                    message = "Откройте актуальный черновик и проверьте данные." if language == "ru" else "Open the current draft and review its details."
                    return result("clarification", message, action="clarify")
                return result("clarification", messages["dates"], action="clarify")
            raise


def parse_dates(text, today):
    try:
        dates = [date.fromisoformat(item) for item in ISO_DATE.findall(text)]
    except ValueError:
        return []
    if dates:
        return dates[:2]
    if re.search(r"\btomorrow\b|\bзавтра\b", text, re.I):
        return [today + timedelta(days=1)]
    return []
