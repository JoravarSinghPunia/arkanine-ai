import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Optional

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Response, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

from arkanine import evalset, inference
from arkanine.answering import (
    NOT_FOUND_ANSWER,
    NOT_FOUND_ANYWHERE_ANSWER,
    build_messages,
    not_found,
    parse_reply,
)
from arkanine.db import create_schema
from arkanine.extraction import (
    MAX_UPLOAD_BYTES,
    SUPPORTED_EXTENSIONS,
    UnreadableFile,
    UnsupportedFileType,
    check_document_text,
    extract_text,
)
from arkanine.models import (
    Document,
    DocumentStatus,
    EvalCase,
    EvalCaseOrigin,
    EvalCaseStatus,
    Role,
    User,
)
from arkanine.passages import passage_spans
from arkanine.repository import (
    AccessRepository,
    CollectionRepository,
    DocumentRepository,
    DuplicateCollectionName,
    DuplicateUsername,
    EvalCaseRepository,
    PassageAlreadyProposed,
    PassageRepository,
    UserRepository,
)

CHECK_TIMEOUT_SECONDS = 2
PASSAGES_PER_ANSWER = 8
# Passages the model may decline, per case asked for, before a proposal request stops.
PROPOSAL_ATTEMPTS_PER_CASE = 3


class SignInRequest(BaseModel):
    username: str
    password: str


class SessionResponse(BaseModel):
    token: str


class CreateUserRequest(BaseModel):
    """Request to create a local account. Only the configured administrator is an admin."""

    username: str
    password: str


class UserResponse(BaseModel):
    id: int
    username: str


class GrantRequest(BaseModel):
    role: Role


class GrantResponse(BaseModel):
    user_id: int
    collection_id: int
    role: Role


class CreateCollectionRequest(BaseModel):
    """Request to create a collection."""

    name: str


class CollectionResponse(BaseModel):
    """Response with collection details."""

    id: int
    name: str


class IngestDocumentRequest(BaseModel):
    """Request to ingest a document."""

    title: str
    content: str

    @field_validator("title", "content")
    @classmethod
    def _storable(cls, value: str) -> str:
        try:
            return check_document_text(value)
        except UnreadableFile as error:
            raise ValueError(str(error)) from None


class DocumentStatusResponse(BaseModel):
    """A document in a collection's list. `error` says why a failed upload was rejected."""

    id: int
    title: str
    status: DocumentStatus
    error: Optional[str]


class DocumentResponse(BaseModel):
    """Response with document details."""

    id: int
    collection_id: int
    title: str


class DocumentContentResponse(BaseModel):
    """A document with its full content, for opening a citation in context."""

    id: int
    collection_id: int
    title: str
    content: str


class AnswerRequest(BaseModel):
    """Request to answer a question."""

    question: str


class AnswerAcrossCollectionsRequest(BaseModel):
    """Request to answer a question from the user's Collections.

    `collection_ids` narrows the search; by default every accessible Collection is used.
    """

    question: str
    collection_ids: Optional[list[int]] = None


class CitationResponse(BaseModel):
    """A citation in an answer."""

    collection_id: int
    document_id: int
    document_title: str
    text: str
    start_offset: int
    end_offset: int


class AnswerResponse(BaseModel):
    """Response with answer and citations.

    `answered` is false when the documents don't contain an answer.
    """

    answer: str
    answered: bool
    citations: list[CitationResponse]


class ProposeCasesRequest(BaseModel):
    """How many cases to propose from passages no case has been proposed from yet."""

    count: int = Field(default=5, ge=1, le=50)


class ExpectedSourceRequest(BaseModel):
    """A span of a ready document in the case's Collection, as offsets into its content."""

    document_id: int
    start_offset: int = Field(ge=0)
    end_offset: int


class EditEvalCaseRequest(BaseModel):
    """The parts of a case to change; parts left out stay as they are."""

    question: Optional[str] = None
    expected_answer: Optional[str] = None
    expected_source: Optional[ExpectedSourceRequest] = None

    @field_validator("question", "expected_answer")
    @classmethod
    def _not_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value.strip() if value is not None else None


class ExpectedSourceResponse(BaseModel):
    """The document span a case expects an answer to cite."""

    document_id: int
    document_title: str
    text: str
    start_offset: int
    end_offset: int


