from typing import Optional
from pydantic import BaseModel, Field
from enums.elements import ElementTypes


class UpdateElementPayload(BaseModel):
    """Every field is optional; only the ones sent are changed."""

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    type: Optional[ElementTypes] = Field(None)
    description: Optional[str] = Field(None, min_length=1, max_length=5000)
