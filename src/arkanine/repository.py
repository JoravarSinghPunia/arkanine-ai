"""Repository layer for database operations."""

import os
from typing import Any, Optional, cast, get_args

import psycopg

from arkanine.accounts import (
    UNKNOWN_USER_HASH,
    hash_password,
    hash_token,
    new_token,
    verify_password,
)
from arkanine.models import (
    Collection,
    Document,
    DocumentSummary,
    EvalCase,
    EvalCaseOrigin,
    EvalCaseStatus,
    EvalSetComposition,
    Role,
    User,
)
from arkanine.passages import Passage

# A passage's (start offset, end offset, embedding).
Span = tuple[int, int, list[float]]


class DuplicateCollectionName(Exception):
    """A Collection with this name already exists."""


def _execute_query(sql: str, params: tuple[object, ...], fetch_one: bool = False) -> Any:
    """Execute a query and commit, returning one or all rows."""
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            result = cur.fetchone() if fetch_one else cur.fetchall()
            conn.commit()
    return result


def _collection(row: tuple[Any, ...]) -> Collection:
    return Collection(id=row[0], name=row[1])


def _document(row: tuple[Any, ...]) -> Document:
    return Document(id=row[0], collection_id=row[1], title=row[2], content=row[3])


class CollectionRepository:
    """Repository for Collection operations."""

    @staticmethod
    def create(name: str) -> Collection:
        """Create a new collection."""
        try:
            row = _execute_query(
                "INSERT INTO collections (name) VALUES (%s) RETURNING id, name",
                (name,),
                fetch_one=True,
            )
        except psycopg.errors.UniqueViolation as error:
            raise DuplicateCollectionName(name) from error
        if not row:
            raise RuntimeError("Failed to create collection")
        return _collection(row)

    @staticmethod
    def get_by_id(collection_id: int) -> Optional[Collection]:
        """Get a collection by ID."""
        row = _execute_query(
            "SELECT id, name FROM collections WHERE id = %s",
            (collection_id,),
            fetch_one=True,
        )
        if not row:
            return None
        return _collection(row)

    @staticmethod
    def list_all() -> list[Collection]:
        rows = _execute_query("SELECT id, name FROM collections ORDER BY id", ())
        return [_collection(row) for row in rows]


class DocumentRepository:
    """Repository for Document operations."""

    @staticmethod
    def create(
        collection_id: int, title: str, content: str, embedding_model: str, passages: list[Span]
    ) -> Document:
        """Create a document together with its embedded passages, or neither."""
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    (
                        "INSERT INTO documents (collection_id, title, content) "
                        "VALUES (%s, %s, %s) "
                        "RETURNING id, collection_id, title, content"
                    ),
                    (collection_id, title, content),
                )
                row = cur.fetchone()
                if not row:
                    raise RuntimeError("Failed to create document")
                _insert_passages(cur, row[0], embedding_model, passages)
            conn.commit()
        return _document(row)

    @staticmethod
    def record_failure(collection_id: int, title: str, error: str) -> None:
        """Keep a rejected upload in the document list, with the reason it was rejected."""
        _execute_query(
            (
                "INSERT INTO documents (collection_id, title, content, status, error) "
                "VALUES (%s, %s, '', 'failed', %s) RETURNING id"
            ),
            (collection_id, title, error),
            fetch_one=True,
        )

    @staticmethod
    def list_by_collection(collection_id: int) -> list[DocumentSummary]:
        """Every document in a collection, including failed uploads, oldest first."""
        rows = _execute_query(
            "SELECT id, title, status, error FROM documents WHERE collection_id = %s ORDER BY id",
            (collection_id,),
        )
        return [_document_summary(row) for row in rows]

    @staticmethod
    def ready_in_collection(collection_id: int) -> list[Document]:
        """The searchable documents in a collection, oldest first."""
        rows = _execute_query(
            (
                "SELECT id, collection_id, title, content FROM documents "
                "WHERE collection_id = %s AND status = 'ready' ORDER BY id"
            ),
            (collection_id,),
        )
        return [_document(row) for row in rows]

    @staticmethod
    def get(collection_id: int, document_id: int) -> Optional[Document]:
        """Get a document by ID, only if it belongs to the given collection."""
        row = _execute_query(
            (
                "SELECT id, collection_id, title, content FROM documents "
                "WHERE collection_id = %s AND id = %s AND status = 'ready'"
            ),
            (collection_id, document_id),
            fetch_one=True,
        )
        if not row:
            return None
        return _document(row)


