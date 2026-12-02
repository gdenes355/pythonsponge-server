import asyncio
import urllib.parse
from datetime import datetime, timezone
from random import choices
from typing import Optional, List

import firebase_admin
from firebase_admin import credentials, firestore_async, firestore
from google.cloud.firestore_v1.field_path import FieldPath
from google.cloud.firestore_v1.async_transaction import async_transactional

from shared.db.database import Database
from shared.models import (MARKED_CODE_MAX_LENGTH, MARKING_LOG_FIRST_KEPT, MARKING_LOG_LATEST_KEPT, ClassModel,
                           DbTeacher, MarkingVersion)

# Firestore 'in' / 'not-in' queries support at most 30 comparison values.
_FIRESTORE_IN_LIMIT = 30


class FirestoreDatabase(Database):

    def __init__(self):
        super().__init__()
        cred = credentials.ApplicationDefault()
        firebase_admin.initialize_app(cred)
        self.__firestore = firestore_async.client()

        self.__user_books_cache = {}  # local cache of user to book. Rarely changes anyway

    async def save_result(self, book: str, user: str, challenge_id: str, outcome: bool, code: str):
        user_standardised = self._standardise_username(user)
        document_id = self._get_result_doc_id(book, user_standardised)
        document_ref = self.__firestore.collection('results').document(document_id)
        update = self._compute_result_update(outcome, code)
        await document_ref.set({
            'book': book,
            'user': user_standardised,
            challenge_id: update
        }, merge=True)

    async def get_results_for_user(self, book: str, user: str):
        book_id = self._get_result_doc_id(book, self._standardise_username(user)) 
        doc = await self.__firestore.collection('results').document(book_id).get()
        return doc._data
    
    async def get_results_for_users(self, book: str, users: List[str]):
        user_names_standardised = [self._standardise_username(user) for user in users]
        book_ids = [self._get_result_doc_id(book, username) for username in user_names_standardised]
        if not book_ids:
            return []

        async def fetch_chunk(ids: List[str]):
            docs = self.__firestore.collection('results')\
                .where(FieldPath.document_id(), 'in', ids).stream()
            return [doc._data async for doc in docs]

        chunks = [
            book_ids[i:i + _FIRESTORE_IN_LIMIT]
            for i in range(0, len(book_ids), _FIRESTORE_IN_LIMIT)
        ]
        chunk_results = await asyncio.gather(*[fetch_chunk(chunk) for chunk in chunks])
        data = [doc for chunk in chunk_results for doc in chunk]
        usernames_with_res = set([d['user'] for d in data])
        for username in user_names_standardised:
            if username not in usernames_with_res:
                data.append({'user': username, 'book': book})
        names = [self.get_user_name_from_local_cache(d['user']) for d in data]
        if not all(names):
            await self.refresh_user_name_cache()
        for d in data:
            name = self.get_user_name_from_local_cache(d['user'])
            d['name'] = name if name else d['user']
        return data
    
    async def mark_result(self, user: str, book: str, challenge: str, comment: str, marks: int, marked_by: str,
                          code: Optional[str] = None, code_date: Optional[datetime] = None) -> MarkingVersion:
        user_standardised = self._standardise_username(user)
        results_ref = self.__firestore.collection('results').document(self._get_result_doc_id(book, user_standardised))
        markings_ref = self.__firestore.collection('markings').document(self._get_marking_doc_id(user_standardised, challenge))
        # one timestamp for both writes (server timestamps are not allowed inside arrays)
        marked_date = datetime.now(timezone.utc)

        @async_transactional
        async def tx_fn(tx):
            # reads first (Firestore transactions require all reads before writes)
            markings = (await markings_ref.get(transaction=tx)).to_dict() or {}
            version_code, version_code_date = code, code_date
            if version_code is None or version_code_date is None:
                # fall back to the submission stored in the results (one extra read)
                results = (await results_ref.get(transaction=tx)).to_dict() or {}
                version_code, version_code_date = _pick_marked_submission(results.get(challenge, {}), code, code_date)

            version = MarkingVersion(
                marks=marks, comment=comment,
                code=version_code[:MARKED_CODE_MAX_LENGTH] if version_code is not None else None,
                code_date=version_code_date, marked_date=marked_date, marked_by=marked_by.lower(),
            )
            versions = markings.get('versions', []) + [{
                'marks': version.marks, 'comment': version.comment, 'code': version.code,
                'code-date': version.code_date, 'marked-date': version.marked_date, 'marked-by': version.marked_by,
            }]
            tx.set(markings_ref, {
                'user': user_standardised,
                'challenge': challenge,
                'versions': _trim_marking_log(versions),
            })
            tx.set(results_ref, {
                'book': book,
                'user': user_standardised,
                challenge: {
                    'comment': comment,
                    'marks': marks,
                    'marked-by': version.marked_by,
                    'marked-date': marked_date,
                },
            }, merge=True)
            return version

        return await tx_fn(self.__firestore.transaction())

    async def get_markings(self, user: str, challenge: str) -> List[MarkingVersion]:
        doc_id = self._get_marking_doc_id(self._standardise_username(user), challenge)
        data = (await self.__firestore.collection('markings').document(doc_id).get()).to_dict() or {}
        return [
            MarkingVersion(marks=v.get('marks', 1), comment=v.get('comment', ''), code=v.get('code'),
                           code_date=v.get('code-date'), marked_date=v['marked-date'], marked_by=v.get('marked-by', ''))
            for v in data.get('versions', [])
        ]

    async def record_ai_help_with_challenge(self, user: str, book: str, challenge: str):
        user_standardised = self._standardise_username(user)
        book_id = self._get_result_doc_id(book, user_standardised)
        document_ref = self.__firestore.collection('results').document(book_id)
        update = {
            'ai_help': True,
        }
        await document_ref.set({
            'book': book,
            'user': user_standardised,
            challenge: update,
        }, merge=True)

    
    async def get_student_books(self, user: str):
        user_standardised = self._standardise_username(user)
        now = datetime.now()

        cache_line = self.__user_books_cache.get(user_standardised, None)
        if cache_line and (now - cache_line[0]).total_seconds() < 60:
            return cache_line[1]  # use cache if no more than 1 minute old

        books = set()
        classes = self.__firestore.collection('classes') \
            .where('active', '==', True) \
            .where('students', 'array_contains', user_standardised).stream()
        async for klass in classes:
            books.update(klass._data['books'])
        cache_line = (now, list(books))
        self.__user_books_cache[user_standardised] = cache_line
        return cache_line[1]
    
    async def meet_user(self, user: str, name: str):
        await super().meet_user(user, name)
        user_standardised = self._standardise_username(user)
        document_ref = self.__firestore.collection('users').document('all')
        await document_ref.set({user_standardised: name}, merge=True)

    async def delete_user_names(self):
        doc = self.__firestore.collection('users').document('all')
        await doc.delete()
        await super().delete_user_names()


    async def refresh_user_name_cache(self):
        # fetch first, then swap: never expose an empty cache to concurrent requests while reading
        doc = await self.__firestore.collection('users').document('all').get()
        self._user_cache = doc._data if doc._data else {}

    async def get_stored_user_name_count(self) -> int:
        doc = await self.__firestore.collection('users').document('all').get()
        return len(doc._data) if doc._data else 0

    async def get_classes(self, is_active: Optional[bool] = None) -> List[ClassModel]:
        classes = []
        docs = self.__firestore.collection('classes')
        if is_active is not None:
            docs = docs.where('active', '==', is_active)
        async for doc in docs.stream():
            classes.append(doc._data)
            classes[-1]['name'] = doc.id
        return classes
    
    async def get_class(self, class_name: str) -> ClassModel:
        doc = await self.__firestore.collection('classes').document(class_name).get()
        return ClassModel(name=class_name, **doc._data)
    
    async def add_class(self, class_name: str):
        doc = self.__firestore.collection('classes').document(class_name)
        join_code = ''.join(choices('ABCDEFGHJKLMNPQRSTUVWXYZ23456789', k=6))
        await doc.set({'active': True, 'join_code': join_code,
                'books': [], 'students': []})
        
    async def patch_class_active(self, class_name: str, is_active: bool):
        doc = self.__firestore.collection('classes').document(class_name)
        update = {}
        if is_active is not None:
            update['active'] = is_active
        if update:
            await doc.set(update, merge=True)
    
    async def delete_class(self, class_name: str):
        await self.__firestore.collection('classes').document(class_name).delete()

    async def add_students_to_class(self, class_name: str, students: List[str]):
        users_standardised = [self._standardise_username(student) for student in students]
        await self.__firestore.collection('classes').document(class_name) \
                .set({'students': firestore.ArrayUnion(users_standardised)}, merge=True)
        
    async def delete_student_from_class(self, class_name: str, student: str):
        user_standardised = self._standardise_username(student)
        doc = self.__firestore.collection('classes').document(class_name)
        await doc.set({'students': firestore.ArrayRemove([user_standardised])}, merge=True)

    async def add_book_to_class(self, class_name: str, book: str, is_enabled: bool):
        doc = self.__firestore.collection('classes').document(class_name)
        if is_enabled:
            await doc.set({'books': firestore.ArrayUnion([book]), 'disabled_books': firestore.ArrayRemove([book])}, merge=True)
        else:
            await doc.set({'disabled_books': firestore.ArrayUnion([book]), 'books': firestore.ArrayRemove([book])}, merge=True)

    async def upsert_ai_help_use(self, user: str) -> Optional[datetime]:
        user_standardised = self._standardise_username(user)
        
        # set timestamp to now regardless of whether it already exists. Return the old timestamp if it exists.
        doc_ref = self.__firestore.collection('ai_help_uses').document(user_standardised)

        tx = self.__firestore.transaction()

        @async_transactional
        async def tx_fn(tx):
            snap = await doc_ref.get(transaction=tx)
            try:
                old_last_help_at = datetime.fromisoformat(snap.get("last_help_at").isoformat()) if snap.exists else None
            except KeyError:
                old_last_help_at = None
            tx.set(
                doc_ref,
                {
                    "last_help_at": firestore_async.SERVER_TIMESTAMP,
                    "help_count": firestore.Increment(1),
                },
                merge=True,
            )
            return old_last_help_at

        return await tx_fn(tx)

    # All teachers live in one document (one read): teachers/all = {email: {added_by, added_at}}.
    # Writes are read-modify-write transactions on the whole document, so emails (which contain dots)
    # are only ever map keys, never Firestore field paths.

    def _teachers_doc_ref(self):
        return self.__firestore.collection('teachers').document('all')

    async def get_teachers(self) -> List[DbTeacher]:
        data = (await self._teachers_doc_ref().get()).to_dict() or {}
        return [DbTeacher(email=email, added_by=info.get('added_by'), added_at=info.get('added_at'))
                for email, info in data.items()]

    async def add_teacher(self, email: str, added_by: str):
        doc_ref = self._teachers_doc_ref()
        email = email.lower()

        @async_transactional
        async def tx_fn(tx):
            data = (await doc_ref.get(transaction=tx)).to_dict() or {}
            if email in data:
                return
            data[email] = {'added_by': added_by.lower(), 'added_at': firestore.SERVER_TIMESTAMP}
            tx.set(doc_ref, data)

        await tx_fn(self.__firestore.transaction())

    async def remove_teacher(self, email: str) -> bool:
        doc_ref = self._teachers_doc_ref()
        email = email.lower()

        @async_transactional
        async def tx_fn(tx):
            data = (await doc_ref.get(transaction=tx)).to_dict() or {}
            if email not in data:
                return False
            del data[email]
            tx.set(doc_ref, data)
            return True

        return await tx_fn(self.__firestore.transaction())

    def _compute_result_update(self, outcome: bool, code: str):
        if outcome:
            return {
                'correct-code': code,
                'correct': True,
                'correct-date': firestore.SERVER_TIMESTAMP,
                'correct-attempts': firestore.Increment(1),
            }
        else:
            return {
                'wrong-code': code,
                'correct': False,
                'wrong-date': firestore.SERVER_TIMESTAMP,
                'wrong-attempts': firestore.Increment(1),
            }
        
    def _get_result_doc_id(self, book, user):
        return urllib.parse.quote_plus(f'{book}&{user.lower()}')

    def _get_marking_doc_id(self, user, challenge):
        # no book in the id: a moved/renamed book keeps its marking history
        return urllib.parse.quote_plus(f'{user.lower()}&{challenge}')


def _pick_marked_submission(entry: dict, code: Optional[str], code_date: Optional[datetime]):
    """Fill in whichever of code / code_date the client did not send, from a challenge's results entry.

    Without code: the latest submission (correct or wrong, whichever is newer).
    Without code_date: the date of the stored submission with the same code, else of the latest submission.
    """
    submissions = [(entry.get(f'{kind}-code'), entry.get(f'{kind}-date')) for kind in ('correct', 'wrong')]
    submissions = [(c, d) for c, d in submissions if c is not None]
    latest = max(submissions, key=lambda s: s[1] or datetime.min.replace(tzinfo=timezone.utc), default=(None, None))
    if code is None:
        code = latest[0]
        if code_date is None:
            code_date = latest[1]
    if code_date is None:
        code_date = next((d for c, d in submissions if c == code), latest[1])
    return code, code_date


def _trim_marking_log(versions: list) -> list:
    """Keep the first marking(s) plus the most recent ones."""
    if len(versions) <= MARKING_LOG_FIRST_KEPT + MARKING_LOG_LATEST_KEPT:
        return versions
    return versions[:MARKING_LOG_FIRST_KEPT] + versions[-MARKING_LOG_LATEST_KEPT:]
