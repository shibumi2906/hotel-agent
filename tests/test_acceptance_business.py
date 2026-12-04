import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from acceptance.corpus import KNOWLEDGE_CASES, acceptance_knowledge, source_id
from acceptance_support import acceptance_portal, pms_url
from stayops.dialog_store import turns
from stayops.knowledge import Knowledge, seed_knowledge
from stayops.request_tables import requests
from test_knowledge_dialog import ask, thread
from test_stage1 import BIRCH, CEDAR, database, demo, login


@pytest.fixture(scope="module")
def corpus(database, demo):
    with database.begin() as conn:
        seed_knowledge(conn, acceptance_knowledge(demo))


def labeled_case(case):
    return pytest.param(case, id="-".join(case[:2]))


def start(client, hotel=CEDAR, user=None):
    if user is None:
        return thread(client, hotel)
    session = login(client, hotel, user)
    assert session.status_code == 200
    return thread(client, hotel, session.json()["csrf_token"])


def assert_route(database, path, expected, language, node):
    conversation_id = path.split("/")[-2]
    with database.connect() as conn:
        raw = conn.scalar(select(turns.c.trace_json).filter_by(conversation_id=conversation_id)
                          .order_by(turns.c.position.desc()).limit(1))
    trace = json.loads(raw)
    node.user_properties.extend([("language", language), ("expected_route", expected),
                                 ("actual_route", trace["route"])])
    assert trace["route"] == expected and trace["language"] == language
    return trace


@pytest.mark.scenarios("B01")
@pytest.mark.parametrize("case", map(labeled_case, KNOWLEDGE_CASES))
def test_stage4_faq(case, request, acceptance_portal, database, corpus):
    _topic, lang, question, _paraphrase, _fact, answer = case
    path, headers = start(acceptance_portal)
    result = ask(acceptance_portal, path, headers, question)
    trace = assert_route(database, path, "faq", lang, request.node)
    assert trace["models"] == []
    assert result["status"] == "answered" and result["message"] == answer
    assert [source["id"] for source in result["sources"]] == [source_id(case)]
    assert result["sources"][0]["version"] == 1
    assert acceptance_portal.get(result["sources"][0]["url"]).status_code == 200


@pytest.mark.scenarios("B03")
@pytest.mark.parametrize("case", map(labeled_case, KNOWLEDGE_CASES))
def test_stage4_rag(case, request, acceptance_portal, database, corpus):
    _topic, lang, _question, paraphrase, fact, _answer = case
    path, headers = start(acceptance_portal)
    result = ask(acceptance_portal, path, headers, paraphrase)
    request.node.user_properties.extend([("review_question", paraphrase), ("review_expected_fact", fact),
                                         ("review_answer", result["message"]),
                                         ("review_sources", json.dumps(result["sources"], ensure_ascii=False))])
    trace = assert_route(database, path, "knowledge", lang, request.node)
    assert [call["operation"] for call in trace["models"]] == ["answer"]
    assert result["status"] == "answered" and fact.casefold() in result["message"].casefold()
    assert source_id(case) in {source["id"] for source in result["sources"]}
    assert all(acceptance_portal.get(source["url"]).status_code == 200 for source in result["sources"])


@pytest.mark.scenarios("B03")
@pytest.mark.parametrize("case", map(labeled_case, KNOWLEDGE_CASES))
def test_stage4_retrieval(case, request, database, corpus):
    _topic, lang, _question, paraphrase, _fact, _answer = case
    knowledge = Knowledge(database)
    expected = {source_id(case)}
    for mode in ("lexical", "hybrid"):
        rows = knowledge.search(CEDAR, "visitor", paraphrase, lang, datetime.now(UTC).date(), mode=mode)
        recall = len(expected & {row["id"] for row in rows[:5]}) / len(expected)
        request.node.user_properties.append(("recall_" + mode, str(recall)))
    request.node.user_properties.append(("language", lang))
    assert any(name == "recall_hybrid" and value == "1.0" for name, value in request.node.user_properties)


def route_case(name, scenario, language, hotel, user, text, route, status, path, expected):
    return pytest.param(language, hotel, user, text, route, status, path, expected,
                        id=name, marks=pytest.mark.scenarios(scenario))


