from enum import StrEnum, auto


class ElementTypes(StrEnum):
    environment = auto()
    character = auto()
    object = auto()
    style = auto()


ELEMENT_TYPE_ICON_COLOR: dict[str, dict[str, str]] = {
    ElementTypes.environment: {"icon": "mdi-image-filter-hdr", "color": "green"},
    ElementTypes.character: {"icon": "mdi-account", "color": "blue"},
    ElementTypes.object: {"icon": "mdi-cube-outline", "color": "orange"},
    ElementTypes.style: {"icon": "mdi-palette", "color": "purple"},
}
