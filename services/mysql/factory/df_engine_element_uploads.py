from apps.secret import DB_SYNC_URL
from factory.alchemy import SQLAlchemyModelFactory
from services.mysql import make_sync_session
from factory.declarations import LazyFunction
from services.mysql.model.df_engine_element_uploads import DfEngineElementUploads
from utils import local_time
from uuid import uuid4


class DfEngineElementUploadsFactory(SQLAlchemyModelFactory):
    class Meta:  # type: ignore
        model = DfEngineElementUploads
        sqlalchemy_session = make_sync_session(DB_SYNC_URL)
        sqlalchemy_session_persistence = "commit"

    id = None
    uid = LazyFunction(lambda: str(uuid4()))
    created_at = LazyFunction(local_time)
    updated_at = None
    name = LazyFunction(lambda: f"{uuid4().hex[:8]}.png")
    path = LazyFunction(lambda: f"storage/test/{uuid4().hex[:8]}.png")
    md5 = None
    size = 1024
    element_id = None
    created_by = None
    updated_by = None
