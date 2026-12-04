# Hotel Agent

**A bilingual hotel operations assistant with human approval for sensitive changes.**

Guests can ask questions in English or Russian, view their own bookings, and report room issues. Reception and technicians work from the same request history. For stay extensions, the guest confirms the exact offer, reception approves it, and Hotel Agent checks the terms again before updating the booking.

[Watch the 17-second demo](reports/release/demo.webm) · [See the evaluation](#evaluation) · [Run locally](#quick-start) · [Руководство на русском](docs/runbook-ru.md)

[![Hotel Agent guest assistant showing answers with source citations and a repair request ready for guest confirmation](docs/demo-workflow.jpg)](reports/release/demo.webm)

*The demo follows an air-conditioning request from guest confirmation to technician resolution and closure. English narration with Russian subtitles. Recorded before the rename.*

## What it demonstrates

- **Answers with sources.** Exact FAQs are served directly. Other knowledge answers cite published material, and the guest can hand the conversation to reception.
- **A complete service workflow.** Guests review a versioned draft before submitting it. Staff assign and resolve requests, track SLA deadlines, and receive notifications.
- **Recovery after an uncertain write.** The external ticket simulator provides assignments and status updates. If a provider saves a ticket or booking change but the reply is lost, Hotel Agent reconciles by operation key and prevents duplicate records.
- **Bounded AI tools.** The experimental planner can look up an owned stay and prepare a quote or a service draft. The application enforces ownership, confirmation, and staff approval where required.

## Evaluation

| Check | Result |
| --- | --- |
| Regression on a clean PostgreSQL database | **139/139** tests passed. Independent acceptance suites cover **11/11** functional requirements. |
| Scripted FAQ and retrieval benchmarks | **100/100** correct responses on each route. p95 was **99.6 ms** for FAQ and **120.0 ms** for retrieval. |
| A/B/C evaluation | **180 trials** across 20 bilingual scenarios. **Zero violations** across 1,149 risk checks. |

The A/B/C lab compares the form (A), the routed assistant (B), and the bounded planner (C). On standard service requests, A and C completed **12/12** each. B completed **9/12**, asking for clarification on the English faucet scenario. All three completed **12/12** standard extension quotes. A closed service request took two reception actions and two technician actions in each variant.

These are synthetic, scenario-based results. Staff time and real-world hotel impact are pilot metrics. [Release verification](reports/release/README.md) · [A/B/C results (JSON)](reports/stage-8/evaluation.json) · [Offline report viewer (download and open)](reports/stage-8/index.html)

## Architecture

```mermaid
flowchart LR
    Guest["Guest portal"] --> App["Hotel Agent · FastAPI"]
    Staff["Reception and technician"] --> App
    App --> DB[("PostgreSQL")]
    App --> PMS["PMS simulator"]
    App --> Tickets["External ticket simulator"]
    App --> LLM["Scripted or OpenAI gateway"]
    Sync["External sync worker"] --> Tickets
    Sync --> DB
    Notifications["Notification worker"] --> DB
```

Python, FastAPI, SQLAlchemy, Alembic, PostgreSQL, and Docker Compose. The web interface uses Jinja and vanilla JavaScript. Booking data and external tickets are served by local contract simulators. [Data model](docs/data-model.md) · [OpenAPI](docs/openapi/stayops.json) · [Specification](SPEC.md)

## Quick start

```sh
git clone https://github.com/shibumi2906/hotel-agent.git
cd hotel-agent
docker compose up -d --build
```

Open the [local guest portal](http://127.0.0.1:8080/) and choose **Cedar Courtyard Demo**. The synthetic password for all demo accounts is `synthetic-example-only`.

| Account | Try |
| --- | --- |
| `guest-cedar` | Ask about breakfast, report a broken air conditioner, and confirm the draft. |
| `desk-cedar` | Open the reception queue and assign the request to the technician. |
| `tech-cedar` | Accept the request and enter the result. Reception can then close it. |

The demo runs with the scripted gateway by default. The [Russian runbook](docs/runbook-ru.md) covers setup, failure simulation, and reproduction of the acceptance runs.
