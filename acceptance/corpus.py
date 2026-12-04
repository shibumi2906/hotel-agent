"""Held-out synthetic knowledge cases. Values are shared by FAQ and retrieval."""

CORPUS_VERSION = "stage4-held-out-v2"

# Topic, language, exact question, paraphrase, required literal, approved answer.
KNOWLEDGE_CASES = (
    ("breakfast", "en", "What time is breakfast?", "When does breakfast finish?", "10:00", "07:00–10:00 local time."),
    ("breakfast", "ru", "Во сколько завтрак?", "До скольких подают завтрак?", "10:00", "С 07:00 до 10:00 по местному времени."),
    ("wifi", "en", "What is the WiFi network?", "Which WiFi network should I use?", "Cedar-Guest", "Connect to the Cedar-Guest WiFi network."),
    ("wifi", "ru", "Как называется сеть WiFi?", "К какой сети WiFi подключиться?", "Cedar-Guest", "Подключитесь к сети WiFi Cedar-Guest."),
    ("arrival", "en", "What time does arrival check-in start?", "What are the arrival check-in hours?", "15:00", "Arrival check-in starts at 15:00 local time."),
    ("arrival", "ru", "Во сколько начинается заезд?", "С какого времени возможен заезд?", "15:00", "Заезд начинается в 15:00 по местному времени."),
    ("departure", "en", "What time is departure checkout?", "What is the departure checkout deadline?", "11:00", "Departure checkout is by 11:00 local time."),
    ("departure", "ru", "Во сколько нужно оформить выезд?", "До скольких возможен выезд?", "11:00", "Выезд до 11:00 по местному времени."),
    ("luggage", "en", "How long is the luggage service available?", "What are the luggage storage service hours?", "22:00", "The luggage storage service operates until 22:00."),
    ("luggage", "ru", "До скольких работает услуга хранения багажа?", "Каковы часы услуги хранения багажа?", "22:00", "Услуга хранения багажа доступна до 22:00."),
    ("transfer", "en", "Where does the hotel shuttle service leave from?", "Where is the shuttle service pickup meeting point?", "east entrance", "The shuttle service pickup point is the east entrance."),
    ("transfer", "ru", "Откуда отправляется услуга трансфера?", "Где точка посадки для услуги трансфера?", "восточный вход", "Точка посадки для услуги трансфера — восточный вход."),
)


def source_id(case):
    topic, language = case[:2]
    if topic == "breakfast":
        return f"breakfast-cedar-v1-{language}"
    return f"acceptance-{topic}-v1-{language}"


def acceptance_knowledge(demo):
    return dict(demo, knowledge=[
        {"id": source_id(case), "hotel_id": "hotel-cedar", "lang": case[1], "version": 1,
         "visibility": "public", "status": "published", "question": case[2], "answer": case[5]}
        for case in KNOWLEDGE_CASES if case[0] != "breakfast"
    ])
