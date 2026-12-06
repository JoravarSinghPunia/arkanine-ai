"""Domain models for Collections and Documents."""

from dataclasses import dataclass
from typing import Literal, Optional

# What a user may do in one Collection; an editor can do everything a reader can.
Role = Literal["reader", "editor"]

# Ingestion is synchronous, so a document is either searchable or was rejected.
DocumentStatus = Literal["ready", "failed"]

# Only approved cases are in the Eval set; proposed cases await a reviewer.
EvalCaseStatus = Literal["proposed", "approved", "rejected"]

# Where a case came from; a reviewer may have edited it since.
EvalCaseOrigin = Literal["generated"]


@dataclass
class Collection:
    """A named set of documents."""

    id: int
    name: str


@dataclass
class Document:
    """A document ingested into a collection."""

    id: int
    collection_id: int
    title: str
    content: str


@dataclass
class DocumentSummary:
    """A document's place in a Collection's document list."""

    id: int
    title: str
    status: DocumentStatus
    error: Optional[str]


@dataclass
class User:
    """A local account. Administrators can access every Collection."""

    id: int
    username: str
    is_admin: bool


@dataclass
class EvalCase:
    """A question with its expected answer and the document span expected as its source."""

    id: int
    collection_id: int
    status: EvalCaseStatus
    origin: EvalCaseOrigin
    edited: bool
    question: str
    expected_answer: str
    document_id: int
    document_title: str
    source_text: str
    start_offset: int
    end_offset: int


@dataclass
class EvalSetComposition:
    """How many approved cases come from where, across some Collections."""

    size: int
    awaiting_review: int
    edited: int
    by_origin: dict[EvalCaseOrigin, int]
    # (collection id, collection name, cases), in Collection order.
    by_collection: list[tuple[int, str, int]]
    # (collection id, document id, document title, cases), in document order.
    by_document: list[tuple[int, int, str, int]]
