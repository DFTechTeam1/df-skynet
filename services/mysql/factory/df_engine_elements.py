from apps.secret import DB_SYNC_URL
from factory.alchemy import SQLAlchemyModelFactory
from services.mysql import make_sync_session
from factory.declarations import LazyFunction
from enums.elements import ElementTypes
from services.mysql.model.df_engine_elements import DfEngineElements
from utils import local_time
from uuid import uuid4


class DfEngineElementsFactory(SQLAlchemyModelFactory):
    class Meta:  # type: ignore
        model = DfEngineElements
        sqlalchemy_session = make_sync_session(DB_SYNC_URL)
        sqlalchemy_session_persistence = "commit"

    id = None
    uid = LazyFunction(lambda: str(uuid4()))
    created_at = LazyFunction(local_time)
    updated_at = None
    type = ElementTypes.object
    name = LazyFunction(lambda: f"Element {uuid4().hex[:8]}")
    description = None
    task_id = None
    song_id = None
    project_id = None
    created_by = None
    updated_by = None
