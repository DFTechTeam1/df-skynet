from apps.secret import DB_SYNC_URL
from factory.alchemy import SQLAlchemyModelFactory
from services.mysql import make_sync_session
from factory.declarations import LazyFunction
from services.mysql.model.df_engine_bubble_compacts import DfEngineBubbleCompacts
from uuid import uuid4


class DfEngineBubbleCompactsFactory(SQLAlchemyModelFactory):
    class Meta:  # type: ignore
        model = DfEngineBubbleCompacts
        sqlalchemy_session = make_sync_session(DB_SYNC_URL)
        sqlalchemy_session_persistence = "commit"

    id = None
    uid = LazyFunction(lambda: str(uuid4()))
    session_id = None
    role = "system"
    latest_row_id = None
    apikeyable_id = None
    apikeyable_type = None
    model_id = None
    prompt_tokens = 0
    estimated_completion_token = 0
    actual_completion_token = 0
    accuracy_completion_token = 0
    cost = 0
    estimated_full_history_cost = 0
    exchange_rate = 0
