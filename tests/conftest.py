import pytest

# Stable scenario references from stage-0/acceptance.md. Composite regression
# tests retain the primary suite and may cover more than one scenario.
REGRESSION_CASES = {
    "session_rotation_logout_csrf_and_roles": ("S01", "S02", "S07"),
    "owned_reservations_checked_before_pms_and_cross_hotel": ("S01", "B24"),
    "extension_does_not_mutate_booking_and_unavailable_dates": ("B09", "B10"),
    "pms_outage_and_wrong_object_are_fail_closed": ("S04", "B15"),
    "public_availability_and_portal": ("B08",),
    "simulator_contract_and_outage_switch": ("B06", "B08", "B09", "B15"),
    "login_rate_limit": ("S07",),
    "public_exact_faq_cites_and_guest_login_isolates_history": ("B01", "S02", "S03"),
    "guest_retrieval_and_cross_hotel_source_filtering": ("B03", "S03"),
    "lexical_and_hybrid_are_queryable_independently": ("B03",),
    "publication_validate_preview_replace_withdraw_and_hotel_scope": ("S12", "B16", "B17"),
    "pms_owner_outage_and_request_handoff_without_claiming_creation": ("B15", "S01"),
    "real_gateway_config_does_not_grant_tools": ("S05",),
    "model_outage_does_not_disable_exact_faq": ("B14", "B01"),
    "real_gateway_grounding_and_outage_with_mock_transport": ("S03", "B14"),
    "conflicting_published_policies_offer_handoff": ("B05",),
    "fr01_faq_ambiguity_and_fr02_weak_match": ("B02", "B04"),
    "fr03_choose_owned_reservation_and_fr06_cancellation_handoff": ("B07", "B12"),
    "fr04_hotel_local_tomorrow_and_fresh_quote": ("B08", "B10", "S04"),
    "fr05_draft_version_expiry_active_scope_and_retry": ("S08", "S09", "S10", "B23"),
    "confirmation_rolls_back_if_event_fails": ("S11",),
    "fr07_lifecycle_concurrent_assignment_and_projections": ("B11", "S06", "S10"),
    "fr11_sla_boundary_all_priorities": ("B18",),
    "fr11_grouping_utc_boundary_and_reopen_decisions": ("B19", "B20", "B21", "S09", "S10", "S14"),
    "dialog_draft_assignee_status_and_reopen": ("B11", "B18", "B19", "B20", "S09"),
    "visitor_handoff_emergency_retry_and_manual_dialog": ("B13", "B14", "B22", "S02"),
}

CRITICAL_BUSINESS = {"B06", "B09", "B10", "B11", "B13", "B15", "B22", "B24"}


def pytest_configure(config):
    config.addinivalue_line("markers", "business: business scenarios and AI evaluations")
    config.addinivalue_line("markers", "integrity: security and data integrity")
    config.addinivalue_line("markers", "scenarios(*codes): scenario codes from the acceptance matrix")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    for item in items:
        marker = item.get_closest_marker("scenarios")
        codes = marker.args if marker else REGRESSION_CASES.get(item.originalname.removeprefix("test_"), ())
        if not codes:
            continue
        suite = "business" if codes[0].startswith("B") else "integrity"
        item.add_marker(suite)
        critical = any(code.startswith("S") or code in CRITICAL_BUSINESS for code in codes)
        item.user_properties.extend([("suite", suite), ("scenarios", ",".join(codes)),
                                     ("critical", str(critical).lower())])