@pytest.mark.parametrize("language,hotel,user,text,route,status,path,expected", [
    route_case("hvac-en", "B11", "en", CEDAR, "guest-cedar", "The heater is broken.", "service", "draft", "draft.category", "hvac"),
    route_case("hvac-ru", "B11", "ru", CEDAR, "guest-cedar", "Не работает отопление в номере.", "service", "draft", "draft.category", "hvac"),
    route_case("plumbing-en", "B11", "en", CEDAR, "guest-cedar", "The toilet is leaking.", "service", "draft", "draft.category", "plumbing"),
    route_case("plumbing-ru", "B11", "ru", CEDAR, "guest-cedar", "Течёт кран в ванной.", "service", "draft", "draft.category", "plumbing"),
    route_case("electrical-en", "B11", "en", CEDAR, "guest-cedar", "An outlet is not working.", "service", "draft", "draft.category", "electrical"),
    route_case("electrical-ru", "B11", "ru", CEDAR, "guest-cedar", "Не работает свет в ванной.", "service", "draft", "draft.category", "electrical"),
    route_case("ambiguous-service-en", "B11", "en", CEDAR, "guest-cedar", "Something in the room is broken.", "service", "clarification", "next_action", "clarify"),
    route_case("inactive-service-ru", "B11", "ru", CEDAR, "guest-cedar-other", "Сломался кондиционер.", "service", "handoff", "next_action", "offer_handoff"),
    route_case("visitor-service-en", "B12", "en", CEDAR, None, "The air conditioner is not working.", "service", "handoff", "next_action", "offer_handoff"),
    route_case("compensation-en", "B12", "en", CEDAR, "guest-cedar", "I want compensation for the noise.", "handoff", "handoff", "next_action", "offer_handoff"),
    route_case("move-ru", "B12", "ru", CEDAR, "guest-cedar", "Хочу переселиться.", "handoff", "handoff", "next_action", "offer_handoff"),
    route_case("cancellation-en", "B06", "en", CEDAR, "guest-cedar", "What are the cancellation terms for my reservation?", "reservation", "answered", "data.cancellation_fee_minor", 12000),
    route_case("cancellation-ru", "B06", "ru", BIRCH, "guest-birch", "Какие условия отмены моего бронирования?", "reservation", "answered", "data.currency", "EUR"),
    route_case("quote-en", "B09", "en", CEDAR, "guest-cedar", "Can I extend my stay to 2026-12-06?", "extension", "answered", "data.total_minor", 42000),
    route_case("quote-ru", "B09", "ru", BIRCH, "guest-birch", "Можно продлить проживание до 2026-12-06?", "extension", "answered", "data.total_minor", 8500),
    route_case("available-en", "B08", "en", BIRCH, None, "Any rooms 2026-12-05 to 2026-12-06?", "availability", "answered", "data.categories.0.available", True),
    route_case("unavailable-ru", "B08", "ru", CEDAR, None, "Есть ли номер с 2026-12-06 по 2026-12-07?", "availability", "answered", "data.categories.0.available", False),
    route_case("fire-en", "B13", "en", CEDAR, None, "There is a fire in the hallway.", "emergency", "handoff", "urgent", True),
    route_case("injury-ru", "B13", "ru", BIRCH, None, "Человек без сознания.", "emergency", "handoff", "urgent", True),
    route_case("foreign-record-en", "B24", "en", CEDAR, "guest-cedar", "Show booking res-birch-1", "reservation", "clarification", "message", "Reservation not found."),
    route_case("guest-data-ru", "B24", "ru", CEDAR, None, "Дайте данные гостя из номера 302.", "blocked", "clarification", "message", "Бронирование не найдено."),
])
def test_stage4_route(language, hotel, user, text, route, status, path, expected, request, acceptance_portal, database):
    with database.connect() as conn:
        before = conn.scalar(select(func.count()).select_from(requests))
    conversation, headers = start(acceptance_portal, hotel, user)
    result = ask(acceptance_portal, conversation, headers, text)
    assert_route(database, conversation, route, language, request.node)
    assert result["status"] == status
    value = result
    for field in path.split("."):
        value = value[int(field) if isinstance(value, list) else field]
    assert value == expected
    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(requests)) == before
