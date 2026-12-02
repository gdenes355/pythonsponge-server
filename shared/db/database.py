from abc import ABC, abstractmethod
from datetime import datetime
from enum import StrEnum
from typing import Dict, List, Optional

from shared.models import ClassModel, DbTeacher, MarkingVersion

class DatabaseType(StrEnum):
    FIRESTORE = 'firestore'


class Database(ABC):
    def __init__(self) -> None:
        self._user_cache = {}

    async def meet_user(self, user: str, name: str):  # should extend in subclass to store in db
        self._user_cache[self._standardise_username(user)] = name

    async def delete_user_names(self):
        self._user_cache = {}    # should extend in subclass to delete in db

    @abstractmethod
    async def refresh_user_name_cache(self):
        pass

    @abstractmethod
    async def get_stored_user_name_count(self) -> int:
        """Number of user name mappings in the db (not the local cache)."""
        pass

    @abstractmethod
    async def save_result(self, book: str, user: str, challenge_id: str, outcome: bool, code: str):
        pass

    @abstractmethod
    async def get_student_books(self, user: str):
        pass

    @abstractmethod
    async def get_classes(self, is_active: Optional[bool]) -> List[ClassModel]:
        pass

    async def get_class(self, class_name: str) -> ClassModel:
        pass

    @abstractmethod
    async def add_class(self, class_name: str):
        pass

    @abstractmethod
    async def patch_class_active(self, class_name: str, is_active: bool):
        pass

    @abstractmethod
    async def delete_class(self, class_name: str):
        pass

    @abstractmethod
    async def add_students_to_class(self, class_name: str, students: List[str]):
        pass

    @abstractmethod
    async def delete_student_from_class(self, class_name: str, student: str):
        pass

    @abstractmethod
    async def add_book_to_class(self, class_name: str, book: str, is_enabled: bool):
        pass

    @abstractmethod
    async def get_results_for_user(self, book: str, user: str):
        pass

    @abstractmethod
    async def get_results_for_users(self, book: str, users: List[str]):
        pass

    @abstractmethod
    async def upsert_ai_help_use(self, user: str) -> Optional[datetime]:
        pass

    @abstractmethod
    async def mark_result(self, user: str, book: str, challenge: str, comment: str, marks: int, marked_by: str,
                          code: Optional[str] = None, code_date: Optional[datetime] = None) -> MarkingVersion:
        """Save a teacher's marking.

        Writes comment, marks, marked-by and marked-date into the challenge's results, and appends a copy
        (including the marked code) to the student's marking audit log for the challenge, which keeps the
        first marking plus the most recent ones. If `code` or `code_date` is not given, they are taken from
        the latest submission in the results. Returns the logged version.
        """
        pass

    @abstractmethod
    async def get_markings(self, user: str, challenge: str) -> List[MarkingVersion]:
        """The marking audit log of a student for a challenge, oldest first."""
        pass

    @abstractmethod
    async def record_ai_help_with_challenge(self, user: str, book: str, challenge: str):
        pass

    @abstractmethod
    async def get_teachers(self) -> List[DbTeacher]:
        """Teachers added through the API (emails lower case)."""
        pass

    @abstractmethod
    async def add_teacher(self, email: str, added_by: str):
        """Adding an existing teacher is a no-op (keeps the original added_by/added_at)."""
        pass

    @abstractmethod
    async def remove_teacher(self, email: str) -> bool:
        """Returns False if the teacher was not in the db."""
        pass

    def _standardise_username(self, user: str):
        return user.split('@')[0].lower()

    def get_user_name_from_local_cache(self, user: str) -> Optional[str]:
        return self._user_cache.get(self._standardise_username(user), None)
    
    def get_user_name_cache_size(self) -> int:
        return len(self._user_cache)


__db_cache: Dict[DatabaseType, Database] = {}
def get_database(t: DatabaseType = DatabaseType.FIRESTORE) -> Database:
    if t in __db_cache:
        return __db_cache[t]
    
    
    if t == DatabaseType.FIRESTORE:
        from shared.db.firestore_database import FirestoreDatabase
        __db_cache[t] = FirestoreDatabase()
    else:
        raise ValueError("Unexpected db type")
    return __db_cache[t]