def _vector(values: list[float]) -> str:
    return "[" + ",".join(repr(float(value)) for value in values) + "]"


def _insert_passages(
    cur: "psycopg.Cursor[Any]", document_id: int, embedding_model: str, passages: list[Span]
) -> None:
    cur.executemany(
        (
            "INSERT INTO passages "
            "(document_id, embedding_model, start_offset, end_offset, embedding) "
            "VALUES (%s, %s, %s, %s, %s::vector) ON CONFLICT DO NOTHING"
        ),
        [
            (document_id, embedding_model, start, end, _vector(embedding))
            for start, end, embedding in passages
        ],
    )


class PassageRepository:
    """Embedded passages, searched by similarity to a question."""

    @staticmethod
    def unembedded_documents(collection_ids: list[int], embedding_model: str) -> list[Document]:
        """Ready documents in the Collections with no passages for this embedding model.

        These predate the model being configured, so they are embedded before searching.
        """
        rows = _execute_query(
            (
                "SELECT d.id, d.collection_id, d.title, d.content FROM documents d "
                "WHERE d.collection_id = ANY(%s) AND d.status = 'ready' AND NOT EXISTS ("
                "SELECT 1 FROM passages p "
                "WHERE p.document_id = d.id AND p.embedding_model = %s) ORDER BY d.id"
            ),
            (collection_ids, embedding_model),
        )
        return [_document(row) for row in rows]

    @staticmethod
    def add(document_id: int, embedding_model: str, passages: list[Span]) -> None:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                _insert_passages(cur, document_id, embedding_model, passages)
            conn.commit()

    @staticmethod
    def nearest(
        collection_ids: list[int], embedding_model: str, query: list[float], limit: int
    ) -> list[Passage]:
        """The passages in the Collections most similar to the query, most similar first.

        Filtering by Collection happens in the same query as ranking, so passages the
        user cannot access are never candidates.
        """
        rows = _execute_query(
            (
                "SELECT d.id, d.collection_id, d.title, d.content, p.start_offset, p.end_offset "
                "FROM passages p JOIN documents d ON d.id = p.document_id "
                "WHERE d.collection_id = ANY(%s) AND d.status = 'ready' "
                "AND p.embedding_model = %s "
                "ORDER BY p.embedding <=> %s::vector, d.id, p.start_offset LIMIT %s"
            ),
            (collection_ids, embedding_model, _vector(query), limit),
        )
        return [Passage(_document(row), row[4], row[5]) for row in rows]


class DuplicateUsername(Exception):
    """A user with this username already exists."""


def _document_summary(row: tuple[Any, ...]) -> DocumentSummary:
    return DocumentSummary(id=row[0], title=row[1], status=row[2], error=row[3])


def _user(row: tuple[Any, ...]) -> User:
    return User(id=row[0], username=row[1], is_admin=row[2])


class UserRepository:
    """Repository for local accounts and their sessions."""

    @staticmethod
    def create(username: str, password: str) -> User:
        """Create an account that is not an administrator."""
        try:
            row = _execute_query(
                (
                    "INSERT INTO users (username, password_hash) VALUES (%s, %s) "
                    "RETURNING id, username, is_admin"
                ),
                (username, hash_password(password)),
                fetch_one=True,
            )
        except psycopg.errors.UniqueViolation as error:
            raise DuplicateUsername(username) from error
        return _user(row)

    @staticmethod
    def ensure_admin(username: str, password: str) -> None:
        """Create the administrator if no account has this username yet."""
        _execute_query(
            (
                "INSERT INTO users (username, password_hash, is_admin) VALUES (%s, %s, TRUE) "
                "ON CONFLICT (username) DO NOTHING RETURNING id"
            ),
            (username, hash_password(password)),
            fetch_one=True,
        )

    @staticmethod
    def sign_in(username: str, password: str) -> Optional[str]:
        """Return a new session token, or None if the credentials are wrong."""
        row = _execute_query(
            "SELECT id, password_hash FROM users WHERE username = %s", (username,), fetch_one=True
        )
        if not verify_password(password, row[1] if row else UNKNOWN_USER_HASH) or not row:
            return None
        token = new_token()
        _execute_query(
            "INSERT INTO sessions (token_hash, user_id) VALUES (%s, %s) RETURNING user_id",
            (hash_token(token), row[0]),
            fetch_one=True,
        )
        return token

    @staticmethod
    def get_by_id(user_id: int) -> Optional[User]:
        row = _execute_query(
            "SELECT id, username, is_admin FROM users WHERE id = %s", (user_id,), fetch_one=True
        )
        return _user(row) if row else None

    @staticmethod
    def by_token(token: str) -> Optional[User]:
        row = _execute_query(
            (
                "SELECT u.id, u.username, u.is_admin FROM sessions s "
                "JOIN users u ON u.id = s.user_id WHERE s.token_hash = %s"
            ),
            (hash_token(token),),
            fetch_one=True,
        )
        return _user(row) if row else None


