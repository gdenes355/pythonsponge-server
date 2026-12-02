import asyncio
import json
import uuid
import zipfile
import io
import pathlib
import os
import re
import shutil
from collections import deque
from datetime import datetime, timezone
from typing import List, Literal, Optional, Union
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from shared.ai.client_factory import get_llm_client
from shared.ai.clients.llm_client import LlmPriceTier
from shared.ai.prompts import teacher_solution_recommender, teacher_test_recommender
from shared.db import database
from fast_api_server.utils.open_api_utils import since
from shared.server_settings import server_settings
from fast_api_server.auth import get_current_user, is_admin
from fast_api_server.utils.excel_export_utils import write_results_to_xlsx
from shared.maintenance import MaintenanceService
from shared.teachers import TeacherRecord, TeacherSource, get_teachers_with_sources, normalise_email

admin_router = APIRouter(
    prefix='/admin'
)

db: database.Database = database.get_database()


def get_teacher_user(user=Depends(get_current_user)):
    if not user:
        raise HTTPException(status_code=403, detail='you need to be logged in')
    if not is_admin(user):
        raise HTTPException(status_code=403, detail='you need to be an admin')
    return user

@admin_router.get('/token-test/', tags=['Misc'], summary='Test token', openapi_extra=since(0.1))
async def test_role(teacher_user=Depends(get_teacher_user)):
    """Test if the token is a valid admin token"""
    return {
        'res': 'succ',
    }


## --------
## classes
## --------
@admin_router.get('/classes', tags=['Class management'], summary='Retrieve all classes', openapi_extra=since(0.1))
async def get_classes(active: Optional[bool] = None, teacher_user=Depends(get_teacher_user)):
    """Retrieve all classes and their students"""
    return {
        'res': 'succ',
        'data': await db.get_classes(active),
    }

class ClassCreationDto(BaseModel):
    class_name: str = Field(..., alias="class")
    class Config:
        validate_by_name = True
@admin_router.post('/classes', tags=['Class management'], summary='Create class', openapi_extra=since(0.1))
async def add_class(body: ClassCreationDto, teacher_user=Depends(get_teacher_user)):
    """Create a new class. New class defaults to being active with no students or books."""
    await db.add_class(body.class_name)
    return {'res': 'succ'}

class ClassPatchDto(BaseModel):
    active: bool
@admin_router.patch('/classes/{class_name}', tags=['Class management'], summary='Update class', openapi_extra=since(0.1))
async def patch_class(class_name: str, body: ClassPatchDto, teacher_user=Depends(get_teacher_user)):
    """Update a class's active status"""
    await db.patch_class_active(class_name=class_name, is_active=body.active)
    return {'res': 'succ'}

@admin_router.delete('/classes/{class_name}', tags=['Class management'], summary='Delete class', openapi_extra=since(0.1))
async def patch_class(class_name: str, teacher_user=Depends(get_teacher_user)):
    """Delete a class (but keep results and students)"""
    await db.delete_class(class_name=class_name)
    return {'res': 'succ'}

# class-student mapping
class AddStudentDto(BaseModel):
    user: Union[str, List[str]]
@admin_router.post('/classes/{class_name}/students', tags=['Class management'], summary='Add student', openapi_extra=since(0.1))
async def add_student_to_class(class_name: str, body: AddStudentDto, teacher_user=Depends(get_teacher_user)):
    """Add a student or multiple students to a class"""
    students = [body.user] if type(body.user) == str else body.user
    await db.add_students_to_class(class_name=class_name, students=students)
    return {'res': 'succ'}

@admin_router.delete('/classes/{class_name}/students/{student}', tags=['Class management'], summary='Delete student', openapi_extra=since(0.1))
async def remove_student_from_class(class_name: str, student: str, teacher_user=Depends(get_teacher_user)):
    """Remove a student from a class (keep results etc.)"""
    await db.delete_student_from_class(class_name=class_name, student=student)
    return {'res': 'succ'}

