import uuid
from collections.abc import Callable
from typing import Any, Optional

import httpx
import pytest


def test_proposes_cases_from_the_documents(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    document_id = ingest("Nature facts", "The sky is blue.\n\nGrass is green.")

    response = api.post(f"/collections/{collection_id}/eval-cases/proposals", json={})

    assert response.status_code == 201
    assert [
        (case["status"], case["question"], case["expected_answer"], case["expected_source"])
        for case in response.json()
    ] == [
        (
            "proposed",
            "What does the document say about sky blue?",
            "The sky is blue.",
            {
                "document_id": document_id,
                "document_title": "Nature facts",
                "text": "The sky is blue.",
                "start_offset": 0,
                "end_offset": 16,
            },
        ),
        (
            "proposed",
            "What does the document say about grass green?",
            "Grass is green.",
            {
                "document_id": document_id,
                "document_title": "Nature facts",
                "text": "Grass is green.",
                "start_offset": 18,
                "end_offset": 33,
            },
        ),
    ]


def test_skips_passages_the_model_finds_nothing_to_ask_about(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Nature", "# The\n\nThe sky is blue.")

    cases = _propose(api, collection_id)

    assert [case["expected_source"]["text"] for case in cases] == ["The sky is blue."]


def test_keeps_an_expected_answer_that_runs_over_several_lines(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Roads", "Roads are long\nand grey.")

    [case] = _propose(api, collection_id)

    assert case["expected_answer"] == "Roads are long\nand grey."


def test_does_not_propose_a_passage_again_after_its_case_is_moved_to_another_source(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    document_id = ingest("Nature", "The sky is blue.\n\nGrass is green.")
    [case] = _propose(api, collection_id, count=1)
    api.patch(
        f"/collections/{collection_id}/eval-cases/{case['id']}",
        json={
            "expected_source": {"document_id": document_id, "start_offset": 18, "end_offset": 33}
        },
    ).raise_for_status()

    assert [c["expected_source"]["text"] for c in _propose(api, collection_id)] == [
        "Grass is green."
    ]


def test_proposes_from_each_document_in_turn_and_never_reuses_a_passage(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Sky", "The sky is blue. Clouds are white.")
    ingest("Ground", "Grass is green. Soil is brown.")

    def propose() -> list[str]:
        return [case["expected_source"]["text"] for case in _propose(api, collection_id, 2)]

    assert propose() == ["The sky is blue.", "Grass is green."]
    assert propose() == ["Clouds are white.", "Soil is brown."]
    assert propose() == []


def _propose(api: httpx.Client, collection_id: int, count: int = 5) -> list[dict[str, Any]]:
    response = api.post(f"/collections/{collection_id}/eval-cases/proposals", json={"count": count})
    response.raise_for_status()
    cases: list[dict[str, Any]] = response.json()
    return cases


def _questions(api: httpx.Client, collection_id: int, status: str) -> list[str]:
    response = api.get(f"/collections/{collection_id}/eval-cases", params={"status": status})
    assert response.status_code == 200
    return [case["question"] for case in response.json()]


def test_approved_and_rejected_cases_leave_the_proposed_list(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Nature", "The sky is blue. Grass is green. Snow is white.")
    sky, grass, _ = _propose(api, collection_id)

    approved = api.post(f"/collections/{collection_id}/eval-cases/{sky['id']}/approve")
    rejected = api.post(f"/collections/{collection_id}/eval-cases/{grass['id']}/reject")

    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert _questions(api, collection_id, "approved") == [sky["question"]]
    assert _questions(api, collection_id, "rejected") == [grass["question"]]
    assert _questions(api, collection_id, "proposed") == [
        "What does the document say about snow white?"
    ]


def test_a_reviewer_edits_the_question_answer_and_source_before_approving(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    document_id = ingest("Nature", "The sky is blue on a clear day, and grey when it rains.")
    [case] = _propose(api, collection_id)

    edited = api.patch(
        f"/collections/{collection_id}/eval-cases/{case['id']}",
        json={
            "question": "What colour is the sky when it rains?",
            "expected_answer": "Grey.",
            "expected_source": {"document_id": document_id, "start_offset": 41, "end_offset": 55},
        },
    )
    api.post(f"/collections/{collection_id}/eval-cases/{case['id']}/approve").raise_for_status()

    assert edited.status_code == 200
    [approved] = api.get(
        f"/collections/{collection_id}/eval-cases", params={"status": "approved"}
    ).json()
    assert approved == {
        "id": case["id"],
        "collection_id": collection_id,
        "status": "approved",
        "origin": "generated",
        "edited": True,
        "question": "What colour is the sky when it rains?",
        "expected_answer": "Grey.",
        "expected_source": {
            "document_id": document_id,
            "document_title": "Nature",
            "text": "when it rains.",
            "start_offset": 41,
            "end_offset": 55,
        },
    }


def test_an_edit_keeps_the_fields_it_does_not_mention(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Nature", "The sky is blue.")
    [case] = _propose(api, collection_id)

    response = api.patch(
        f"/collections/{collection_id}/eval-cases/{case['id']}",
        json={"question": "What colour is the sky?"},
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["question"], body["expected_answer"], body["expected_source"]) == (
        "What colour is the sky?",
        case["expected_answer"],
        case["expected_source"],
    )


@pytest.mark.parametrize(
    ("start_offset", "end_offset"),
    [(10, 4), (0, 999), (16, 18)],
    ids=["reversed", "past-end", "blank"],
)
def test_refuses_an_expected_source_outside_the_document(
    api: httpx.Client,
    collection_id: int,
    ingest: Callable[[str, str], int],
    start_offset: int,
    end_offset: int,
) -> None:
    document_id = ingest("Nature", "The sky is blue.\n\nGrass is green.")
    case = _propose(api, collection_id)[0]

    response = api.patch(
        f"/collections/{collection_id}/eval-cases/{case['id']}",
        json={
            "expected_source": {
                "document_id": document_id,
                "start_offset": start_offset,
                "end_offset": end_offset,
            }
        },
    )

    assert response.status_code == 422
    assert _questions(api, collection_id, "proposed")[0] == case["question"]


def test_refuses_an_expected_source_from_another_collection(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Nature", "The sky is blue.")
    [case] = _propose(api, collection_id)
    other = api.post("/collections", json={"name": f"collection-{uuid.uuid4()}"}).json()["id"]
    elsewhere = api.post(
        f"/collections/{other}/documents", json={"title": "Secret", "content": "Hidden text."}
    ).json()["id"]

    response = api.patch(
        f"/collections/{collection_id}/eval-cases/{case['id']}",
        json={"expected_source": {"document_id": elsewhere, "start_offset": 0, "end_offset": 6}},
    )

    assert response.status_code == 422


@pytest.mark.parametrize(("role", "status_code"), [(None, 404), ("reader", 403), ("editor", 200)])
def test_only_editors_review_a_collections_cases(
    api: httpx.Client,
    user: httpx.Client,
    user_id: int,
    collection_id: int,
    ingest: Callable[[str, str], int],
    role: Optional[str],
    status_code: int,
) -> None:
    ingest("Nature", "The sky is blue.")
    [case] = _propose(api, collection_id)
    if role:
        api.put(
            f"/collections/{collection_id}/grants/{user_id}", json={"role": role}
        ).raise_for_status()
    path = f"/collections/{collection_id}/eval-cases"

    responses = [
        user.post(f"{path}/proposals", json={}),
        user.get(path),
        user.patch(f"{path}/{case['id']}", json={"question": "Is the sky blue?"}),
        user.post(f"{path}/{case['id']}/approve"),
        user.post(f"{path}/{case['id']}/reject"),
    ]

    assert [r.status_code for r in responses] == [201 if status_code == 200 else status_code] + [
        status_code
    ] * 4


def test_a_case_is_not_reachable_through_another_collection(
    api: httpx.Client, collection_id: int, ingest: Callable[[str, str], int]
) -> None:
    ingest("Nature", "The sky is blue.")
    [case] = _propose(api, collection_id)
    other = api.post("/collections", json={"name": f"collection-{uuid.uuid4()}"}).json()["id"]

    responses = [
        api.patch(f"/collections/{other}/eval-cases/{case['id']}", json={"question": "Why?"}),
        api.post(f"/collections/{other}/eval-cases/{case['id']}/approve"),
    ]

    assert [r.status_code for r in responses] == [404, 404]
    assert _questions(api, collection_id, "proposed") == [case["question"]]


def test_reports_the_size_and_composition_of_the_eval_set_the_user_reviews(
    api: httpx.Client, user: httpx.Client, user_id: int
) -> None:
    def collection(name: str, role: str, documents: dict[str, str]) -> tuple[int, list[int]]:
        created = api.post("/collections", json={"name": name}).json()
        api.put(f"/collections/{created['id']}/grants/{user_id}", json={"role": role})
        ids = [
            api.post(
                f"/collections/{created['id']}/documents", json={"title": t, "content": c}
            ).json()["id"]
            for t, c in documents.items()
        ]
        return created["id"], ids

    weather_name, roads_name = f"weather-{uuid.uuid4()}", f"roads-{uuid.uuid4()}"
    weather, [rain_id, _] = collection(
        weather_name, "editor", {"Rain": "Rain is wet. Rain is cold.", "Snow": "Snow is white."}
    )
    roads, [roads_id] = collection(
        roads_name, "editor", {"Roads": "Roads are grey. Roads are long."}
    )
    secret, _ = collection(f"secret-{uuid.uuid4()}", "reader", {"Secret": "The code is red."})
    rain_wet, snow_white, rain_cold = _propose(api, weather)
    roads_grey, _ = _propose(api, roads)
    [code_red] = _propose(api, secret)
    for cid, case in [
        (weather, rain_wet),
        (weather, rain_cold),
        (weather, snow_white),
        (roads, roads_grey),
        (secret, code_red),
    ]:
        api.post(f"/collections/{cid}/eval-cases/{case['id']}/approve").raise_for_status()
    api.post(f"/collections/{weather}/eval-cases/{snow_white['id']}/reject").raise_for_status()
    api.patch(
        f"/collections/{weather}/eval-cases/{rain_cold['id']}", json={"question": "Is rain cold?"}
    ).raise_for_status()

    response = user.get("/eval-set")

    assert response.status_code == 200
    assert response.json() == {
        "size": 3,
        "awaiting_review": 1,
        "edited": 1,
        "by_origin": {"generated": 3},
        "by_collection": [
            {"collection_id": weather, "collection_name": weather_name, "cases": 2},
            {"collection_id": roads, "collection_name": roads_name, "cases": 1},
        ],
        "by_document": [
            {
                "collection_id": weather,
                "document_id": rain_id,
                "document_title": "Rain",
                "cases": 2,
            },
            {
                "collection_id": roads,
                "document_id": roads_id,
                "document_title": "Roads",
                "cases": 1,
            },
        ],
    }