class AccessRepository:
    """Per-Collection roles. Administrators implicitly hold every role on every Collection."""

    @staticmethod
    def grant(user_id: int, collection_id: int, role: Role) -> None:
        _execute_query(
            (
                "INSERT INTO collection_grants (user_id, collection_id, role) VALUES (%s, %s, %s) "
                "ON CONFLICT (user_id, collection_id) DO UPDATE SET role = EXCLUDED.role "
                "RETURNING role"
            ),
            (user_id, collection_id, role),
            fetch_one=True,
        )

    @staticmethod
    def revoke(user_id: int, collection_id: int) -> None:
        _execute_query(
            (
                "DELETE FROM collection_grants WHERE user_id = %s AND collection_id = %s "
                "RETURNING role"
            ),
            (user_id, collection_id),
        )

    @staticmethod
    def role(user: User, collection_id: int) -> Optional[Role]:
        """The user's role on an existing Collection, or None if they have no access."""
        if user.is_admin:
            return "editor" if CollectionRepository.get_by_id(collection_id) else None
        row = _execute_query(
            "SELECT role FROM collection_grants WHERE user_id = %s AND collection_id = %s",
            (user.id, collection_id),
            fetch_one=True,
        )
        return cast(Role, row[0]) if row else None

    @staticmethod
    def reviewable_collections(user: User) -> list[Collection]:
        """The Collections whose Eval set cases the user may review: those they edit."""
        if user.is_admin:
            return CollectionRepository.list_all()
        rows = _execute_query(
            (
                "SELECT c.id, c.name FROM collections c "
                "JOIN collection_grants g ON g.collection_id = c.id "
                "WHERE g.user_id = %s AND g.role = 'editor' ORDER BY c.id"
            ),
            (user.id,),
        )
        return [_collection(row) for row in rows]

    @staticmethod
    def accessible_collections(user: User) -> list[Collection]:
        if user.is_admin:
            return CollectionRepository.list_all()
        rows = _execute_query(
            (
                "SELECT c.id, c.name FROM collections c "
                "JOIN collection_grants g ON g.collection_id = c.id "
                "WHERE g.user_id = %s ORDER BY c.id"
            ),
            (user.id,),
        )
        return [_collection(row) for row in rows]


_EVAL_CASE_COLUMNS = (
    "e.id, e.collection_id, e.status, e.origin, e.edited, e.question, e.expected_answer, "
    "d.id, d.title, substr(d.content, e.start_offset + 1, e.end_offset - e.start_offset), "
    "e.start_offset, e.end_offset"
)
_DOCUMENT_JOIN = "JOIN documents d ON d.id = e.document_id"
_EVAL_CASE_FROM = f"FROM eval_cases e {_DOCUMENT_JOIN}"


def _eval_case_after(change: str) -> str:
    """Run a change to eval_cases that returns its rows as `e`, then select them as cases."""
    return f"WITH e AS ({change} RETURNING *) SELECT {_EVAL_CASE_COLUMNS} FROM e {_DOCUMENT_JOIN}"


class PassageAlreadyProposed(Exception):
    """A case has already been proposed from this passage."""


def _eval_case(row: tuple[Any, ...]) -> EvalCase:
    return EvalCase(*row)