class EvalCaseResponse(BaseModel):
    """A case for the Eval set; only `approved` cases are in it.

    `edited` says a reviewer changed it after it was proposed.
    """

    id: int
    collection_id: int
    status: EvalCaseStatus
    origin: EvalCaseOrigin
    edited: bool
    question: str
    expected_answer: str
    expected_source: ExpectedSourceResponse


class CollectionCasesResponse(BaseModel):
    collection_id: int
    collection_name: str
    cases: int


class DocumentCasesResponse(BaseModel):
    collection_id: int
    document_id: int
    document_title: str
    cases: int


class EvalSetResponse(BaseModel):
    """The Eval set's size and composition over the Collections the user reviews.

    Everything counts approved cases, except `awaiting_review`, which counts proposed ones.
    `edited` counts cases a reviewer changed after they were proposed.
    """

    size: int
    awaiting_review: int
    edited: int
    by_origin: dict[EvalCaseOrigin, int]
    by_collection: list[CollectionCasesResponse]
    by_document: list[DocumentCasesResponse]


def _check_database() -> str:
    try:
        with psycopg.connect(
            os.environ["DATABASE_URL"], connect_timeout=CHECK_TIMEOUT_SECONDS
        ) as conn:
            conn.execute("SELECT 1")
    except (KeyError, psycopg.Error):
        return "unavailable"
    return "ok"


_bearer = HTTPBearer(auto_error=False)


def current_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(_bearer)],
) -> User:
    """The signed-in user, looked up on every request so revocation is immediate."""
    user = UserRepository.by_token(credentials.credentials) if credentials else None
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Sign in required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def admin_user(user: CurrentUser) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


AdminUser = Annotated[User, Depends(admin_user)]


def _bootstrap_admin() -> None:
    username = os.environ.get("ARKANINE_ADMIN_USERNAME")
    password = os.environ.get("ARKANINE_ADMIN_PASSWORD")
    if username and password:
        UserRepository.ensure_admin(username, password)