# class-book mapping
class AddBookDto(BaseModel):
    book: str
    enabled: bool = True
@admin_router.post('/classes/{class_name}/books', tags=['Class management'], summary='Add book', openapi_extra=since(0.1))
async def add_book_to_class(class_name: str, body: AddBookDto, teacher_user=Depends(get_teacher_user)):
    """Idempontent operation to update the association between class and book, and to set to either enabled or disabled"""
    await db.add_book_to_class(class_name=class_name, book=body.book, is_enabled=body.enabled)
    return {'res': 'succ'}

# results
@admin_router.get('/classes/{class_name}/books/{book:path}/results', tags=['Results management'], summary='Get results', openapi_extra=since(0.1))
async def get_class_results_for_book(class_name: str, book: str, teacher_user=Depends(get_teacher_user)):
    """Retrieve all student progress for a book in a class"""
    klass = await db.get_class(class_name=class_name)
    if not klass:
        raise HTTPException(status_code=404, detail='class not found')
    if not book or book not in klass.books+klass.disabled_books:
        raise HTTPException(status_code=404, detail='book not found in class')
    
    return {
        'res': 'succ', 
        'data': await db.get_results_for_users(book=book, users=klass.students)
    }

class PatchResultDto(BaseModel):
    comment: str = Field("", description='Feedback for the student.')
    marks: int = Field(1, ge=0, description='Marks awarded. Defaults to 1. Server v1.0+.')
    code: Optional[str] = Field(None, description='The code the teacher marked, as shown to them. Stored in the '
                                                  'marking audit log (first 20,000 characters). If omitted, the '
                                                  "student's latest submission is used. Server v1.0+.")
    code_date: Optional[datetime] = Field(None, description='When `code` was submitted. If omitted, taken from the '
                                                            'matching stored submission. Server v1.0+.')


class MarkingVersionInfo(BaseModel):
    marks: int
    comment: str
    code: Optional[str] = Field(description='The marked code. Null if the student had not submitted anything.')
    code_date: Optional[datetime] = Field(description='When the marked code was submitted.')
    marked_date: datetime
    marked_by: str


class MarkResultResponse(BaseModel):
    res: Literal['succ'] = 'succ'
    marking: Optional[MarkingVersionInfo] = Field(None, description='The version added to the marking audit log. '
                                                                    'Server v1.0+.')


class MarkingLogResponse(BaseModel):
    versions: List[MarkingVersionInfo] = Field(
        description='Oldest first. Keeps the first marking plus the 4 most recent ones.')


@admin_router.post('/students/{student}/books/{book:path}/results/{challenge:path}/comment', tags=['Results management'],
                   summary='Mark a result', response_model=MarkResultResponse, openapi_extra=since(0.1))
async def patch_result_with_comment(student: str, book: str, challenge: str, body: PatchResultDto,
                                    teacher_user=Depends(get_teacher_user)) -> MarkResultResponse:
    """Mark a student's result: save the feedback comment and marks.

    The challenge's results get `comment`, `marks`, `marked-by` and `marked-date` (visible to the student).
    A copy of the marking, including the marked code, is added to the student's marking audit log for the
    challenge (see `GET /students/{student}/challenges/{challenge}/markings`), so the marked version is kept
    even if the student resubmits. Costs one read (two if `code`/`code_date` are omitted).
    """
    version = await db.mark_result(user=student, book=book, challenge=challenge, comment=body.comment,
                                   marks=body.marks, marked_by=teacher_user, code=body.code, code_date=body.code_date)
    return MarkResultResponse(marking=MarkingVersionInfo(**version.model_dump()))


@admin_router.get('/students/{student}/challenges/{challenge}/markings', tags=['Results management'],
                  summary='Marking audit log', response_model=MarkingLogResponse, openapi_extra=since(1.0))
