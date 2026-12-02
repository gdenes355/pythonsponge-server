"""Teachers (admins) are merged from two sources:

* `TEACHER_LIST` in `.env` -- read-only, written by the install script from the install config.
* the `teachers` collection in the server db -- managed through the admin API.

(`shared/admin_list.py` was removed in v1.0; see the README's upgrade section.)

Each process loads the merged list once at startup (`load_teachers`), so changes made through the API
only take effect after the API and ws servers are restarted.
"""

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Dict, List, Optional

from shared.db.database import Database
from shared.logging import logger
from shared.server_settings import server_settings


class TeacherSource(StrEnum):
    ENV = 'env'
    DB = 'db'


def normalise_email(email: str) -> str:
    return email.strip().lower()


@dataclass
class TeacherRecord:
    sources: List[TeacherSource] = field(default_factory=list)
    added_by: Optional[str] = None  # db teachers only
    added_at: Optional[datetime] = None  # db teachers only


def get_static_teachers() -> Dict[str, TeacherRecord]:
    """Teachers from .env (no db access)."""
    env_list = os.getenv('TEACHER_LIST', '').strip().strip('"\'')
    teachers: Dict[str, TeacherRecord] = {}
    for email in re.split(r'[;,\s]+', env_list):
        email = normalise_email(email)
        if email:
            teachers[email] = TeacherRecord(sources=[TeacherSource.ENV])
    return teachers


async def get_teachers_with_sources(db: Database) -> Dict[str, TeacherRecord]:
    """All teachers, each with every source it appears in. Reads the db, so always current."""
    teachers = get_static_teachers()
    for db_teacher in await db.get_teachers():
        record = teachers.setdefault(normalise_email(db_teacher.email), TeacherRecord())
        record.sources.append(TeacherSource.DB)
        record.added_by = db_teacher.added_by
        record.added_at = db_teacher.added_at
    return teachers


async def load_teachers(db: Database):
    """Load the merged teacher list into server_settings.admin_accounts. Call once at process startup.

    If the db can't be read, the .env teachers still apply, so the server stays manageable.
    """
    try:
        teachers = await get_teachers_with_sources(db)
    except Exception as e:
        logger.error(f'could not load teachers from db, using .env only: {e}')
        teachers = get_static_teachers()
    server_settings.admin_accounts = sorted(teachers)
    logger.info(f'loaded {len(teachers)} teachers')