class EvalCaseRepository:
    """Eval set cases, proposed, approved or rejected, per Collection."""

    @staticmethod
    def proposed_passages(collection_id: int) -> set[tuple[int, int, int]]:
        """The (document id, start, end) of every passage a case in the Collection came from."""
        rows = _execute_query(
            (
                "SELECT proposed_from_document_id, proposed_from_start_offset, "
                "proposed_from_end_offset FROM eval_cases WHERE collection_id = %s"
            ),
            (collection_id,),
        )
        return {(row[0], row[1], row[2]) for row in rows}

    @staticmethod
    def create(
        collection_id: int,
        origin: EvalCaseOrigin,
        question: str,
        expected_answer: str,
        source: tuple[int, int, int],
    ) -> EvalCase:
        """Store a case awaiting review, proposed from the passage that is its source."""
        try:
            row = _execute_query(
                _eval_case_after(
                    "INSERT INTO eval_cases (collection_id, document_id, start_offset, "
                    "end_offset, proposed_from_document_id, proposed_from_start_offset, "
                    "proposed_from_end_offset, question, expected_answer, origin) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                ),
                (collection_id, *source, *source, question, expected_answer, origin),
                fetch_one=True,
            )
        except psycopg.errors.UniqueViolation as error:
            raise PassageAlreadyProposed from error
        return _eval_case(row)

    @staticmethod
    def in_collection(collection_id: int, status: Optional[EvalCaseStatus]) -> list[EvalCase]:
        """A Collection's cases, optionally only those with one status, oldest first."""
        rows = _execute_query(
            (
                f"SELECT {_EVAL_CASE_COLUMNS} {_EVAL_CASE_FROM} "
                "WHERE e.collection_id = %s AND (%s::text IS NULL OR e.status = %s) "
                "ORDER BY e.id"
            ),
            (collection_id, status, status),
        )
        return [_eval_case(row) for row in rows]

    @staticmethod
    def set_status(collection_id: int, case_id: int, status: EvalCaseStatus) -> Optional[EvalCase]:
        """Approve or reject a case, only if it belongs to the Collection."""
        row = _execute_query(
            _eval_case_after(
                "UPDATE eval_cases SET status = %s WHERE collection_id = %s AND id = %s"
            ),
            (status, collection_id, case_id),
            fetch_one=True,
        )
        return _eval_case(row) if row else None

    @staticmethod
    def edit(
        collection_id: int,
        case_id: int,
        question: Optional[str],
        expected_answer: Optional[str],
        source: Optional[tuple[int, int, int]],
    ) -> Optional[EvalCase]:
        """Change the given parts of a case, marking it edited, if it is in the Collection."""
        document_id, start_offset, end_offset = source or (None, None, None)
        row = _execute_query(
            _eval_case_after(
                "UPDATE eval_cases SET edited = TRUE, "
                "question = COALESCE(%s, question), "
                "expected_answer = COALESCE(%s, expected_answer), "
                "document_id = COALESCE(%s, document_id), "
                "start_offset = COALESCE(%s, start_offset), "
                "end_offset = COALESCE(%s, end_offset) "
                "WHERE collection_id = %s AND id = %s"
            ),
            (
                question,
                expected_answer,
                document_id,
                start_offset,
                end_offset,
                collection_id,
                case_id,
            ),
            fetch_one=True,
        )
        return _eval_case(row) if row else None

    @staticmethod
    def composition(collection_ids: list[int]) -> EvalSetComposition:
        """Count the approved cases in the Collections, and the cases awaiting review."""
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    (
                        "SELECT count(*) FILTER (WHERE status = 'approved'), "
                        "count(*) FILTER (WHERE status = 'proposed'), "
                        "count(*) FILTER (WHERE status = 'approved' AND edited) "
                        "FROM eval_cases WHERE collection_id = ANY(%s)"
                    ),
                    (collection_ids,),
                )
                size, awaiting_review, edited = cur.fetchone() or (0, 0, 0)
                cur.execute(
                    (
                        "SELECT origin, count(*) FROM eval_cases "
                        "WHERE collection_id = ANY(%s) AND status = 'approved' GROUP BY origin"
                    ),
                    (collection_ids,),
                )
                by_origin = dict.fromkeys(get_args(EvalCaseOrigin), 0)
                by_origin.update(cast(list[tuple[EvalCaseOrigin, int]], cur.fetchall()))
                cur.execute(
                    (
                        "SELECT c.id, c.name, count(*) FROM eval_cases e "
                        "JOIN collections c ON c.id = e.collection_id "
                        "WHERE e.collection_id = ANY(%s) AND e.status = 'approved' "
                        "GROUP BY c.id ORDER BY c.id"
                    ),
                    (collection_ids,),
                )
                by_collection = cur.fetchall()
                cur.execute(
                    (
                        "SELECT d.collection_id, d.id, d.title, count(*) FROM eval_cases e "
                        "JOIN documents d ON d.id = e.document_id "
                        "WHERE e.collection_id = ANY(%s) AND e.status = 'approved' "
                        "GROUP BY d.id ORDER BY d.collection_id, d.id"
                    ),
                    (collection_ids,),
                )
                by_document = cur.fetchall()
        return EvalSetComposition(
            size=size,
            awaiting_review=awaiting_review,
            edited=edited,
            by_origin=by_origin,
            by_collection=by_collection,
            by_document=by_document,
        )
