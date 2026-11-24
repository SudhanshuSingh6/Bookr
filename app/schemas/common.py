from pydantic import BaseModel


class Page[T](BaseModel):
    """The one pagination shape used by every list endpoint."""

    items: list[T]
    page: int  # 1-based
    size: int  # items per page requested
    total: int  # items matching the filters, across all pages
