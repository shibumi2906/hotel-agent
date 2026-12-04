MINUTE = 60_000
ACTIVE = {"new", "assigned", "in_progress"}
MILESTONE_STATES = {"assign": {"new"}, "start": {"assigned"}, "resolve": ACTIVE}


def overdue_milestones(row, now):
    return [name for name, states in MILESTONE_STATES.items() if row["status"] in states
            and name not in row["milestones"] and now >= row["deadlines"][name]]
