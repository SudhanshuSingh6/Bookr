from typing import Annotated

from fastapi import Query
from pydantic import BaseModel

# Query parameters shared by every paginated endpoint.
PageNo = Annotated[int, Query(ge=1, description="1-based page number")]
PageSize = Annotated[int, Query(ge=1, le=100, description="Items per page (max 100)")]


class Page[T](BaseModel):
    """The one pagination shape used by every list endpoint."""

    items: list[T]
    page: int  # 1-based
    size: int  # items per page requested
    total: int  # items matching the filters, across all pages