def create_app() -> FastAPI:
    app = FastAPI(title="Arkanine")

    @app.on_event("startup")
    def startup() -> None:
        """Initialize database schema on startup."""
        create_schema()
        _bootstrap_admin()

    @app.get("/health")
    def health(response: Response) -> dict[str, object]:
        checks = {
            "database": _check_database(),
            "inference": inference.chat_endpoint().check(),
            "embeddings": inference.embedding_endpoint().check(),
        }
        healthy = all(state == "ok" for state in checks.values())
        if not healthy:
            response.status_code = 503
        return {"status": "ok" if healthy else "degraded", "checks": checks}

    @app.post("/sessions", status_code=201)
    def sign_in(req: SignInRequest) -> SessionResponse:
        """Sign in with a local account and receive a bearer token."""
        token = UserRepository.sign_in(req.username, req.password)
        if not token:
            raise HTTPException(status_code=401, detail="Wrong username or password")
        return SessionResponse(token=token)

    @app.get("/collections")
    def list_collections(user: CurrentUser) -> list[CollectionResponse]:
        """List the Collections the user can access."""
        return [
            CollectionResponse(id=c.id, name=c.name)
            for c in AccessRepository.accessible_collections(user)
        ]

    @app.post("/users", status_code=201)
    def create_user(req: CreateUserRequest, _: AdminUser) -> UserResponse:
        """Create a local account."""
        try:
            created = UserRepository.create(req.username, req.password)
        except DuplicateUsername:
            raise HTTPException(status_code=409, detail="Username already exists") from None
        return UserResponse(id=created.id, username=created.username)

    @app.put("/collections/{collection_id}/grants/{user_id}")
    def grant_access(
        collection_id: int, user_id: int, req: GrantRequest, _: AdminUser
    ) -> GrantResponse:
        """Give a user a role on a Collection, replacing any role they had."""
        _require_collection(collection_id)
        if not UserRepository.get_by_id(user_id):
            raise HTTPException(status_code=404, detail="User not found")
        AccessRepository.grant(user_id, collection_id, req.role)
        return GrantResponse(user_id=user_id, collection_id=collection_id, role=req.role)

    @app.delete("/collections/{collection_id}/grants/{user_id}", status_code=204)
    def revoke_access(collection_id: int, user_id: int, _: AdminUser) -> Response:
        """Remove a user's access to a Collection. Revoking absent access is a no-op."""
        AccessRepository.revoke(user_id, collection_id)
        return Response(status_code=204)

    @app.post("/collections", status_code=201)
    def create_collection(req: CreateCollectionRequest, _: AdminUser) -> CollectionResponse:
        """Create a new collection."""
        try:
            collection = CollectionRepository.create(req.name)
        except DuplicateCollectionName:
            raise HTTPException(status_code=409, detail="Collection name already exists") from None
        return CollectionResponse(id=collection.id, name=collection.name)

    @app.post("/collections/{collection_id}/documents", status_code=201)
    def ingest_document(
        collection_id: int, req: IngestDocumentRequest, user: CurrentUser
    ) -> DocumentResponse:
        """Ingest a document into a collection."""
        _require_role(user, collection_id, "editor")
        return _ingest(collection_id, req.title, req.content)

    @app.post("/collections/{collection_id}/documents/upload", status_code=201)
    def upload_document(
        collection_id: int, file: UploadFile, user: CurrentUser
    ) -> DocumentResponse:
        """Ingest an uploaded file into a collection, titled by its filename."""
        _require_role(user, collection_id, "editor")
        filename = file.filename or "untitled"
        data = file.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            reason = f"larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit"
            DocumentRepository.record_failure(collection_id, filename, reason)
            raise HTTPException(status_code=413, detail=f"{filename}: {reason}")
        try:
            content = extract_text(filename, data)
        except UnsupportedFileType as error:
            reason = f"{error}; supported: " + ", ".join(SUPPORTED_EXTENSIONS)
            DocumentRepository.record_failure(collection_id, filename, reason)
            raise HTTPException(status_code=415, detail=f"{filename}: {reason}") from None
        except UnreadableFile as error:
            DocumentRepository.record_failure(collection_id, filename, str(error))
            raise HTTPException(status_code=422, detail=f"{filename}: {error}") from None

        return _ingest(collection_id, filename, content)

    @app.get("/collections/{collection_id}/documents")
    def list_documents(collection_id: int, user: CurrentUser) -> list[DocumentStatusResponse]:
        """List a collection's documents with their ingestion status, oldest first."""
        _require_role(user, collection_id, "reader")
        return [
            DocumentStatusResponse(id=d.id, title=d.title, status=d.status, error=d.error)
            for d in DocumentRepository.list_by_collection(collection_id)
        ]

    @app.get("/collections/{collection_id}/documents/{document_id}")
    def get_document(
        collection_id: int, document_id: int, user: CurrentUser
    ) -> DocumentContentResponse:
        """Open a document in full, so a citation's offsets can be shown in context."""
        _require_role(user, collection_id, "reader")
        doc = DocumentRepository.get(collection_id, document_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        return DocumentContentResponse(
            id=doc.id, collection_id=doc.collection_id, title=doc.title, content=doc.content
        )

    @app.post("/collections/{collection_id}/answer")
    def answer_question(
        collection_id: int, req: AnswerRequest, user: CurrentUser
    ) -> AnswerResponse:
        """Answer a question using documents in a collection."""
        _require_role(user, collection_id, "reader")
        return _answer([collection_id], req.question, NOT_FOUND_ANSWER)

    @app.post("/collections/{collection_id}/eval-cases/proposals", status_code=201)
    def propose_eval_cases(
        collection_id: int, req: ProposeCasesRequest, user: CurrentUser
    ) -> list[EvalCaseResponse]:
        """Have the local model propose cases from passages not yet proposed from.

        The passage each case is proposed from becomes its expected source. Passages are
        taken from each document in turn, so the cases span the Collection. If the model
        fails partway, the cases already proposed are kept and listed as `proposed`.
        """
        _require_role(user, collection_id, "editor")
        used = EvalCaseRepository.proposed_passages(collection_id)
        sources = [
            source
            for source in _passages_in_turn(DocumentRepository.ready_in_collection(collection_id))
            if (source[0].id, source[1], source[2]) not in used
        ]
        proposed: list[EvalCaseResponse] = []
        for document, start, end in sources[: req.count * PROPOSAL_ATTEMPTS_PER_CASE]:
            if len(proposed) == req.count:
                break
            with _inference_errors("inference"):
                reply = inference.complete(evalset.build_messages(document.content[start:end]))
            case = evalset.parse_reply(reply)
            if not case:
                continue
            try:
                created = EvalCaseRepository.create(
                    collection_id,
                    "generated",
                    case.question,
                    case.expected_answer,
                    (document.id, start, end),
                )
            except PassageAlreadyProposed:
                # A concurrent request proposed from this passage first.
                continue
            proposed.append(_eval_case_response(created))
        return proposed

    @app.get("/collections/{collection_id}/eval-cases")
    def list_eval_cases(
        collection_id: int, user: CurrentUser, status: Optional[EvalCaseStatus] = None
    ) -> list[EvalCaseResponse]:
        """List a Collection's cases, oldest first, optionally only those with one status."""
        _require_role(user, collection_id, "editor")
        cases = EvalCaseRepository.in_collection(collection_id, status)
        return [_eval_case_response(case) for case in cases]

    @app.patch("/collections/{collection_id}/eval-cases/{case_id}")
    def edit_eval_case(
        collection_id: int, case_id: int, req: EditEvalCaseRequest, user: CurrentUser
    ) -> EvalCaseResponse:
        """Change a case's question, expected answer or expected source. Its status stays."""
        _require_role(user, collection_id, "editor")
        source = req.expected_source
        if source:
            _require_source_span(collection_id, source)
        case = EvalCaseRepository.edit(
            collection_id,
            case_id,
            req.question,
            req.expected_answer,
            (source.document_id, source.start_offset, source.end_offset) if source else None,
        )
        if not case:
            raise HTTPException(status_code=404, detail="Eval case not found")
        return _eval_case_response(case)

    @app.post("/collections/{collection_id}/eval-cases/{case_id}/approve")
    def approve_eval_case(collection_id: int, case_id: int, user: CurrentUser) -> EvalCaseResponse:
        """Put a case in the Eval set."""
        return _set_eval_case_status(user, collection_id, case_id, "approved")

    @app.post("/collections/{collection_id}/eval-cases/{case_id}/reject")
    def reject_eval_case(collection_id: int, case_id: int, user: CurrentUser) -> EvalCaseResponse:
        """Keep a case out of the Eval set. Its passage is not proposed again."""
        return _set_eval_case_status(user, collection_id, case_id, "rejected")

    @app.get("/eval-set")
    def eval_set(user: CurrentUser) -> EvalSetResponse:
        """Show how big the Eval set is and where its cases come from."""
        collection_ids = [c.id for c in AccessRepository.reviewable_collections(user)]
        composition = EvalCaseRepository.composition(collection_ids)
        return EvalSetResponse(
            size=composition.size,
            awaiting_review=composition.awaiting_review,
            edited=composition.edited,
            by_origin=composition.by_origin,
            by_collection=[
                CollectionCasesResponse(collection_id=cid, collection_name=name, cases=cases)
                for cid, name, cases in composition.by_collection
            ],
            by_document=[
                DocumentCasesResponse(
                    collection_id=cid, document_id=did, document_title=title, cases=cases
                )
                for cid, did, title, cases in composition.by_document
            ],
        )

    @app.post("/answer")
    def answer_across_collections(
        req: AnswerAcrossCollectionsRequest, user: CurrentUser
    ) -> AnswerResponse:
        """Answer a question from the Collections the user can access.

        Passages are filtered to those Collections before ranking, so nothing the user
        cannot access ever reaches the model or the citations.
        """
        accessible = {c.id for c in AccessRepository.accessible_collections(user)}
        if req.collection_ids is None:
            collection_ids = sorted(accessible)
        elif set(req.collection_ids) <= accessible:
            collection_ids = req.collection_ids
        else:
            raise HTTPException(status_code=404, detail="Collection not found")
        return _answer(collection_ids, req.question, NOT_FOUND_ANYWHERE_ANSWER)

    return app


def _require_role(user: User, collection_id: int, needed: Role) -> None:
    """Refuse unless the user holds `needed` (editor implies reader) on the Collection.

    Without any access the Collection is reported as not found, so its existence isn't
    revealed.
    """
    role = AccessRepository.role(user, collection_id)
    if role is None:
        raise HTTPException(status_code=404, detail="Collection not found")
    if needed == "editor" and role != "editor":
        raise HTTPException(status_code=403, detail="Editor access required")


def _require_collection(collection_id: int) -> None:
    if not CollectionRepository.get_by_id(collection_id):
        raise HTTPException(status_code=404, detail="Collection not found")


@contextmanager
def _inference_errors(kind: str) -> Iterator[None]:
    try:
        yield
    except inference.NotConfigured:
        raise HTTPException(status_code=503, detail=f"No {kind} model is configured") from None
    except inference.InferenceFailed as error:
        raise HTTPException(status_code=502, detail=f"{kind.capitalize()} server failed") from error


def _embedded_spans(content: str) -> list[tuple[int, int, list[float]]]:
    spans = passage_spans(content)
    with _inference_errors("embedding"):
        vectors = inference.embed([content[start:end] for start, end in spans], "document")
    return [(start, end, vector) for (start, end), vector in zip(spans, vectors)]


def _ingest(collection_id: int, title: str, content: str) -> DocumentResponse:
    with _inference_errors("embedding"):
        model = inference.embedding_model()
    doc = DocumentRepository.create(collection_id, title, content, model, _embedded_spans(content))
    return DocumentResponse(id=doc.id, collection_id=doc.collection_id, title=doc.title)


def _require_source_span(collection_id: int, source: ExpectedSourceRequest) -> None:
    document = DocumentRepository.get(collection_id, source.document_id)
    if not document:
        raise HTTPException(status_code=422, detail="Expected source document not found")
    span = document.content[source.start_offset : source.end_offset]
    if source.end_offset > len(document.content) or not span.strip():
        raise HTTPException(
            status_code=422, detail="Expected source must be a non-blank span of the document"
        )


def _set_eval_case_status(
    user: User, collection_id: int, case_id: int, status: EvalCaseStatus
) -> EvalCaseResponse:
    _require_role(user, collection_id, "editor")
    case = EvalCaseRepository.set_status(collection_id, case_id, status)
    if not case:
        raise HTTPException(status_code=404, detail="Eval case not found")
    return _eval_case_response(case)


def _passages_in_turn(documents: list[Document]) -> list[tuple[Document, int, int]]:
    """Every passage, taking the first of each document, then the second, and so on."""
    spans = [passage_spans(document.content) for document in documents]
    return [
        (document, *document_spans[index])
        for index in range(max(map(len, spans), default=0))
        for document, document_spans in zip(documents, spans)
        if index < len(document_spans)
    ]


def _eval_case_response(case: EvalCase) -> EvalCaseResponse:
    return EvalCaseResponse(
        id=case.id,
        collection_id=case.collection_id,
        status=case.status,
        origin=case.origin,
        edited=case.edited,
        question=case.question,
        expected_answer=case.expected_answer,
        expected_source=ExpectedSourceResponse(
            document_id=case.document_id,
            document_title=case.document_title,
            text=case.source_text,
            start_offset=case.start_offset,
            end_offset=case.end_offset,
        ),
    )


def _answer(collection_ids: list[int], question: str, not_found_answer: str) -> AnswerResponse:
    passages = []
    if collection_ids:
        with _inference_errors("embedding"):
            model = inference.embedding_model()
        # Documents ingested before this embedding model was configured.
        for doc in PassageRepository.unembedded_documents(collection_ids, model):
            PassageRepository.add(doc.id, model, _embedded_spans(doc.content))
        with _inference_errors("embedding"):
            [query] = inference.embed([question], "query")
        passages = PassageRepository.nearest(collection_ids, model, query, PASSAGES_PER_ANSWER)
    if not passages:
        result = not_found(not_found_answer)
    else:
        with _inference_errors("inference"):
            reply = inference.complete(build_messages(passages, question))
        result = parse_reply(reply, passages, not_found_answer)

    return AnswerResponse(
        answer=result.answer,
        answered=result.answered,
        citations=[
            CitationResponse(
                collection_id=passage.document.collection_id,
                document_id=passage.document.id,
                document_title=passage.document.title,
                text=passage.text,
                start_offset=passage.start_offset,
                end_offset=passage.end_offset,
            )
            for passage in result.citations
        ],
    )


app = create_app()
