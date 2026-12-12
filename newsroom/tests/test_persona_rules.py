"""Persona rules: bylines are built, never written; claims are caught."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from newsroom.persona_rules import (
    AI_DISCLOSURE,
    DEFAULT_PERSONAS_PATH,
    InvalidPersonaConfigError,
    Persona,
    PersonaRegistry,
    UnknownPersonaError,
)


def _document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "version": 1,
        "shared": {"accountable_editor": "Andre Kõpu", "byline_suffix": AI_DISCLOSURE},
        "personas": [
            {
                "id": "nida",
                "name": "Ilze Nida",
                "beat": "Economy & Labour",
                "sections": ["economy"],
                "voice": {"summary": "Patient."},
            },
            {
                "id": "saulkrasti",
                "name": "Dace Saulkrasti",
                "beat": "Editorial Review",
                "sections": ["government"],
                "role": "editor",
                "expertise": ["Editorial review"],
            }
        ],
        "routing": {"economy": "nida"},
    }
    document.update(overrides)
    return document


# ── configuration that must be refused ──────────────────────────────────


def test_should_reject_a_routing_entry_pointing_at_an_unknown_persona() -> None:
    with pytest.raises(InvalidPersonaConfigError, match="unknown persona"):
        PersonaRegistry.from_mapping(_document(routing={"economy": "marta"}))


def test_should_reject_a_byline_suffix_that_is_not_the_disclosure_token() -> None:
    # The validator looks for this exact substring. Changing it here without
    # changing the validator would silently disable the disclosure gate.
    document = _document()
    document["shared"]["byline_suffix"] = "AI reporter"

    with pytest.raises(InvalidPersonaConfigError, match="byline_suffix"):
        PersonaRegistry.from_mapping(document)


def test_should_reject_a_persona_with_no_beat() -> None:
    document = _document()
    del document["personas"][0]["beat"]

    with pytest.raises(InvalidPersonaConfigError, match="`beat` is required"):
        PersonaRegistry.from_mapping(document)


def test_should_reject_duplicate_persona_ids() -> None:
    document = _document()
    document["personas"].append(dict(document["personas"][0]))

    with pytest.raises(InvalidPersonaConfigError, match="duplicate persona id"):
        PersonaRegistry.from_mapping(document)


def test_should_reject_an_empty_routing_map() -> None:
    with pytest.raises(InvalidPersonaConfigError, match="non-empty `routing`"):
        PersonaRegistry.from_mapping(_document(routing={}))


def test_should_raise_for_an_unknown_persona_id(personas: PersonaRegistry) -> None:
    with pytest.raises(UnknownPersonaError):
        personas.get("marta")


def test_should_raise_for_a_section_with_no_routed_correspondent(
    personas: PersonaRegistry,
) -> None:
    with pytest.raises(UnknownPersonaError, match="no routed correspondent"):
        personas.persona_for_section("sport")


# ── bylines ─────────────────────────────────────────────────────────────


def test_should_build_a_byline_that_discloses_ai_authorship(
    personas: PersonaRegistry,
) -> None:
    assert personas.byline_for("kolka") == "Gintaras Kolka · AI correspondent, Maritime & Trade"


def test_should_build_a_disclosed_byline_for_every_correspondent(
    personas: PersonaRegistry,
) -> None:
    for persona in personas.correspondents:
        assert AI_DISCLOSURE in persona.byline
        assert persona.byline.startswith(persona.name)
        assert persona.byline.endswith(persona.beat)


def test_should_not_accept_a_byline_missing_the_disclosure(
    personas: PersonaRegistry,
) -> None:
    assert personas.byline_discloses_ai("Gintaras Kolka · Maritime correspondent") is False
    assert personas.byline_discloses_ai(None) is False
    assert personas.byline_discloses_ai("") is False


def test_should_route_a_section_to_its_correspondent(personas: PersonaRegistry) -> None:
    assert personas.persona_for_section("energy").id == "akmensrags"
    assert personas.persona_for_section("maritime").id == "kolka"
    assert personas.byline_for_section("environment").startswith("Kadri Ristna")


def test_should_route_deterministically(personas: PersonaRegistry) -> None:
    first = [personas.persona_for_section("economy").id for _ in range(5)]

    assert set(first) == {"nida"}


def test_correspondents_and_editor_have_distinct_roles(personas: PersonaRegistry) -> None:
    assert {p.id: p.name for p in personas.correspondents} == {
        "nida": "Ilze Nida",
        "akmensrags": "Marek Akmeņrags",
        "kolka": "Gintaras Kolka",
        "ristna": "Kadri Ristna",
        "irbene": "Rasa Irbene",
    }
    editor = personas.get("saulkrasti")
    assert editor.role == "editor"
    assert editor.byline == "Dace Saulkrasti · AI editor, Editorial Review"
    assert personas.accountable_editor not in {p.name for p in personas.correspondents}
    with pytest.raises(UnknownPersonaError, match="not a correspondent"):
        personas.byline_for(editor.id)


def test_should_reject_routing_to_an_editor() -> None:
    document = _document()
    document["routing"]["economy"] = "saulkrasti"
    with pytest.raises(InvalidPersonaConfigError, match="not a correspondent"):
        PersonaRegistry.from_mapping(document)


def test_should_reject_unknown_persona_roles() -> None:
    document = _document()
    document["personas"][0]["role"] = "correspondant"
    with pytest.raises(InvalidPersonaConfigError, match="role"):
        PersonaRegistry.from_mapping(document)


def test_should_reject_non_string_role_that_compares_equal() -> None:
    class PretendEditor:
        def __eq__(self, other: object) -> bool:
            return other == "editor"

    document = _document()
    document["personas"][0]["role"] = PretendEditor()
    with pytest.raises(InvalidPersonaConfigError, match="role"):
        PersonaRegistry.from_mapping(document)


@pytest.mark.parametrize("role", ["unknown", None, 42])
def test_should_reject_invalid_roles_on_direct_persona_construction(role: Any) -> None:
    with pytest.raises(InvalidPersonaConfigError, match="role"):
        Persona(id="x", name="Example", beat="Example", sections=("economy",), role=role)


def test_positional_persona_construction_keeps_its_pre_role_field_order() -> None:
    voice = {"summary": "Patient."}
    persona = Persona(
        "nida",
        "Ilze Nida",
        "Economy & Labour",
        ("economy",),
        "Nida lighthouse",
        ("wage statistics",),
        "Latvian labour data",
        "Latvia",
        voice,
    )

    assert persona.landmark == "Nida lighthouse"
    assert persona.expertise == ("wage statistics",)
    assert persona.trained_on == "Latvian labour data"
    assert persona.country == "Latvia"
    assert persona.voice == voice
    assert persona.role == "correspondent"


@pytest.mark.parametrize("expertise", [(), ("",), ("   ",)])
def test_should_reject_directly_constructed_editor_without_usable_expertise(
    expertise: tuple[str, ...],
) -> None:
    with pytest.raises(InvalidPersonaConfigError, match="expertise"):
        Persona(
            id="saulkrasti",
            name="Dace Saulkrasti",
            beat="Editorial Review",
            sections=("government",),
            expertise=expertise,
            role="editor",
        )


@pytest.mark.parametrize("expertise", [None, [], "not a list", [""], [42]])
def test_should_reject_editor_without_usable_expertise(expertise: Any) -> None:
    document = _document()
    document["personas"].append({
        "id": "editor",
        "name": "Editor",
        "beat": "Editorial Review",
        "sections": ["economy"],
        "role": "editor",
        "expertise": expertise,
    })
    with pytest.raises(InvalidPersonaConfigError, match="expertise"):
        PersonaRegistry.from_mapping(document)


def test_should_reject_multiple_editors() -> None:
    document = _document()
    editor = {
        "id": "editor",
        "name": "Editor",
        "beat": "Editorial Review",
        "sections": ["economy"],
        "role": "editor",
        "expertise": ["Editorial review"],
    }
    document["personas"].extend([editor, {**editor, "id": "another-editor"}])
    with pytest.raises(InvalidPersonaConfigError, match="more than one editor"):
        PersonaRegistry.from_mapping(document)


@pytest.mark.parametrize("change", ["missing", "id", "name", "role"])
def test_should_reject_missing_or_mismatched_editor(change: str) -> None:
    document = yaml.safe_load(DEFAULT_PERSONAS_PATH.read_text(encoding="utf-8"))
    editor = next(persona for persona in document["personas"] if persona["id"] == "saulkrasti")
    if change == "missing":
        document["personas"].remove(editor)
    elif change == "id":
        editor["id"] = "another-editor"
    elif change == "name":
        editor["name"] = "Another Editor"
    else:
        editor["role"] = "correspondent"

    with pytest.raises(InvalidPersonaConfigError, match="editor"):
        PersonaRegistry.from_mapping(document)


def test_shipped_editor_configuration_is_accepted() -> None:
    document = yaml.safe_load(DEFAULT_PERSONAS_PATH.read_text(encoding="utf-8"))
    editor = PersonaRegistry.from_mapping(document).get_editor("saulkrasti")
    assert editor.name == "Dace Saulkrasti"


# ── forbidden claims ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "I visited the terminal at Ventspils.",
        "We spoke to the transmission operator.",
        "Our correspondent attended the auction.",
        "Sources told us the auction cleared early.",
        "We phoned the regulator for comment.",
        "When we asked, the operator declined.",
        "In an interview with us, the operator confirmed it.",
        "Gintaras Kolka travelled to the port of Klaipėda.",
        "The minister told this reporter the plan was on track.",
    ],
)
def test_should_flag_claims_of_lived_experience(
    personas: PersonaRegistry, text: str
) -> None:
    assert personas.find_forbidden_claims(text), f"claim went undetected: {text!r}"


@pytest.mark.parametrize(
    "text",
    [
        "The data shows cargo volumes fell against the same month a year earlier.",
        "Cargo travelled through Ventspils on its way to Poland.",
        "The vessel called at Riga before sailing for Gdansk.",
        "Elering published the day-ahead prices at 13:00 CET.",
        "The dataset was retrieved on 2026-08-24 and covers the whole year.",
    ],
)
def test_should_not_flag_ordinary_data_prose(
    personas: PersonaRegistry, text: str
) -> None:
    assert personas.find_forbidden_claims(text) == [], (
        f"false positive on ordinary prose: {text!r}"
    )


def test_should_report_a_non_canonical_byline_as_a_problem(
    personas: PersonaRegistry,
) -> None:
    problems = personas.validate_output(
        "kolka",
        "The data shows cargo fell against a year earlier.",
        byline="Marta Ozola · AI correspondent, Maritime & Trade",
    )

    assert any("canonical" in problem for problem in problems)


def test_should_report_a_byline_missing_the_disclosure_as_a_problem(
    personas: PersonaRegistry,
) -> None:
    problems = personas.validate_output(
        "kolka", "The data shows cargo fell.", byline="Gintaras Kolka · Maritime correspondent"
    )

    assert any(AI_DISCLOSURE in problem for problem in problems)


def test_should_report_no_problems_for_compliant_output(
    personas: PersonaRegistry,
) -> None:
    problems = personas.validate_output(
        "kolka",
        "The data shows cargo volumes fell 4.2% against the same month a year earlier.",
        byline="Gintaras Kolka · AI correspondent, Maritime & Trade",
    )

    assert problems == ()


def test_should_raise_when_validating_output_for_a_fabricated_correspondent(
    personas: PersonaRegistry,
) -> None:
    with pytest.raises(UnknownPersonaError):
        personas.validate_output("marta", "Anything at all.")


def test_should_expose_the_declared_shared_constraints(
    personas: PersonaRegistry,
) -> None:
    assert personas.accountable_editor == "Andre Kõpu"
    assert personas.forbidden_claims
    assert personas.required_behaviour
