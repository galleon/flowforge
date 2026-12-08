"""Demo REST API (plain FastAPI, not the Flowforge SDK) to import through its OpenAPI document.

Register its operations with Services → Import OpenAPI, URL http://bookshelf:8000/openapi.json.
Adding a book needs the API key (default "shelf-key-42", env BOOKSHELF_API_KEY): set it on an
instance (config field api_key).
"""
import os
import secrets
from html import escape

from fastapi import FastAPI, HTTPException, Query, Security
from fastapi.responses import Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

app = FastAPI(title="Bookshelf", version="1.0.0", description="A tiny catalogue of books.",
              servers=[{"url": "/"}])
API_KEY = os.environ.get("BOOKSHELF_API_KEY", "shelf-key-42")
key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


class NewBook(BaseModel):
    title: str = Field(min_length=1, description="Book title")
    author: str = Field(min_length=1)
    year: int | None = Field(None, ge=0, le=3000)
    tags: list[str] = Field(default_factory=list)


class Book(NewBook):
    id: int


BOOKS: dict[int, Book] = {
    1: Book(id=1, title="The Left Hand of Darkness", author="Ursula K. Le Guin", year=1969, tags=["sf"]),
    2: Book(id=2, title="A Wizard of Earthsea", author="Ursula K. Le Guin", year=1968, tags=["fantasy"]),
    3: Book(id=3, title="Kindred", author="Octavia E. Butler", year=1979, tags=["sf"]),
}


@app.get("/books", operation_id="listBooks", summary="List books", tags=["books"])
def list_books(author: str | None = Query(None, description="Only books whose author contains this"),
               limit: int = Query(20, ge=1, le=100)) -> list[Book]:
    found = [b for b in BOOKS.values() if not author or author.lower() in b.author.lower()]
    return found[:limit]


@app.get("/books/{book_id}", operation_id="getBook", summary="Get a book", tags=["books"],
         responses={404: {"description": "No such book"}})
def get_book(book_id: int) -> Book:
    if book_id not in BOOKS:
        raise HTTPException(404, f"no book {book_id}")
    return BOOKS[book_id]


@app.post("/books", operation_id="addBook", summary="Add a book", status_code=201, tags=["books"])
def add_book(book: NewBook, key: str | None = Security(key_header)) -> Book:
    if not key or not secrets.compare_digest(key, API_KEY):
        raise HTTPException(401, "invalid or missing API key")
    b = Book(id=max(BOOKS, default=0) + 1, **book.model_dump())
    BOOKS[b.id] = b
    return b


@app.get("/books/{book_id}/cover", operation_id="getCover", summary="Book cover (SVG)", tags=["books"],
         response_class=Response, responses={200: {"content": {"image/svg+xml": {}}, "description": "The cover"}})
def cover(book_id: int) -> Response:
    b = get_book(book_id)
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="300"><rect width="200" height="300" fill="#0d8f86"/>'
           f'<text x="100" y="140" fill="white" font-size="14" text-anchor="middle">{escape(b.title[:28])}</text>'
           f'<text x="100" y="170" fill="white" font-size="11" text-anchor="middle">{escape(b.author)}</text></svg>')
    return Response(svg, media_type="image/svg+xml",
                    headers={"Content-Disposition": f'inline; filename="cover-{b.id}.svg"'})


@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"status": "ok"}