async def get_marking_log(student: str, challenge: str, teacher_user=Depends(get_teacher_user)) -> MarkingLogResponse:
    """The marked versions of a student's code for a challenge, with the comment and marks of each marking.

    Use this when there is doubt about what was marked; results views don't load it. Independent of the book,
    so it survives a book being moved. One read.
    """
    versions = await db.get_markings(user=student, challenge=challenge)
    return MarkingLogResponse(versions=[MarkingVersionInfo(**v.model_dump()) for v in versions])

    
## --------
## name cache
## --------
_LOCAL_CACHE_NOTE = (
    'The cache is local to the server process that handles the request. The API runs several worker processes, '
    'each with its own cache, so counts can differ between requests, and Firestore may hold more names than a '
    'given cache. Use `include_db=true` on `GET /cache/name` for the number stored in Firestore.'
)


class NameCacheData(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    cache_size: int = Field(alias='cache-size', description='Names in the local cache of the server process '
                                                            'that handled this request.')
    db_size: Optional[int] = Field(None, alias='db-size', description='Names stored in Firestore. Only included '
                                                                      'with `include_db=true` (server v1.0+).')


class NameCacheResponse(BaseModel):
    res: Literal['succ'] = 'succ'
    data: NameCacheData


@admin_router.get('/cache/name', tags=['Name cache'], summary='Retrieve local cache info', response_model=NameCacheResponse,
                  response_model_exclude_none=True, openapi_extra=since(0.1), description=(
                      'Retrieve the number of user (student and teacher) names in the local name cache.\n\n' + _LOCAL_CACHE_NOTE))
async def get_name_cache_size(
        include_db: bool = Query(False, description='Also count the names stored in Firestore (one extra read). '
                                                    'Server v1.0+.'),
        teacher_user=Depends(get_teacher_user)) -> NameCacheResponse:
    data = NameCacheData(cache_size=db.get_user_name_cache_size())
    if include_db:
        data.db_size = await db.get_stored_user_name_count()
    return NameCacheResponse(data=data)


@admin_router.post('/cache/name', tags=['Name cache'], summary='Refresh local cache', response_model=NameCacheResponse,
                   response_model_exclude_none=True, openapi_extra=since(0.1), description=(
                       'Reload the local name cache from Firestore. Only refreshes the server process that handles '
                       'the request; every process also loads the cache when it starts.\n\n' + _LOCAL_CACHE_NOTE))
async def refresh_cached_names(teacher_user=Depends(get_teacher_user)) -> NameCacheResponse:
    await db.refresh_user_name_cache()
    return NameCacheResponse(data=NameCacheData(cache_size=db.get_user_name_cache_size()))


@admin_router.delete('/cache/name', tags=['Name cache'], summary='Delete all names', response_model=NameCacheResponse,
                     response_model_exclude_none=True, openapi_extra=since(0.1), description=(
                         'Delete all user names from Firestore and clear the local cache. Other server processes keep '
                         'their cached names until they restart.\n\n' + _LOCAL_CACHE_NOTE))
async def delete_cached_names(teacher_user=Depends(get_teacher_user)) -> NameCacheResponse:
    await db.delete_user_names()
    return NameCacheResponse(data=NameCacheData(cache_size=db.get_user_name_cache_size()))


@admin_router.get('/classes/{class_name}/results/export', tags=['Results management'], summary='Export grade book', openapi_extra=since(0.1))
async def export_results(class_name: str, teacher_user=Depends(get_teacher_user)):
    """Export test case progress for all students for all books in a class"""
    klass = await db.get_class(class_name=class_name)
    if not klass:
        raise HTTPException(status_code=404, detail="class not found")
    
    results_buffer = await write_results_to_xlsx(klass=klass)
    results_buffer.seek(0)
    headers = {
        "Content-Disposition": f'attachment; filename="{klass.name}.xlsx"',
    }
    return StreamingResponse(
        results_buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers
    )


## --------
## books
## --------
def _get_node_count_in_book(book: dict) -> int:
    count = 1
    q = deque([book])
    while q:
        node = q.popleft()
        children = node.get('children', [])
        if children:
            q.extend(children)
            count += len(children)
    return count

def _get_node_ids_in_book(book: dict) -> List[str]:
    ids = set()
    q = deque([book])
    while q:
        node = q.popleft()
        ids.add(node.get('id'))
        children = node.get('children', [])
        if children:
            q.extend(children)
    return list(ids)

def _sanitise_book_path(path: str, allow_new: bool = False) -> str:
    if path.startswith(server_settings.site_url):
        path = path[len(server_settings.site_url):]
    if ".." in path or "~" in path or not path.endswith('book.json'):
        raise HTTPException(status_code=400, detail='invalid path')
    if path.startswith('books/'):
        local_path = f'./{path}'
    elif path.startswith('./books/'):
        local_path = path
    else:
        raise HTTPException(status_code=400, detail='invalid path')
    
    if not allow_new and not os.path.exists(local_path):
        raise HTTPException(status_code=404, detail='book not found')

    return local_path

def _back_up_book(path: str):
    local_path = _sanitise_book_path(path)
    folder_containing_book_json = pathlib.Path(os.path.dirname(local_path))
    path_uri_encoded = quote(path, safe="")
    file_path = f"./books-bck/{path_uri_encoded}--{int(datetime.now().timestamp())}.zip"
    with zipfile.ZipFile(file_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for file_path in folder_containing_book_json.rglob("*"):  # recursively include all files/subfolders
            if file_path.is_file():
                # Arcname ensures relative paths inside the zip
                zipf.write(file_path, arcname=file_path.relative_to(folder_containing_book_json))
    return file_path

def _wipe_book(path: str, leave_blank_folder: bool = False):
    local_path = _sanitise_book_path(path)
    folder_containing_book_json = pathlib.Path(os.path.dirname(local_path))
    shutil.rmtree(folder_containing_book_json)
    os.makedirs(folder_containing_book_json)

def _restore_book_from_zip(local_path: str, zip_file):   
    folder_containing_book_json = pathlib.Path(os.path.dirname(local_path))
    with zipfile.ZipFile(zip_file, 'r') as zipf:
        zipf.extractall(folder_containing_book_json)

def create_example_book(local_path: str):
    folder_containing_book_json = pathlib.Path(os.path.dirname(local_path))
    # ensure folders exist all the way down
    folder_containing_book_json.mkdir(parents=True, exist_ok=True)
    with open(folder_containing_book_json / 'book.json', 'w') as f:
        f.write(json.dumps({
            'name': 'New book',
            'id': str(uuid.uuid4()),
            'children': [{
                'id': str(uuid.uuid4()),
                'name': 'Challenge 1',
                'guide': 'c01.md',
                'py': 'c01.py',
            }],
        }))
    with open(folder_containing_book_json /  'c01.md', 'w') as f:
        f.write('## Challenge 1\nAdd task here. Any valid markdown is fine.')
    with open(folder_containing_book_json / 'c01.py', 'w') as f:
        f.write('print("Hello, world!")')


@admin_router.get('/books', tags=['Misc'], summary='Retrieve list of book URLs', openapi_extra=since(0.1))
async def get_books(teacher_user=Depends(get_teacher_user)):
    """Retrieve list of book URLs"""
    book_paths = ['/'.join(b.parts) for b in pathlib.Path('./books').rglob('book.json')]
    return {
        'res': 'succ',
        'data': book_paths,
    }

@admin_router.get('/books/{path:path}/history', tags=['Misc'], summary='Retrieve book versions on the server', openapi_extra=since(0.1))
async def get_book_history(path: str, teacher_user=Depends(get_teacher_user)):
    """Retrieve book versions on the server"""
    local_path = _sanitise_book_path(path)

    # load the book.json file
    book_name = None
    with open(local_path, 'r') as f:
        book = json.load(f)
        book_name = book.get('name')

    history = []

    # for history, start with the current revision
    date_modified = datetime.fromtimestamp(os.path.getmtime(local_path), timezone.utc)
    history.append({
        'date': date_modified,
        'version': 'current',
        'nodeCount': _get_node_count_in_book(book),
        'nodeIds': _get_node_ids_in_book(book),
    })

    # then get the previous revisions
    backup_folder = pathlib.Path('./books-bck')
    path_uri_encoded = quote(path, safe="")
    zips = backup_folder.glob(f'{path_uri_encoded}-*.zip')
    zips = sorted(zips, key=lambda x: int(x.stem.split('--')[1].split('.')[0]), reverse=True)
    for zip in zips:
        timestamp = int(zip.stem.split('--')[1].split('.')[0])
        history.append({
            'date': datetime.fromtimestamp(timestamp, timezone.utc),
            'version': str(timestamp)   ,
            'nodeCount': _get_node_count_in_book(book),
        })

    # return the data
    return {
        'res': 'succ',
        'name': book_name,
        'history': history,
    }

@admin_router.post('/books/{path:path}/history/{version}/download', tags=['Misc'], summary='Download current book version as zip', openapi_extra=since(0.1))
async def download_current_book_version(path: str, version: str, teacher_user=Depends(get_teacher_user)):
    local_path = _sanitise_book_path(path)
    folder_containing_book_json = pathlib.Path(os.path.dirname(local_path))

    if version == 'current':
        """Download current book version as zip"""
        filename = f'{folder_containing_book_json.name}--current.zip'
        zip_buffer = io.BytesIO()
        # Create the in-memory ZIP
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zipf:
            for file_path in folder_containing_book_json.rglob("*"):  # recursively include all files/subfolders
                if file_path.is_file():
                    # Arcname ensures relative paths inside the zip
                    zipf.write(file_path, arcname=file_path.relative_to(folder_containing_book_json))

        # Move the buffer position back to the start
        zip_buffer.seek(0)
        
    else:
        filename = f'{folder_containing_book_json.name}--{version}.zip'
        path_uri_encoded = quote(path, safe="")
        backup_folder = pathlib.Path('./books-bck')
        zip_path = backup_folder / f'{path_uri_encoded}--{version}.zip'
        if not zip_path.exists():
            raise HTTPException(status_code=404, detail='zip file not found')
        zip_buffer = zip_path.open('rb')
        zip_buffer.seek(0)

    # Return as streaming response
    return StreamingResponse(
        zip_buffer,
        media_type="application/x-zip-compressed",
        headers={
            "Content-Disposition": f"attachment; filename={filename}"
        },
    )
    
@admin_router.post('/books/{path:path}/history/new', tags=['Misc'], summary='Create a new book version', openapi_extra=since(0.1))
async def create_new_book_version(path: str, file: UploadFile, teacher_user=Depends(get_teacher_user)):
    _back_up_book(path)
    local_path = _sanitise_book_path(path)
    _wipe_book(path, leave_blank_folder=True)
    _restore_book_from_zip(local_path, file.file)
    MaintenanceService().restart_ws_server()  #  this is crucial, so we wipe the cache
    return {'res': 'succ'}

@admin_router.post('/books/{path:path}', tags=['Misc'], summary='Create a new book', openapi_extra=since(0.1))
async def create_new_book(path: str, teacher_user=Depends(get_teacher_user)):
    local_path = _sanitise_book_path(path, allow_new=True)
    if os.path.exists(local_path):
        raise HTTPException(status_code=400, detail='book already exists')
    create_example_book(local_path)
    return {'res': 'succ'}

@admin_router.delete('/books/{path:path}', tags=['Misc'], summary='Delete a book', openapi_extra=since(0.1))
async def delete_book(path: str, teacher_user=Depends(get_teacher_user)):
    _back_up_book(path)
    local_path = _sanitise_book_path(path)
    if not os.path.exists(local_path):
        raise HTTPException(status_code=404, detail='book not found')
    _wipe_book(path)
    return {'res': 'succ'}


## ----------------
## server tools
## ----------------
class ErrorResponse(BaseModel):
    detail: str


class RestartDoneResponse(BaseModel):
    res: Literal['succ'] = Field('succ', description='The restart has completed.')


class RestartStartedResponse(BaseModel):
    res: Literal['started'] = Field('started', description='The API restart is scheduled and happens about '
                                                           'a second after this response.')


_RESTART_WS_FAILED = {500: {'model': ErrorResponse, 'description': 'The ws server could not be restarted'}}
_NOT_DEPLOYED = {501: {'model': ErrorResponse, 'description': 'Not a server installed via tools/install.sh '
                                                              '(e.g. local development)'}}


@admin_router.post('/restart-ws', tags=['Server tools'], summary='Restart the ws server', response_model=RestartDoneResponse,
                   responses=_RESTART_WS_FAILED, openapi_extra=since(0.1))
async def restart_ws_server(teacher_user=Depends(get_teacher_user)) -> RestartDoneResponse:
    """Restart the ws server"""
    res = MaintenanceService().restart_ws_server()
    if res != 0:
        raise HTTPException(status_code=500, detail='failed to restart ws server')
    return RestartDoneResponse()


@admin_router.post('/restart-api', tags=['Server tools'], summary='Restart the API server', status_code=202,
                   response_model=RestartStartedResponse, responses=_NOT_DEPLOYED, openapi_extra=since(1.0))
async def restart_api_server(teacher_user=Depends(get_teacher_user)) -> RestartStartedResponse:
    """Restart the API server. Returns before the restart, so expect a few seconds of outage."""
    try:
        MaintenanceService().schedule_api_restart()
    except RuntimeError as e:
        raise HTTPException(status_code=501, detail=str(e))
    return RestartStartedResponse()


@admin_router.post('/restart-all', tags=['Server tools'], summary='Restart the ws and API servers', status_code=202,
                   response_model=RestartStartedResponse, responses={**_RESTART_WS_FAILED, **_NOT_DEPLOYED},
                   openapi_extra=since(1.0))
async def restart_all_servers(teacher_user=Depends(get_teacher_user)) -> RestartStartedResponse:
    """Restart the ws server, then the API server (e.g. to apply teacher changes).

    The ws restart completes before this returns; the API restart happens just after, so expect a few
    seconds of outage.
    """
    maintenance = MaintenanceService()
    try:
        maintenance._ensure_deployable()
    except RuntimeError as e:
        raise HTTPException(status_code=501, detail=str(e))
    if maintenance.restart_ws_server() != 0:
        raise HTTPException(status_code=500, detail='failed to restart ws server')
    maintenance.schedule_api_restart()
    return RestartStartedResponse()


## ----------------
## teachers
## ----------------
class TeacherDto(BaseModel):
    email: str = Field(description='Email address of the teacher to add. Stored lower case.', examples=['jane.doe@school.com'])


class TeacherInfo(BaseModel):
    email: str = Field(description='Lower-case email address.', examples=['jane.doe@school.com'])
    sources: List[TeacherSource] = Field(
        description='Every source the teacher comes from: `env` (TEACHER_LIST in the install config) and/or `db` '
                    '(added through this API). Empty if just removed but still active until the next restart.')
    active: bool = Field(description='Whether the running server already treats them as a teacher. '
                                     'Differs from `sources` until the servers are restarted (see `/restart-all`).')
    added_by: Optional[str] = Field(None, description='Teacher who added them through this API. '
                                                      'Null unless `sources` contains `db`.',
                                    examples=['john.smith@school.com'])
    added_at: Optional[datetime] = Field(None, description='When they were added through this API. '
                                                           'Null unless `sources` contains `db`.')


class TeacherListResponse(BaseModel):
    teachers: List[TeacherInfo] = Field(description='Sorted by email.')
    restart_required: bool = Field(description='True if any change is waiting for a restart (see `/restart-all`).')


class TeacherChangeResponse(BaseModel):
    res: Literal['succ'] = 'succ'
    restart_required: bool = Field(True, description='Always true: changes apply after a restart (see `/restart-all`).')


class TeacherRemovedResponse(TeacherChangeResponse):
    remaining_sources: List[TeacherSource] = Field(
        description='Sources the teacher still comes from. If not empty, they remain a teacher.')


@admin_router.get('/teachers', tags=['Teachers'], summary='List teachers', response_model=TeacherListResponse,
                  openapi_extra=since(1.0))
async def list_teachers(teacher_user=Depends(get_teacher_user)) -> TeacherListResponse:
    """List all teachers with every source they come from, and whether they are active on the running server."""
    teachers = await get_teachers_with_sources(db)
    active = set(server_settings.admin_accounts)
    teacher_infos = []
    for email in sorted(set(teachers) | active):
        record = teachers.get(email, TeacherRecord())  # missing: removed, but active until the next restart
        teacher_infos.append(TeacherInfo(email=email, sources=record.sources, active=email in active,
                                         added_by=record.added_by, added_at=record.added_at))
    return TeacherListResponse(
        teachers=teacher_infos,
        restart_required=set(teachers) != active,
    )


@admin_router.post('/teachers', tags=['Teachers'], summary='Add teacher', response_model=TeacherChangeResponse,
                   responses={400: {'model': ErrorResponse, 'description': 'Invalid email address'}},
                   openapi_extra=since(1.0))
async def add_teacher(body: TeacherDto, teacher_user=Depends(get_teacher_user)) -> TeacherChangeResponse:
    """Add a teacher to the server db. Takes effect after the servers are restarted (see `/restart-all`)."""
    email = normalise_email(body.email)
    if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
        raise HTTPException(status_code=400, detail='invalid email address')
    await db.add_teacher(email, added_by=teacher_user)
    return TeacherChangeResponse()


@admin_router.delete('/teachers/{email}', tags=['Teachers'], summary='Remove teacher', response_model=TeacherRemovedResponse,
                     responses={
                         404: {'model': ErrorResponse, 'description': 'Not a teacher'},
                         409: {'model': ErrorResponse, 'description': 'Teacher is not in the db (only in the install '
                                                                      'config), or is the last teacher'},
                     },
                     openapi_extra=since(1.0))
async def remove_teacher(email: str, teacher_user=Depends(get_teacher_user)) -> TeacherRemovedResponse:
    """Remove a teacher from the server db. Teachers from the install config (TEACHER_LIST) can't be removed
    through the API. Takes effect after the servers are restarted (see `/restart-all`).
    """
    email = normalise_email(email)
    teachers = await get_teachers_with_sources(db)
    sources = teachers[email].sources if email in teachers else []
    if not sources:
        raise HTTPException(status_code=404, detail='not a teacher')
    if TeacherSource.DB not in sources:
        raise HTTPException(status_code=409, detail='teacher comes from TEACHER_LIST in the install config, and can only be removed there (then rerun the install)')
    if len(teachers) == 1:
        raise HTTPException(status_code=409, detail='cannot remove the last teacher')
    await db.remove_teacher(email)
    return TeacherRemovedResponse(remaining_sources=[s for s in sources if s != TeacherSource.DB])



class RedeployServerResponse(BaseModel):
    res: Literal['started'] = Field('started', description='The redeploy is running in the background.')
    log: str = Field(description='Path of the redeploy log on the server.',
                     examples=['/home/pythonsponge/deployed/redeploy-server.log'])


class RedeployFrontendResponse(BaseModel):
    res: Literal['succ'] = Field('succ', description='The new frontend is live.')
    output: str = Field(description='The last 2000 characters of the redeploy script output.')


class RedeployFailure(BaseModel):
    error: str = Field(examples=['frontend redeploy failed'])
    output: str = Field(description='The last 2000 characters of the redeploy script output.')


class RedeployFailedResponse(BaseModel):
    detail: RedeployFailure


@admin_router.post('/redeploy-server', tags=['Server tools'], summary='Redeploy the server', status_code=202,
                   response_model=RedeployServerResponse, responses=_NOT_DEPLOYED, openapi_extra=since(1.0))
async def redeploy_server(teacher_user=Depends(get_teacher_user)) -> RedeployServerResponse:
    """Pull the latest server code, install requirements and restart both servers.

    Returns immediately: the redeploy runs in the background and the API restarts at the end,
    so expect a short outage. Poll the server version (e.g. by logging in again) to confirm it is back.
    If it never restarts, the redeploy failed: see the log on the server.
    """
    try:
        log_path = MaintenanceService().redeploy_server()
    except RuntimeError as e:
        raise HTTPException(status_code=501, detail=str(e))
    return RedeployServerResponse(log=str(log_path))


@admin_router.post('/redeploy-frontend', tags=['Server tools'], summary='Redeploy the frontend',
                   response_model=RedeployFrontendResponse,
                   responses={500: {'model': RedeployFailedResponse, 'description': 'The redeploy script failed '
                                                                                    'or timed out; the old frontend stays live'},
                              **_NOT_DEPLOYED},
                   openapi_extra=since(1.0))
async def redeploy_frontend(teacher_user=Depends(get_teacher_user)) -> RedeployFrontendResponse:
    """Download the latest python-frontend GitHub release and swap it in. Reload the page afterwards."""
    try:
        ok, output = await asyncio.to_thread(MaintenanceService().redeploy_frontend)
    except RuntimeError as e:
        raise HTTPException(status_code=501, detail=str(e))
    if not ok:
        failure = RedeployFailure(error='frontend redeploy failed', output=output)
        raise HTTPException(status_code=500, detail=failure.model_dump())
    return RedeployFrontendResponse(output=output)

## ----------------
## AI helpers
## ----------------
class RecommendSolutionDto(BaseModel):
    guide: str
    starter_code: str
@admin_router.post('/ai/teacher-solution-recommender', tags=['AI helpers'], summary='Generate a teacher solution', openapi_extra=since(0.9))
async def recommend_solution(body: RecommendSolutionDto, teacher_user=Depends(get_teacher_user)):
    """Recommend a solution to a challenge"""
    if not body.guide:
        raise HTTPException(status_code=400, detail='blank guide')
    if not body.starter_code:
        raise HTTPException(status_code=400, detail='blank starter code')

    system_prompt = teacher_solution_recommender.get_system_prompt()
    prompt = teacher_solution_recommender.get_prompt(body.guide, body.starter_code)
    resp, _ = get_llm_client().generate_text(system_prompt=system_prompt, prompt=prompt, force_function_calls=True)
    lines = resp.split('\n')
    lines[0] = lines[0].replace('```python', '')
    lines[-1] = lines[-1].replace('```', '')
    if not lines[0].strip():
        lines.pop(0)
    if not lines[-1].strip():
        lines.pop(-1)
    resp = '\n'.join(lines)
    
    return {
        'res': 'succ',
        'data': resp
    }

class RecommendTestsDto(BaseModel):
    guide: str
    starter_code: str
@admin_router.post('/ai/teacher-test-recommender', tags=['AI helpers'], summary='Generate tests', openapi_extra=since(0.9))
async def recommend_tests(body: RecommendTestsDto, teacher_user=Depends(get_teacher_user)):
    if not body.guide:
        raise HTTPException(status_code=400, detail='blank guide')
    if not body.starter_code:
        raise HTTPException(status_code=400, detail='blank starter code')
    
    system_prompt = teacher_test_recommender.get_system_prompt()
    tools = teacher_test_recommender.get_function_declarations()
    prompt = teacher_test_recommender.get_prompt(body.guide, body.starter_code)
    text, tool_calls = get_llm_client(LlmPriceTier.STANDARD).generate_text(
        system_prompt=system_prompt, 
        prompt=prompt, 
        function_declarations=tools,
        force_function_calls=True,
    )
    return {
        'res': 'succ',
        'text': text,
        'tests': tool_calls.get('generate_test', {}).get('tests', []),
    }
