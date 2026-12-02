import asyncio
import urllib.parse
from datetime import datetime
from random import choices
from typing import Optional, List

import firebase_admin
from firebase_admin import credentials, firestore_async, firestore
from google.cloud.firestore_v1.field_path import FieldPath
from google.cloud.firestore_v1.async_transaction import async_transactional

from shared.db.database import Database
from shared.models import ClassModel, DbTeacher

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
    
    async def add_result_comment(self, user: str, book: str, challenge: str, comment: str):
        user_standardised = self._standardise_username(user)
        book_id = self._get_result_doc_id(book, user_standardised)
        document_ref = self.__firestore.collection('results').document(book_id)
        update = {
            'comment': comment,
        }
        await document_ref.set({
            'book': book,
            'user': user_standardised,
            challenge: update,
        }, merge=True)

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
