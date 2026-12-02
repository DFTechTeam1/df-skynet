from typing import Any, Optional
from pydantic import Field
from enums.elements import ELEMENT_TYPE_ICON_COLOR
from utils.formatter import format_size, format_udin_url
from schemas.format.base import ActionMeta, CreatorUpdaterMeta, FileActionMeta, TimezoneMeta


class ElementAction(ActionMeta):
    can_set_archieve: bool = Field(default=True, exclude=True)
    can_generate: bool = Field(default=True)
    can_upload_image: bool = Field(default=True)

    @classmethod
    def format(cls, is_owner: bool, is_overrider: bool) -> "ElementAction":
        allowed = is_owner or is_overrider
        return cls(
            can_update=allowed,
            can_delete=allowed,
            can_generate=allowed,
            can_upload_image=allowed,
        )


class ElementImageAction(FileActionMeta):
    @classmethod
    def format(cls, is_owner: bool, is_overrider: bool) -> "ElementImageAction":
        allowed = is_owner or is_overrider
        return cls(can_use_as_edit=allowed, can_delete=allowed, can_rename=allowed)


class ElementImage(TimezoneMeta, CreatorUpdaterMeta):
    uid: str = Field(...)
    name: str = Field(...)
    url: str = Field(...)
    size: str = Field(...)
    source: str = Field(default="upload")
    action: ElementImageAction = Field(default_factory=ElementImageAction)
    archieved_at: Optional[str] = Field(default=None, exclude=True)
    favourited_at: Optional[str] = Field(default=None, exclude=True)

    @classmethod
    def from_upload(cls, upload: dict[str, Any], is_creator: bool, is_overrider: bool) -> "ElementImage":
        return cls.format(
            {
                **upload,
                "url": format_udin_url(upload["path"]),
                "size": format_size(upload["size"]),
                "source": "upload",
                "action": ElementImageAction.format(is_creator, is_overrider),
            }
        )


class Element(TimezoneMeta, CreatorUpdaterMeta):
    uid: str = Field(...)
    name: str = Field(...)
    type: str = Field(...)
    description: Optional[str] = Field(default=None)
    icon: str = Field(...)
    color: str = Field(...)
    action: ElementAction = Field(...)
    images: list[ElementImage] = Field(default_factory=list)
    archieved_at: Optional[str] = Field(default=None, exclude=True)
    favourited_at: Optional[str] = Field(default=None, exclude=True)

    @classmethod
    def from_result(cls, result: dict[str, Any], viewer_id: int, is_overrider: bool):
        is_creator = result.get("created_by") == viewer_id
        return cls.format(
            {
                **result,
                **ELEMENT_TYPE_ICON_COLOR[result["type"]],
                "action": ElementAction.format(is_creator, is_overrider),
                "images": [
                    ElementImage.from_upload(upload, is_creator, is_overrider) for upload in result.get("uploads") or []
                ],
            }
        )
